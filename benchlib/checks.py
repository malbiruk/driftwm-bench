"""What has to be true before a run, and what `doctor` shows of the rest.
Nothing here changes a setting."""

import json
import os
import re
import shlex
import shutil
import time
from pathlib import Path

from benchlib import counters, undo
from benchlib.undo import Failed, call, properties, say

USB_LIST = Path.home() / ".config/driftwm-bench/usb.json"
RIG_PATH = "/usr/local/bin:/usr/bin:/bin"  # where the test user's programs come from
RESERVE = 0.25  # of a full battery stays in it
LOWEST = 0.15  # of a full battery: a round ends here, whatever it was thought to take
# A round of seven entries takes about 13 Wh, by the watts measured in each
# scene with the panel dimming off.
ROUND_WH = 14.5
DISK_GB = 2
MODE = "1920x1080"  # what every compositor is set to

# With their packages in Fedora.
PROGRAMS = {"foot": "foot", "mpv": "mpv", "ffmpeg": "ffmpeg-free", "dbus-run-session": "dbus-daemon"}


def charger(part, root=undo.ROOT):
    power = counters.battery(root)
    if not power["present"]:
        return "this machine has no battery" if part == "battery" else None
    if not power["online"]:
        return "the charger is not plugged in"
    if power["status"] == "Discharging":
        return "the battery is discharging although the charger is plugged in"
    return None


def charge(rounds, round_wh, root=undo.ROOT):
    power = counters.battery(root)
    now, full, volts = power["charge_now_uah"], power["charge_full_uah"], power["voltage_uv"]
    if None in (now, full, volts):
        return "the gauge does not say how much is in the battery"
    usable = (now - RESERVE * full) * volts / 1e12
    needed = rounds * round_wh
    if usable >= needed:
        return None
    return (f"{max(usable, 0):.1f} Wh above {RESERVE:.0%}, and {rounds} battery round(s) take {needed:.1f} Wh "
            "(--round-wh if you know better)")


def low(power):
    now, full = power["charge_now_uah"], power["charge_full_uah"]
    return None not in (now, full) and now < LOWEST * full


def screens(root=undo.ROOT):
    """Virtual is a VM's own display."""
    lit = [(connector.name.split("-", 1)[1], (counters.text(connector / "modes") or "").split())
           for connector in sorted((root / "sys/class/drm").glob("card*-*"))
           if counters.text(connector / "status") == "connected"]
    foreign = [name for name, _modes in lit if not name.startswith(("eDP", "LVDS", "DSI", "Virtual"))]
    if foreign:
        return f"unplug the display on {', '.join(foreign)}"
    if len(lit) != 1:
        return f"one built-in display is needed, found {len(lit)}"
    name, modes = lit[0]
    return None if MODE in modes else f"the display {name} has no mode {MODE}, and every round needs it"


def usb_devices(root=undo.ROOT):
    """Everything on USB but the hubs the machine is made of: key to name.
    The key has the controller and the ports, not the bus number, which can
    differ from boot to boot."""
    found = {}
    for link in sorted((root / "sys/bus/usb/devices").glob("[0-9]*")):
        vendor, product = counters.text(link / "idVendor"), counters.text(link / "idProduct")
        if not vendor or not product:
            continue
        device = link.resolve()
        hub = next((parent for parent in device.parents if re.fullmatch(r"usb\d+", parent.name)), None)
        controller = hub.parent.name if hub else "?"
        ports = counters.text(link / "devpath") or link.name
        name = " ".join(filter(None, (counters.text(link / "manufacturer"), counters.text(link / "product"))))
        found[f"{vendor}:{product} {controller}/{ports}"] = name
    return found


def usb(root=undo.ROOT, ask=None):
    """The first time, `ask` gets a question and returns what was typed."""
    here = usb_devices(root)
    try:
        known = set(json.loads(USB_LIST.read_text()))
    except FileNotFoundError:
        known = None
    except (ValueError, TypeError):
        return f"{USB_LIST} cannot be read: delete it and confirm the list again"
    if known is None:
        if ask is None:
            return "the list of built-in USB devices is not confirmed yet: `bench run` asks for it"
        say("USB devices, with everything unplugged only what is built in:")
        for key, name in here.items():
            print(f"    {key}  {name}")
        if ask("Are all of these built in? Type yes: ").strip() != "yes":
            return "unplug what is not built in"
        undo.write_durably(USB_LIST, json.dumps(sorted(here), indent=1).encode())
        return None
    extra = [f"{key} {name}".strip() for key, name in here.items() if key not in known]
    if extra:
        return f"unplug: {', '.join(extra)} (if it is built in, delete {USB_LIST} and confirm the list again)"
    return None


