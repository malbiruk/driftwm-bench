"""What a benchmark run changes on this machine, and how all of it comes back.

Every change is on disk, with the value it replaces, before it is made.
restore() puts the old values back; whoever is left calls it: the run itself,
`bench restore`, or the guard, a user unit that outlives the run and starts
again at the next login.

The guard runs from a copy of this file and of `bench`, so this module needs
nothing but the standard library.
"""

import contextlib
import ctypes
import fcntl
import json
import os
import select
import shlex
import shutil
import signal
import socket
import subprocess
import time
from pathlib import Path

ROOT = Path("/")
PAUSE = 2.0  # between two tries
CALL = 10.0  # no tool gets longer to answer
ARRIVE = 3.0  # until a change must show
STOPPING = 20.0  # for a service, which may have work to finish
SETTLE = 3.0  # after a run was killed, for what it asked for last to arrive
GRACE = 20.0  # for a device that is not there, or not there yet

STATE = Path.home() / ".local/state/driftwm-bench"
UNDO = STATE / "undo.json"
COPY = STATE / "guard"
MADE = COPY / "made.json"  # the folders for the unit that were not there before
COPIED = ("bench", "benchlib/undo.py")
PAUSED = STATE / "paused.json"  # what `doctor` gave a line to pause

UNIT = "driftwm-bench-restore.service"
UNITS = Path.home() / ".config/systemd/user"
UNIT_FILE = UNITS / UNIT
UNIT_LINK = UNITS / "default.target.wants" / UNIT
UNIT_TEXT = """\
[Unit]
Description=Put back what a driftwm benchmark changed, once its run is gone
StartLimitIntervalSec=0

[Service]
Type=notify
ExecStart=/usr/bin/python3 -I -B "%h/.local/state/driftwm-bench/guard/bench" guard
Restart=on-failure
RestartSec=5

[Install]
WantedBy=default.target
"""

RIG_UNIT = "driftwm-rig.service"
STARTING = "starting"  # in place of the invocation, until that is known

# What Fedora runs in the background and can do without for an evening. The
# second kind comes on request and ends by itself. A socket stands before its
# service: stopped later it would start it, and started later it would fail.
PAUSABLE = ("tailscaled.service", "systemd-oomd.socket", "systemd-oomd.service")
ON_REQUEST = ("packagekit.service", "fwupd.service")
YOUR_SERVICES = ("syncthing*.service", "tailscaled*.service")

# Of privileged.py, the part of a run that has root's rights. Named here for
# `bench restore`, which has this module alone.
HELPER = Path("/run/driftwm-bench")
HELPER_UNIT = "driftwm-bench-root.service"
HELPER_STOP = 120  # seconds systemd gives it to put everything back

PROFILE = "balanced"
UNPLUGGED = "power-saver"  # what the power daemon can make of any profile while the charger is out
BRIGHTNESS = 50  # percent

LOGIN = ("org.freedesktop.login1",)
SEAT = ("/org/freedesktop/login1/seat/seat0", "org.freedesktop.login1.Seat")
SESSION = "org.freedesktop.login1.Session"
PROFILES = (
    "org.freedesktop.UPower.PowerProfiles",
    "/org/freedesktop/UPower/PowerProfiles",
    "org.freedesktop.UPower.PowerProfiles",
)

LIBC = ctypes.CDLL(None)

guarding = False
log = None  # a file for all that is said, with the time


class Failed(Exception):
    """It did not work this time."""


class Hung(Failed):
    """A tool gave no answer, so nothing is known."""


class Unmoved(Failed):
    """The change was accepted, but does not show."""


class Gone(Failed):
    """The device or unit itself is not here."""


class Broken(Exception):
    """The undo file cannot be read."""


class Alive(Exception):
    """The run that the undo file belongs to is still going."""


def say(text):
    # The terminal may be gone, and that must not stop a restore.
    with contextlib.suppress(OSError, ValueError):
        print(f"bench: {text}", flush=True)
    if log:
        with contextlib.suppress(OSError):
            log.parent.mkdir(parents=True, exist_ok=True)
            new = not log.exists()
            with open(log, "a", encoding="utf-8", errors="backslashreplace") as file:
                print(time.strftime("%Y-%m-%d %H:%M:%S"), text, file=file, flush=True)
                # The machine may be about to go.
                os.fsync(file.fileno())
            if new:
                sync_directories(log.parent)


def die_with_parent():
    LIBC.prctl(1, signal.SIGKILL)  # PR_SET_PDEATHSIG


