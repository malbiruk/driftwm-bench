"""A machine for the tests of the outer half: a home, a sysfs tree and stand-ins
for every tool, so that the real programs run and nothing real is changed."""

import contextlib
import importlib.util
import json
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
BENCH = HERE.parent
RIG = Path(os.environ.get("DRIFTWM_REPO") or BENCH.parent / "driftwm", "dev/rig/hw.bash")
TOOLS = ("nmcli", "rfkill", "busctl", "systemctl", "sudo", "loginctl", "systemd-inhibit", "systemd-run", "id")


ROUND = """
import json, os, subprocess, sys, time
from pathlib import Path
fake, payload = Path(os.environ["FAKE"]), Path(sys.argv[1])
plan = json.loads((payload / "plan.json").read_text())
number = plan["round"] or "rehearsal"
ends = (fake / "round-ends", fake / f"round-ends-{number}")
with open(payload / "results.jsonl", "w") as results:
    print(json.dumps({"kind": "header", "plan": plan}), file=results, flush=True)
    (fake / "round-is-up").touch()
    (fake / f"up-{number}").touch()
    while not (end := next((path for path in ends if path.exists()), None)):
        time.sleep(0.01)
    print(end.read_text(), end="", file=results)
late = (fake / "slow/screen").read_text().strip() if (fake / "slow/screen").exists() else 0
subprocess.Popen(["/bin/sh", "-c", f"sleep {late}; cd {fake}; echo mine >screen.new; mv screen.new screen"])
"""


# What systemd does for a unit of type notify: up once it says so, and
# ExecStopPost however it ends.
SYSTEMD_RUN = """
import os, socket, subprocess, sys
from pathlib import Path
fake, argv, options, properties = Path(os.environ["FAKE"]), sys.argv[1:], {}, {}
while argv[0].startswith("-"):
    option, _, value = argv.pop(0).partition("=")
    if option == "-p":
        name, _, value = argv.pop(0).partition("=")
        properties[name] = value
    options[option] = value
assert options["--service-type"] == "notify"
state = fake / "services" / options["--unit"]

def put(path, text):
    path.with_suffix(".new").write_text(f"{text}\\n")
    path.with_suffix(".new").replace(path)

reading, writing = os.pipe()
if os.fork():
    os.close(writing)
    sys.exit(0 if os.read(reading, 1) else 1)
os.setsid()
log = os.open(fake / "root.log", os.O_CREAT | os.O_APPEND | os.O_WRONLY)
for number in (1, 2):
    os.dup2(log, number)
address = str(fake / "notify-root")
Path(address).unlink(missing_ok=True)
manager = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
manager.bind(address)
manager.settimeout(0.02)
put(state, "activating")
main = subprocess.Popen(argv, env={**os.environ, "NOTIFY_SOCKET": address})
put(fake / "root.pid", main.pid)
while main.poll() is None:
    try:
        assert manager.recv(64) == b"READY=1"
    except TimeoutError:
        continue
    put(state, "active")
    os.write(writing, b"1")
    break
main.wait()
put(state, "deactivating")
subprocess.run(properties["ExecStopPost"].split(), timeout=60)
put(state, "inactive")
"""


def patched(source, target, **constants):
    """Copies a file with some of its NAME = VALUE lines changed."""
    text = source.read_text()
    for name, value in constants.items():
        text, count = re.subn(rf"^{name}( ?= ?).*$", lambda match: f"{name}{match[1]}{value}", text, flags=re.M)
        assert count == 1, f"{name} in {source}"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text)
    target.chmod(source.stat().st_mode)


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    # At once, so that nobody reads half of it.
    new = path.with_name(f"{path.name}.new")
    new.write_text(f"{text}\n")
    new.replace(path)


# Only a limit for a test that hangs. On a busy disk one fsync can take
# seconds, and a run does a dozen.
WAIT = 60


def until(true, seconds=WAIT):
    end = time.monotonic() + seconds
    while not true():
        assert time.monotonic() < end, "waited in vain"
        time.sleep(0.01)