def sessions(mine=True, states=("active", "online")):
    """The logins in one of these states, by id: this user's or everybody else's."""
    try:
        ids = [row["session"] for row in json.loads(call("loginctl", "list-sessions", "--json=short"))
               if (row["uid"] == os.getuid()) == mine]
    except (ValueError, KeyError, TypeError):
        raise Failed("loginctl list-sessions: no list") from None
    found = {}
    for name in ids:
        session = properties("loginctl", "show-session", name)
        if session.get("State") in states:
            found[name] = session
    return found


def own_session(root=undo.ROOT):
    match = re.search(r"/session-([^/]+)\.scope", counters.own_cgroup(root))
    return match and match.group(1)


def login(root=undo.ROOT):
    """Only someone at the screen may change Wi-Fi, profile and brightness."""
    mine = sessions().get(own_session(root))
    if mine is None or mine.get("Type") != "tty" or mine.get("Seat") != "seat0" or mine.get("Active") != "yes":
        return "start this in a text login on this machine (Ctrl+Alt+F3), not over ssh and not in a desktop"
    return None


def other_logins(root=undo.ROOT):
    """Whatever runs in them costs something too."""
    own = own_session(root)
    for name, session in sessions().items():
        if name != own and (session.get("Seat") == "seat0" or session.get("Type") in ("wayland", "x11", "mir")):
            return f"you are logged in on {session.get('TTY') or f'session {name}'} too: log out there"
        # polkit may judge the guard by that login, and refuse it Wi-Fi and the profile.
        if name != own and session.get("Remote") == "yes":
            return f"you are logged in over ssh too ({session.get('TTY') or f'session {name}'}): log out there"
    return None


def outlived(session, root):
    """Whether programs of a login that has ended still run, as in a detached tmux."""
    scope = f"sys/fs/cgroup/user.slice/user-{session.get('User')}.slice/{session.get('Scope')}"
    return "populated 1" in (counters.text(root / scope / "cgroup.events") or "").splitlines()


def other_users(root=undo.ROOT):
    """Whom turning the machine off would cost their work. A greeter, a user
    manager and the rig's test user have sessions of other classes."""
    for name, session in sessions(mine=False, states=("active", "online", "closing")).items():
        # The second is for root's logins.
        if session.get("Class") not in ("user", "user-early"):
            continue
        who, where = session.get("Name"), session.get("TTY") or f"session {name}"
        if session["State"] != "closing":
            return f"{who} is logged in too ({where}) and may have unsaved work"
        if outlived(session, root):
            return f"{who} has logged out ({where}), but left programs running that may hold unsaved work"
    return None


def disk():
    for place in (Path.home(), Path("/var/lib")):
        free = shutil.disk_usage(place).free / 1e9
        if free < DISK_GB:
            return f"{free:.1f} GB free on {place}, {DISK_GB} are needed"
    return None


def programs():
    missing = [name for name in PROGRAMS if not shutil.which(name, path=RIG_PATH)]
    packages = " ".join(PROGRAMS[name] for name in missing)
    return f"{', '.join(missing)} missing: sudo dnf install {packages}" if missing else None


def failures(checks):
    """Runs (what, check) pairs; yields each with its reason to refuse, or None."""
    for what, check in checks:
        try:
            yield what, check()
        except Failed as error:
            yield what, str(error)


def timers_due(before):
    """The system timers that fire before a point in time, with that time."""
    due = []
    try:
        for timer in json.loads(call("systemctl", "list-timers", "--output=json", "--no-pager")):
            if timer["next"] and timer["next"] / 1e6 < before:
                due.append((timer["next"] / 1e6, timer["unit"]))
    except (ValueError, KeyError, TypeError):
        raise Failed("systemctl list-timers: no list") from None
    return sorted(due)


def background(seconds=60, root=undo.ROOT):
    """Watches what else runs here and prints the lines that would pause it."""
    say(f"watching the background for {seconds} s")
    before = counters.cgroups(root)
    time.sleep(seconds)
    others = counters.outside(before, counters.cgroups(root), counters.own_cgroup(root), seconds)
    if others is None:
        raise Failed("this login has no control group of its own")
    for group, percent in others["top"].items():
        print(f"    {percent:6.2f} % of a core  {group.rpartition('/')[2]}")
    print(f"    {others['pct']:6.2f} % together"
          f"{', too much: a sample is repeated above 1 %' if others['pct'] > 1 else ''}")
    say("timers due in the next 3 hours:")
    for when, unit in timers_due(time.time() + 3 * 3600):
        print(f"    {time.strftime('%H:%M', time.localtime(when))}  {unit}")
    units = undo.pausable()
    if not units:
        say("no system timer or service to pause")
        return
    again = [name for name in units if name not in undo.ON_REQUEST]
    ssh = " (tailscaled takes its ssh along)" if "tailscaled.service" in units else ""
    say(f"to pause the system's own background work, before a run and after it{ssh}:")
    print(f"    sudo systemctl stop {shlex.join(units)}")
    if again:
        print(f"    sudo systemctl start {shlex.join(again)}")
    undo.write_durably(undo.PAUSED, json.dumps([*again, *undo.paused()]).encode())