def call(*argv, limit=None):
    """What a tool prints. Tools can be missing, fail or hang."""
    limit = limit or CALL
    path = os.environ.get("PATH", "") + ":/usr/local/bin:/usr/bin:/usr/sbin"
    try:
        child = subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            errors="replace",
            env={**os.environ, "PATH": path, "LC_ALL": "C"},
            # A Ctrl-C is for this program to deal with, not for its tools.
            start_new_session=True,
            # A change must not arrive after the guard has looked.
            preexec_fn=die_with_parent,
        )
    except OSError as error:
        raise Failed(f"{argv[0]}: {error.strerror}") from None
    try:
        out, err = child.communicate(timeout=limit)
    except subprocess.TimeoutExpired:
        raise Hung(f"{argv[0]} did not answer within {limit:g} s") from None
    finally:
        if child.returncode is None:
            child.kill()
            # Not for ever: one stuck in the kernel survives even that.
            with contextlib.suppress(subprocess.TimeoutExpired):
                child.wait(1)
    if child.returncode:
        lines = (err.strip() or out.strip()).splitlines()
        raise Failed(f"{argv[0]}: {lines[-1] if lines else f'exit status {child.returncode}'}")
    return out


def properties(*argv):
    """The NAME=VALUE lines that `systemctl show` and `loginctl show-...` print."""
    return dict(line.partition("=")[::2] for line in call(*argv).splitlines())


def bus_get(service, path, interface, name):
    out = call("busctl", "--json=short", "get-property", service, path, interface, name)
    try:
        return json.loads(out)["data"]
    except (ValueError, KeyError, TypeError):
        raise Failed(f"busctl: no value for {name}: {out.strip()!r}") from None


def front_session():
    """The bus path of this user's session if that is what seat0 shows."""
    path = bus_get(*LOGIN, *SEAT, "ActiveSession")[1]
    if path == "/" or bus_get(*LOGIN, path, SESSION, "User")[0] != os.getuid():
        return None
    return path


def rig_state():
    """The state and the invocation of the rig's unit."""
    unit = properties("systemctl", "show", "-p", "ActiveState", "-p", "InvocationID", RIG_UNIT)
    return unit.get("ActiveState"), unit.get("InvocationID")


# An entry of the undo file names a setting: "setting" and "name" say which,
# "old" and "new" are the values before and during the run.


def read_wifi(_entry):
    return call("nmcli", "-t", "-f", "WIFI", "radio").strip()


def write_wifi(_entry, value):
    call("nmcli", "radio", "wifi", "on" if value == "enabled" else "off")


def radios():
    """The Bluetooth kill switches by name, as (number, blocked or not)."""
    found = {}
    for switch in sorted((ROOT / "sys/class/rfkill").glob("rfkill*")):
        with contextlib.suppress(OSError):
            if (switch / "type").read_text().strip() == "bluetooth":
                soft = (switch / "soft").read_text().strip()
                found[(switch / "name").read_text().strip()] = (
                    switch.name.removeprefix("rfkill"),
                    "blocked" if soft == "1" else "unblocked",
                )
    return found


def switched_off(name):
    """Whether the owner turned the adapter behind a Bluetooth switch off.
    BlueZ turns it on whenever the switch opens, so it could not be put back."""
    # A switch of the laptop itself cuts every adapter off.
    adapters = [name] if name.startswith("hci") else [radio for radio in radios() if radio.startswith("hci")]
    for adapter in adapters:
        try:
            # get-property would start BlueZ in spite of the option.
            out = call("busctl", "--json=short", "--auto-start=no", "call", "org.bluez", f"/org/bluez/{adapter}",
                       "org.freedesktop.DBus.Properties", "Get", "ss", "org.bluez.Adapter1", "Powered")
            if json.loads(out)["data"][0]["data"] is False:
                return True
        except Hung:
            raise
        except Failed:
            # BlueZ does not run.
            continue
    return False


def radio(entry):
    try:
        return radios()[entry["name"]]
    except KeyError:
        raise Gone("the device is not there") from None


def read_bluetooth(entry):
    return radio(entry)[1]


def write_bluetooth(entry, value):
    call("rfkill", "block" if value == "blocked" else "unblock", radio(entry)[0])


def read_profile(_entry):
    return bus_get(*PROFILES, "ActiveProfile")


def write_profile(_entry, value):
    call("busctl", "set-property", *PROFILES, "ActiveProfile", "s", value)