class Machine:
    def __init__(self, path):
        self.path = path
        self.home = path / "home"
        self.root = path / "root"
        self.bench = path / "repos/driftwm-bench"
        self.driftwm = path / "repos/driftwm"
        self.started = []
        self.logins = {}
        self.home.mkdir()
        self.state = self.home / ".local/state/driftwm-bench"
        self.undo_file = self.state / "undo.json"
        self.unit = self.home / ".config/systemd/user/driftwm-bench-restore.service"
        self.enabled = self.unit.parent / "default.target.wants" / self.unit.name
        for tool in TOOLS:
            (path / "tools").mkdir(exist_ok=True)
            (path / "tools" / tool).symlink_to(HERE / "fake-tools")
        write(path / "systemd-run.py", SYSTEMD_RUN)
        for name in ("fail", "hang", "slow", "lost", "run", "since"):
            (path / name).mkdir()
        self.log_in_as("wayland", 1, User=60578, Name="gdm-greeter", Class="greeter", TTY="tty1", VTNr=1,
                       State="online")
        self.log_in_as("tty")
        write(path / "display-login", 5)
        write(path / "screen", "mine")
        write(path / "rig", "inactive - -")
        write(path / "wifi", "enabled")
        write(path / "bluez/hci0", "true")
        write(path / "services/tailscaled.service", "active")
        write(path / "profile", "performance")
        write(path / "timers/backup.timer", "active")
        write(path / "timers/mirror.timer", "active")
        write(path / "timers/run-r1.timer", "active")
        self.sysfs("class/net/wlan0/phy80211/index", 0)
        self.sysfs("class/backlight/amdgpu_bl1/max_brightness", 1000)
        self.sysfs("class/backlight/amdgpu_bl1/brightness", 830)
        self.sysfs("class/backlight/amdgpu_bl1/type", "raw")
        for number, kind, name in ((0, "wlan", "phy0"), (2, "bluetooth", "hci0")):
            self.sysfs(f"class/rfkill/rfkill{number}/type", kind)
            self.sysfs(f"class/rfkill/rfkill{number}/name", name)
            self.sysfs(f"class/rfkill/rfkill{number}/soft", 0)
        self.patch_undo()
        patched(BENCH / "bench", self.bench / "bench")

    def patch_undo(self, **constants):
        self.helper = self.path / "run/driftwm-bench"
        quick = {"PAUSE": 0.05, "SETTLE": 0.1, "GRACE": 0.4, "CALL": 5.0, "ARRIVE": 1.0,
                 "ROOT": f"Path({str(self.root)!r})", "HELPER": f"Path({str(self.helper)!r})"}
        patched(BENCH / "benchlib/undo.py", self.bench / "benchlib/undo.py", **{**quick, **constants})

    def patch_session(self, **constants):
        # The tools by their full path here: without its stand-in, a real one
        # must not be found instead.
        quick = {"LOOK": 0.02, "STEADY": 0.3, "OFF_AFTER": 0.3, "OFF_AGAIN": 0.05,
                 "POWER_OFF": (str(self.path / "tools/systemctl"), "--no-ask-password", "poweroff")}
        patched(BENCH / "benchlib/session.py", self.bench / "benchlib/session.py", **{**quick, **constants})

    def add_rig(self):
        """Makes a whole `bench run` possible: the rig's own rules in a copy
        that knows only this machine's directories, and a stand-in for the
        round that ends when the file `round-ends` says how."""
        for name in ("rig-home", "opt", "programs"):
            (self.path / name).mkdir()
        for name in ("foot", "mpv", "ffmpeg", "dbus-run-session"):
            (self.path / "programs" / name).symlink_to("/usr/bin/true")
        assert RIG.is_file(), f"{RIG} is missing: these tests need a driftwm checkout there, or in DRIFTWM_REPO"
        patched(RIG, self.driftwm / "dev/rig/hw.bash",
                HW_HOME=self.path / "rig-home", HW_BIN_DIR=self.path / "opt")
        patched(BENCH / "rig-run", self.bench / "rig-run")
        for source in BENCH.glob("benchlib/*.py"):
            if source.name not in ("undo.py", "checks.py", "inner.py", "session.py", "helper.py", "privileged.py"):
                patched(source, self.bench / "benchlib" / source.name)
        patched(BENCH / "benchlib/checks.py", self.bench / "benchlib/checks.py",
                RIG_PATH=repr(str(self.path / "programs")), DISK_GB=0)
        self.patch_session()
        tool = {name: repr(str(self.path / "tools" / name)) for name in TOOLS}
        # In a container, the folders above this one can belong to nobody.
        owners = {os.getuid(), *(folder.stat().st_uid for folder in self.path.parents)}
        patched(BENCH / "benchlib/helper.py", self.bench / "benchlib/helper.py", SUDO=tool["sudo"], OWNERS=owners)
        patched(BENCH / "benchlib/privileged.py", self.bench / "benchlib/privileged.py",
                PATH=repr(str(self.path / "tools")), SYSTEMCTL=tool["systemctl"], SYSTEMD_RUN=tool["systemd-run"],
                SOON=0.02, LATER=0.05, QUIET=0.2)
        write(self.bench / "benchlib/inner.py", "def estimate(plan): return 5")
        write(self.bench / "probe.py", "")
        (self.bench / "compositors").symlink_to(BENCH / "compositors")
        write(self.bench / "inner-main.py", ROUND)
        launcher = (BENCH / "launcher").read_text()
        assert launcher.count("/var/lib/driftwm-rig/") == 2
        write(self.bench / "launcher", launcher.replace("/var/lib/driftwm-rig/", f"{self.path}/rig-home/"))
        write(self.path / "time-limit", 10800 * 10**6)
        write(self.path / "sudo-rules", "    (driftrig) NOPASSWD: ALL\n    (root) NOPASSWD: "
              "/usr/bin/systemctl start driftwm-rig.service, /usr/bin/systemctl stop driftwm-rig.service")
        write(self.path / "list-timers", "[]")
        write(self.root / "proc/self/cgroup", f"0::/user.slice/user-{os.getuid()}.slice/session-5.scope")
        self.sysfs("class/drm/card1-eDP-1/status", "connected")
        self.sysfs("class/drm/card1-eDP-1/modes", "2880x1920\n1920x1080\n1920x1080")
        self.plug(True)
        for name, value in (("type", "Battery"), ("voltage_now", 15_000_000), ("charge_now", 3_000_000),
                            ("charge_full", 4_000_000)):
            self.sysfs(f"class/power_supply/BAT0/{name}", value)
        self.sysfs("class/power_supply/AC/type", "Mains")
        write(self.home / ".config/driftwm-bench/usb.json", "[]")
        write(self.path / "driftwm", "#!/bin/sh\necho driftwm 1.0")
        (self.path / "driftwm").chmod(0o755)

    def plug(self, charger):
        self.sysfs("class/power_supply/AC/online", int(charger))
        self.sysfs("class/power_supply/BAT0/status", "Charging" if charger else "Discharging")

    def log_in_as(self, kind, login=5, **more):
        """A login of this user, or of the one in `User`. Number 5 is where
        everything is started, unless it says otherwise."""
        session = {"User": os.getuid(), "Name": "me", "Class": "user", "Type": kind, "Seat": "seat0",
                   "TTY": f"tty{login - 2}", "VTNr": login - 2, **more}
        self.logins[login] = session
        write(self.path / f"session-{login}", "\n".join(f"{name}={value}" for name, value in session.items()))
        rows = [{"session": str(login), "uid": session["User"]} for login, session in self.logins.items()]
        write(self.path / "sessions.json", json.dumps(rows))

    def sysfs(self, name, value):
        write(self.root / "sys" / name, value)

    def settings(self):
        sys_class = self.root / "sys/class"

        def read(path):
            return path.read_text().strip() if path.exists() else None

        return {
            "wifi": read(self.path / "wifi"),
            "bluetooth": {"0": "on", "1": "off", None: None}[read(sys_class / "rfkill/rfkill2/soft")],
            "profile": read(self.path / "profile"),
            "brightness": int(read(sys_class / "backlight/amdgpu_bl1/brightness") or 0),
            "timers": {path.name: read(path) for path in sorted((self.path / "timers").glob("*.timer"))},
        }

    def calls(self, text=""):
        path = self.path / "calls"
        return [line for line in path.read_text().splitlines() if text in line] if path.exists() else []

    def environment(self, login=5):
        # The fakes come first: no real tool that changes a setting is ever
        # reached. One that were would find no systemd to talk to.
        for tool in ("sudo", "systemctl", "systemd-run"):
            assert (self.path / "tools" / tool).resolve() == HERE / "fake-tools"
        return {"HOME": str(self.home), "PATH": f"{self.path / 'tools'}:/usr/bin:/bin", "FAKE": str(self.path),
                "FAKE_LOGIN": str(login), "XDG_CACHE_HOME": str(self.home / ".cache"),
                "DBUS_SYSTEM_BUS_ADDRESS": "unix:path=/nonexistent"}

    def run(self, *argv, login=5, **options):
        """Starts a program on this machine; teardown ends it."""
        options = {"stdin": subprocess.DEVNULL, "stdout": subprocess.PIPE, "stderr": subprocess.STDOUT, "text": True,
                   **options}
        child = subprocess.Popen([str(part) for part in argv], env=self.environment(login), **options)
        self.started.append(child)
        return child

    def cli(self, *argv, **options):
        return self.run(sys.executable, "-I", "-B", self.bench / "bench", *argv, **options)

    def load_undo(self, monkeypatch):
        """undo.py of this machine as a module in this process."""
        for name, value in self.environment().items():
            monkeypatch.setenv(name, value)
        spec = importlib.util.spec_from_file_location("undo_under_test", self.bench / "benchlib/undo.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def log_in(self):
        """What systemd does at a login: starts what is enabled."""
        assert self.enabled.is_symlink() and self.enabled.resolve() == self.unit.resolve()
        self.run(self.path / "tools/systemctl", "--user", "restart", self.unit.name).wait()

    def guard_log(self):
        path = self.path / "guard.log"
        return path.read_text() if path.exists() else ""

    def guard_pid(self):
        try:
            pid = int((self.path / "guard.pid").read_text())
        except FileNotFoundError:
            return None
        return pid if Path(f"/proc/{pid}").exists() else None

    def clean(self):
        """Nothing left to put back, and nothing left over."""
        return not any(os.path.lexists(path) for path in
                       (self.undo_file, self.unit, self.enabled, self.state / "guard", self.unit.parent.parent))

    def end(self):
        for child in self.started:
            with child:
                child.kill()
        # It ends with the run, and the next test must not meet it.
        root = self.path / "services/driftwm-bench-root.service"
        until(lambda: not root.exists() or root.read_text() == "inactive\n")
        rig = (self.path / "rig").read_text().split()[2]
        for pid in filter(None, (self.guard_pid(), rig != "-" and int(rig))):
            # Either may be about to end by itself.
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)


@pytest.fixture
def machine(tmp_path):
    machine = Machine(tmp_path)
    yield machine
    machine.end()