def profiles():
    """The profiles that can be set. One chosen with tuned-adm need not be
    among them."""
    return [profile.get("Profile", {}).get("data") for profile in bus_get(*PROFILES, "Profiles")]


def number(path):
    try:
        return int(path.read_text())
    except (OSError, ValueError):
        return None


def charger_out():
    """False also when no charger can be asked."""
    online = []
    for supply in (ROOT / "sys/class/power_supply").glob("*"):
        with contextlib.suppress(OSError):
            if (supply / "type").read_text().strip() != "Battery":
                online.append(number(supply / "online"))
    known = [value for value in online if value is not None]
    return bool(known) and not any(known)


def backlights():
    """The backlights, first the one to use: where firmware offers a control
    beside the driver's, the firmware's is the one that works."""
    rank = {"firmware": 0, "platform": 1, "raw": 2}

    def order(device):
        try:
            return rank.get((device / "type").read_text().strip(), 3), device.name
        except OSError:
            return 3, device.name

    return sorted((ROOT / "sys/class/backlight").glob("*"), key=order)


def backlight(entry):
    devices = backlights()
    for device in devices:
        if device.name == entry["name"]:
            return device
    # A driver may number its backlight anew at each boot.
    alike = [device for device in devices if number(device / "max_brightness") == entry["max"]]
    if len(alike) != 1:
        raise Gone("the backlight is not there")
    return alike[0]


def read_brightness(entry):
    value = number(backlight(entry) / "brightness")
    if value is None:
        raise Failed("the brightness cannot be read")
    return value


def write_brightness(entry, value):
    session = front_session()
    if session is None:
        raise Failed("no login of yours is on screen")
    arguments = ("ssu", "backlight", backlight(entry).name, str(value))
    call("busctl", "call", *LOGIN, session, SESSION, "SetBrightness", *arguments)


def read_timer(entry):
    unit = properties("systemctl", "--user", "show", "-p", "LoadState", "-p", "ActiveState", entry["name"])
    if unit.get("LoadState") == "not-found":
        raise Gone("the unit is not there")
    return "active" if unit.get("ActiveState") == "active" else "inactive"


def write_timer(entry, value):
    call("systemctl", "--user", "start" if value == "active" else "stop", entry["name"])


def write_service(entry, value):
    call("systemctl", "--user", "start" if value == "active" else "stop", entry["name"], limit=STOPPING)


SETTINGS = {
    "wifi": ("Wi-Fi", read_wifi, write_wifi),
    "bluetooth": ("Bluetooth", read_bluetooth, write_bluetooth),
    "profile": ("power profile", read_profile, write_profile),
    "brightness": ("brightness", read_brightness, write_brightness),
    "timer": ("timer", read_timer, write_timer),
    "service": ("service", read_timer, write_service),
}


def label(entry):
    return f"{SETTINGS[entry['setting']][0]} {entry['name']}".rstrip()


def read(entry):
    return SETTINGS[entry["setting"]][1](entry)


def same(entry, a, b):
    # A backlight may round what it is given.
    return abs(a - b) <= entry["max"] // 100 if entry["setting"] == "brightness" else a == b


def change(entry, value):
    """Set it, and wait until it reads so."""
    SETTINGS[entry["setting"]][2](entry, value)
    end = time.monotonic() + ARRIVE
    while not same(entry, now := read(entry), value):
        if time.monotonic() > end:
            raise Unmoved(f"it still reads {now} after it was set to {value}")
        time.sleep(0.05)


def list_units(*argv):
    try:
        return [unit["unit"] for unit in json.loads(call("systemctl", *argv, "--output=json", "--no-pager"))]
    except (ValueError, KeyError, TypeError):
        raise Failed("systemctl list-units: no list") from None


def waiting_timers(*manager):
    """The timers of systemd (or, with "--user", of this user's) that will
    still fire. One made on the spot is left out: stopped, it is gone."""
    return [name for name in list_units(*manager, "list-units", "--type=timer", "--state=waiting,running")
            if properties("systemctl", *manager, "show", "-p", "Transient", name).get("Transient") != "yes"]


def not_running(units):
    return [unit for unit in units
            if properties("systemctl", "show", "-p", "ActiveState", unit).get("ActiveState") != "active"]


def pausable():
    """The system's own background work that can be stopped for a run."""
    services = PAUSABLE + ON_REQUEST
    down = not_running(services)
    # Timers first: one of them could start a service again.
    return waiting_timers() + [name for name in services if name not in down]


def wanted(part):
    """The entries for what this part of a run has to change here. Nothing is
    changed yet. A tool that hangs is an error, a setting that this machine
    does not have is not."""
    candidates = [{"setting": "profile", "name": "", "new": PROFILE}]
    if part == "battery":
        candidates[0]["unplugged"] = UNPLUGGED
        # Without a device NetworkManager still has the switch.
        if any((ROOT / "sys/class/net").glob("*/phy80211")):
            candidates.append({"setting": "wifi", "name": "", "new": "disabled"})
        else:
            say("Wi-Fi: none here, skipped")
    switches = radios()
    if not switches:
        say("Bluetooth: none here, skipped")
    for name in switches:
        if switched_off(name):
            say(f"Bluetooth {name}: off already, left alone")
        else:
            candidates.append({"setting": "bluetooth", "name": name, "new": "blocked"})
    for device in backlights()[:1]:
        if most := number(device / "max_brightness"):
            new = round(most * BRIGHTNESS / 100)
            candidates.append({"setting": "brightness", "name": device.name, "max": most, "new": new})
    if candidates[-1]["setting"] != "brightness":
        say("brightness: none here, skipped")
    for setting, units in (
            ("timer", lambda: waiting_timers("--user")),
            ("service", lambda: list_units(
                "--user", "list-units", "--type=service", "--state=running", *YOUR_SERVICES))):
        try:
            candidates += [{"setting": setting, "name": name, "new": "inactive"} for name in units()]
        except Hung:
            raise
        except Failed as error:
            say(f"your {setting}s: skipped, {error}")

    entries = []
    for entry in candidates:
        try:
            entry["old"] = read(entry)
            if entry["setting"] == "profile" and entry["old"] not in profiles():
                raise Failed(f"the present one reads {entry['old']}, which could not be put back")
        except Hung:
            raise
        except Failed as error:
            say(f"{label(entry)}: skipped, {error}")
            continue
        if not same(entry, entry["old"], entry["new"]):
            entries.append(entry)
    return entries


def write_durably(path, data):
    """All of it or nothing, also after a power loss."""
    path.parent.mkdir(parents=True, exist_ok=True)
    new = path.with_name(path.name + ".new")
    try:
        with open(new, "wb") as file:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
        os.replace(new, path)
    except BaseException:
        # A full disk must not leave a half file behind.
        new.unlink(missing_ok=True)
        raise
    sync_directories(path.parent)


def sync_directories(directory):
    # Up to the home, since any of them may be as new as the file.
    while True:
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        if directory == Path.home() or directory == directory.parent:
            return
        directory = directory.parent


@contextlib.contextmanager
def locked():
    STATE.mkdir(parents=True, exist_ok=True)

    def to_read(path, flags):
        return os.open(path, flags | os.O_CREAT, 0o600)

    # A file object and not its number: it lets go also when a signal comes
    # just before it is closed, and this process may want the lock again.
    with open(STATE / "lock", opener=to_read) as file:
        fcntl.flock(file, fcntl.LOCK_EX)
        yield


def load():
    """The undo file, or None when there is nothing to put back."""
    try:
        undo = json.loads(UNDO.read_bytes())
        undo["rig"]
        for key, kind in (("boot", str), ("pid", int), ("start", int)):
            if not isinstance(undo["run"][key], kind):
                raise TypeError(key)
        for entry in undo["entries"]:
            label(entry), same(entry, entry["old"], entry["new"])
    except FileNotFoundError:
        return None
    except (ValueError, KeyError, TypeError, AttributeError) as error:
        raise Broken(
            f"{UNDO} cannot be read ({error!r}), so the old settings are not known. Set Wi-Fi (nmcli radio wifi on), "
            "Bluetooth (rfkill unblock bluetooth), power profile and brightness by hand, then delete the file."
        ) from None
    return undo


def still_changed():
    """The settings that are not put back yet, by label."""
    undo = load()
    return [label(entry) for entry in undo["entries"]] if undo else []


def save(undo):
    write_durably(UNDO, json.dumps(undo, indent=1).encode())


def boot_id():
    return Path("/proc/sys/kernel/random/boot_id").read_text().strip()


def started(pid):
    """When a process started, which tells it from a later one with the same
    number. None once it has ended."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(errors="replace")
    except OSError:
        return None
    fields = stat.rpartition(") ")[2].split()
    return int(fields[19]) if len(fields) > 19 and fields[0] not in "ZX" else None


def alive(run):
    return run["boot"] == boot_id() and started(run["pid"]) == run["start"]


def begin(entries, program):
    """Writes down what will be changed and starts the guard, from a copy of
    the directory `program`. Changes nothing itself."""
    with locked():
        if UNDO.exists():
            raise Failed(f"{UNDO} is there already")
        # A run killed before its undo file was written, or after it was
        # removed, has left its own record of them.
        try:
            earlier = json.loads(MADE.read_text())
        except (OSError, ValueError):
            earlier = []
        made = [str(folder) for folder in (UNITS.parent, UNITS, UNIT_LINK.parent)
                if str(folder) in earlier or not folder.exists()]
        for name in COPIED:
            write_durably(COPY / name, (program / name).read_bytes())
        write_durably(MADE, json.dumps(made).encode())
        write_durably(UNIT_FILE, UNIT_TEXT.encode())
        UNIT_LINK.parent.mkdir(exist_ok=True)
        UNIT_LINK.unlink(missing_ok=True)
        UNIT_LINK.symlink_to(UNIT_FILE)
        sync_directories(UNIT_LINK.parent)
        me = {"boot": boot_id(), "pid": os.getpid(), "start": started(os.getpid())}
        save({"run": me, "rig": None, "entries": entries})
    call("systemctl", "--user", "daemon-reload")
    # It is up only once the guard has its eye on this process. Not "start",
    # which would be content with a guard that is about to end.
    call("systemctl", "--user", "restart", UNIT)


def apply(entries):
    for entry in entries:
        try:
            change(entry, entry["new"])
        except Failed as error:
            # One switch can take the device of another one away.
            if not (isinstance(error, Gone) and entry["setting"] == "bluetooth"):
                raise Failed(f"{label(entry)}: {error}") from None
        say(f"{label(entry)}: {entry['old']} -> {entry['new']}")


def note_rig(invocation):
    """Remembers which run of the rig's unit is ours, or that the next one
    is, so that it can be stopped when this process no longer can."""
    with locked():
        save({**load(), "rig": invocation})


def drop_guard():
    try:
        made = json.loads(MADE.read_text())
    except (OSError, ValueError):
        made = []
    UNIT_LINK.unlink(missing_ok=True)
    UNIT_FILE.unlink(missing_ok=True)
    for folder in reversed(made):
        with contextlib.suppress(OSError):
            Path(folder).rmdir()  # unless something else is in it
    shutil.rmtree(COPY, ignore_errors=True)
    # Only now: killed before this, it leaves the rest to the guard.
    if not guarding:
        with contextlib.suppress(Failed):
            call("systemctl", "--user", "stop", UNIT)
    with contextlib.suppress(Failed):
        call("systemctl", "--user", "daemon-reload")


def put_back(entry, rebooted):
    """One try at one setting; says what became of it."""
    now, old = read(entry), entry["old"]
    if same(entry, now, old):
        return f"{old}, as before"
    # A boot loads the brightness of the last clean shutdown, so after a power
    # loss an unknown value is nobody's choice. Nor is the profile that the
    # power daemon picks without the charger.
    unchosen = rebooted and entry["setting"] == "brightness" or now == entry.get("unplugged")
    if not same(entry, now, entry["new"]) and not unchosen:
        return f"somebody set it to {now} since, left alone (it was {old} before the run)"
    try:
        change(entry, old)
    except Unmoved:
        if read(entry) != entry.get("unplugged") or not charger_out():
            raise
        return f"set to {old} again; the power daemon keeps it at {UNPLUGGED} while the charger is out"
    by_hand = "; a VPN, or a connection without autoconnect, has to be brought up by hand"
    return f"back to {old}{by_hand if entry['setting'] == 'wifi' else ''}"


def one_pass(undo, settled, absent):
    """Tries every entry that is left once. Returns what is still waited for,
    or None when all is done."""
    state, invocation = rig_state()
    if state not in ("inactive", "failed"):
        if state in ("active", "activating") and undo["rig"] and undo["rig"] in (invocation, STARTING):
            call("sudo", "-n", "/usr/bin/systemctl", "stop", RIG_UNIT)
        return f"the rig's run to end ({RIG_UNIT})"
    if undo["rig"]:
        # Whatever runs there from now on is somebody else's.
        undo["rig"] = None
        with contextlib.suppress(OSError):
            save(undo)
    # Any login of this user will do, not just the one the caller is in: polkit
    # asks whether the user is active.
    if front_session() is None:
        return "a login of yours to be on screen"

    problems = []
    for entry in undo["entries"]:
        what = label(entry)
        if what in settled:
            continue
        try:
            say(f"{what}: {put_back(entry, undo['run']['boot'] != boot_id())}")
        except Failed as error:
            now = time.monotonic()
            if not isinstance(error, Gone) or now - absent.setdefault(what, now) < GRACE:
                problems.append(f"{what} ({error})")
                continue
            say(f"{what}: {error}, so it cannot be put back to {entry['old']}")
        settled.add(what)
    if not problems:
        UNDO.unlink()
        sync_directories(STATE)
        return None
    # A setting that is back is the owner's again, for the next caller too.
    # On a full disk the old file stays.
    with contextlib.suppress(OSError):
        save({**undo, "entries": [entry for entry in undo["entries"] if label(entry) not in settled]})
    hint = f"; a login may be allowed what this unit is not, there type: python3 {COPY / 'bench'} restore"
    return ", ".join(problems) + (hint if guarding else "")


def restore(limit=None):
    """Puts everything back, trying until it has worked or `limit` seconds
    are over. True when nothing is left to put back."""
    begun, run, told = time.monotonic(), None, None
    # Asked without the lock: there may be no room to make even that.
    while any(map(os.path.lexists, (UNDO, UNIT_FILE, UNIT_LINK, COPY))):
        try:
            # Held for one pass only: the one who may not change a setting
            # must not keep out the one who may.
            with locked():
                undo = load()
                if undo is not None:
                    if undo["run"]["pid"] != os.getpid() and alive(undo["run"]):
                        raise Alive(undo["run"]["pid"])
                    if undo["run"] != run:
                        run, settled, absent = undo["run"], set(), {}
                    waiting = one_pass(undo, settled, absent)
                if undo is None or waiting is None:
                    drop_guard()
                    return True
        except (Failed, OSError) as error:
            waiting = str(error)
        if waiting != told:
            say(f"trying every {PAUSE:g} s, waiting for {waiting}")
            told = waiting
        if limit is not None and time.monotonic() - begun > limit:
            return False
        time.sleep(PAUSE)
    return True


def clear_leftover():
    """True when no earlier run has left anything to put back."""
    if not os.path.lexists(UNDO):
        return True
    say("an earlier run has not put everything back yet, so that comes first")
    try:
        if restore(limit=30):
            return True
    except Broken as error:
        say(error)
    except Alive as error:
        say(f"no, that run is still going (process {error})")
    else:
        say("that did not work, so nothing else is done")
    return False


def paused():
    """The units that `doctor` gave a line to pause and that do not run now."""
    try:
        units = json.loads(PAUSED.read_bytes())
    except (OSError, ValueError):
        return []
    return not_running(units)


def name_paused():
    if down := paused():
        say("of what `bench doctor` lists to pause, this does not run; to start it again (a reboot does the same):")
        say(f"    sudo systemctl start {shlex.join(down)}")


def helper_state():
    return properties("systemctl", "show", "-p", "ActiveState", HELPER_UNIT).get("ActiveState")


def helper_runs():
    """Also while it still puts things back."""
    return helper_state() not in ("inactive", "failed")


def name_leftover():
    """Only root can put back what is left of the part with root's rights."""
    if (HELPER / "state.json").exists() and not helper_runs():
        say("system services may still be stopped, or the panel dimming off; to put all of it back "
            "(a reboot does the same):")
        say(f"    sudo /usr/bin/python3 -I -B {HELPER / 'privileged.py'} restore")


def ready():
    address = os.environ.pop("NOTIFY_SOCKET", "")
    if address:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
            sock.sendto(b"READY=1", address)


def wait_for_death(run):
    try:
        fd = os.pidfd_open(run["pid"])
    except OSError:
        return
    try:
        # Asked with the process already in hand: it cannot be another one.
        if alive(run):
            ready()
            poll = select.poll()
            poll.register(fd, select.POLLIN)
            poll.poll()
    finally:
        os.close(fd)


def guard():
    """Waits for the run to end, however it ends, and then does what it left
    undone. At a login after that there is nothing to wait for."""
    global guarding
    guarding = True
    while True:
        try:
            undo = load()
            if undo is not None:
                wait_for_death(undo["run"])
                ready()
                time.sleep(SETTLE)
            restore()
        except Alive:
            continue
        except Broken as error:
            say(error)
        ready()
        return
