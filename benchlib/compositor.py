"""One compositor from its start to the last of its processes."""

import glob
import hashlib
import os
import re
import shutil
import signal
import stat
import subprocess
import time
import tomllib
from pathlib import Path

from . import counters

# The payload directory, and the root of the repo.
HOME = Path(__file__).resolve().parents[1]
CONFIGS = HOME / "compositors"
ENTRIES = ("driftwm", "driftwm-again", "driftwm-tip", "sway", "niri", "hyprland", "gnome", "umbriel")
START_LIMIT = 20
# What a login gives a program. The rest, the unit's NOTIFY_SOCKET among it,
# stays here: a compositor that says READY=1 would speak for this program.
LOGIN = ("LANG", "LOGNAME", "PATH", "TZ", "USER", "XDG_RUNTIME_DIR", "XDG_SEAT", "XDG_SESSION_CLASS",
         "XDG_SESSION_ID", "XDG_SESSION_TYPE", "XDG_VTNR")


class Failed(Exception):
    """The compositor did not start, died, or is not what was asked for."""


def describe(name):
    family = "driftwm" if name.startswith("driftwm") else name
    with open(CONFIGS / f"{family}.toml", "rb") as file:
        return tomllib.load(file)


def binary(name):
    if name.startswith("driftwm"):
        path = HOME / "bin" / name
        return str(path) if os.access(path, os.X_OK) else None
    return shutil.which(describe(name)["binary"])


def available(name):
    """(True, its version) or (False, why not)."""
    if name == "console":
        return True, "no compositor"
    if name not in ENTRIES:
        return False, "no such entry"
    about, path = describe(name), binary(name)
    if not path:
        return False, f"no {about['binary']} installed" if not name.startswith("driftwm") else f"no bin/{name}"
    for program in ("dbus-run-session", "foot", "mpv", *about.get("needs", ())):
        if not shutil.which(program):
            return False, f"no {program} installed"
    try:
        done = subprocess.run([path, "--version"], env=login(), stdin=subprocess.DEVNULL, capture_output=True,
                              text=True, errors="replace", timeout=10)
    except (OSError, subprocess.TimeoutExpired) as error:
        return False, f"--version: {error}"
    lines = [line for line in done.stdout.splitlines() if line.strip()]
    if done.returncode or not lines:
        return False, f"--version ended with {done.returncode}"
    version = lines[0].strip()
    if name.startswith("driftwm"):
        # Builds between two releases all print the last one's number.
        with open(path, "rb") as file:
            version += f" ({hashlib.file_digest(file, 'sha256').hexdigest()[:12]})"
    return True, version


def login():
    # The rig's user has no login shell to speak of.
    return {**{name: os.environ[name] for name in LOGIN if name in os.environ}, "SHELL": "/bin/sh"}


def has_capability(path):
    """Whether the kernel closes the process's fdinfo to its own user."""
    try:
        return bool(os.getxattr(path, "security.capability"))
    except OSError:
        return False


def mount_points():
    """Where something is mounted, as this process sees it."""
    return {line.split()[1] for line in (counters.text("/proc/self/mounts") or "").splitlines()}


def session_pids(scope):
    return {int(pid) for pid in (counters.text(Path("/", counters.CGROUPS, scope, "cgroup.procs")) or "").split()}


class Session:
    """Who is who in the login session this program runs in. What was there
    first is the tool; of what came later, the clients started here and
    everything below them are clients, and the rest is the compositor, with
    its bus and helpers. The control group's list holds also a process that
    was forked and left by its parent between two looks."""

    def __init__(self, pids):
        self.pids = pids
        self.tool = pids() | {os.getpid()}
        self.clients = set()

    def client(self, pid):
        self.clients.add(pid)

    def split(self):
        """(the compositor's pids, the clients')"""
        table = counters.processes()
        new = {pid for pid in self.pids() - self.tool if pid in table and table[pid]["state"] not in "ZX"}
        roots = set(self.clients)

        def is_client(pid):
            # A client leads a session of its own, so a child that outlived
            # its parent is still known by it.
            while pid in table:
                if pid in roots or table[pid]["sid"] in roots:
                    return True
                pid = table[pid]["ppid"]
            return False

        # A terminal's program leads its terminal's session: remembered, so
        # its children are too.
        self.clients |= {pid for pid in new if is_client(pid)}
        return new - self.clients, new & self.clients

    def sweep(self, limit=5):
        """SIGKILL for all that came after the tool. True once none is left."""
        deadline = time.monotonic() + limit
        while True:
            left = self.pids() - self.tool
            table = counters.processes()
            # A zombie stays in the list until its parent has looked.
            left = {pid for pid in left if pid in table and table[pid]["state"] not in "ZX"}
            if not left:
                self.clients.clear()
                return True
            if time.monotonic() > deadline:
                return False
            for pid in left:
                try:
                    os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            time.sleep(0.05)


class Compositor:
    def __init__(self, name, folder, session, connector, refresh=None, copy=False, without_x11=False):
        self.name, self.folder, self.session = name, Path(folder), session
        self.about = describe(name)
        self.path = binary(name)
        self.connector, self.refresh = connector or "none", refresh
        self.copy, self.without_x11 = copy, without_x11
        self.runtime = Path(os.environ["XDG_RUNTIME_DIR"])
        self.before = set(os.listdir(self.runtime))
        self.process = self.pid = None
        self.env = {}

    def prepare(self):
        """An empty home with the compositor's files in it."""
        shutil.rmtree(self.folder, ignore_errors=True)
        home = self.folder / "home"
        self.env = {**login(), "HOME": str(home)}
        for name, path in (("CONFIG", ".config"), ("CACHE", ".cache"), ("DATA", ".local/share"),
                           ("STATE", ".local/state")):
            (home / path).mkdir(parents=True)
            self.env[f"XDG_{name}_HOME"] = str(home / path)
        for target, source in self.about.get("files", {}).items():
            (home / target).parent.mkdir(parents=True, exist_ok=True)
            text = (CONFIGS / source).read_text().replace("@OUTPUT@", self.connector)
            if "@REFRESH@" in text:
                if self.refresh is None:
                    raise Failed("its config needs the display's exact refresh rate, which is not known")
                text = text.replace("@REFRESH@", f"{self.refresh:.3f}")
            if self.without_x11:
                text += self.about["without_x11"].get(target, "")
            (home / target).write_text(text)
        self.env.update(self.about.get("env", {}))
        if self.copy:
            self.path = shutil.copyfile(self.path, self.folder / os.path.basename(self.path))
            os.chmod(self.path, 0o755)

    def fill(self, words):
        return [word.replace("@HOME@", str(self.folder / "home")).replace("@RUNTIME@", str(self.runtime))
                for word in words]

    def start(self, outputs):
        """Start it and wait until it answers. `outputs` asks the compositor
        behind an environment for its outputs, within some seconds, and
        raises OSError or gives nothing while there is no answer."""
        self.prepare()
        self.check()
        log = open(self.folder / "log", "wb")
        # dbus-run-session passes no signal on and tells nobody its bus: the
        # shell between writes both down, then becomes the compositor.
        with log:
            self.process = subprocess.Popen(
                ["dbus-run-session", "--", "sh", "-c",
                 'printf "%s\\n" "$$" "$DBUS_SESSION_BUS_ADDRESS" >"$0.part" && mv "$0.part" "$0" && exec "$@"',
                 str(self.folder / "started"), str(self.path), *self.fill(self.about.get("args", ()))],
                env=self.env, stdin=subprocess.DEVNULL, stdout=log, stderr=log, cwd=self.env["HOME"])
        deadline = time.monotonic() + START_LIMIT
        while not (self.env.get("WAYLAND_DISPLAY") and self.pid):
            self.need_alive()
            if time.monotonic() > deadline:
                raise Failed(f"no answer on a Wayland socket within {START_LIMIT} s")
            time.sleep(0.1)
            self.find(outputs, deadline)
        self.ready()

    def find(self, outputs, deadline):
        started = (counters.text(self.folder / "started") or "").splitlines()
        if len(started) == 2:
            self.pid, self.env["DBUS_SESSION_BUS_ADDRESS"] = int(started[0]), started[1]
        for path in sorted(self.runtime.glob("wayland-*")):
            # The socket can be there long before anybody reads from it.
            try:
                if stat.S_ISSOCK(path.stat().st_mode) and outputs(
                        {**self.env, "WAYLAND_DISPLAY": path.name}, max(0.5, deadline - time.monotonic())):
                    self.env["WAYLAND_DISPLAY"] = path.name
                    return
            except OSError:
                continue

    def run(self, words, what, limit):
        """A helper's output; it must end well."""
        try:
            done = subprocess.run(words, env=self.env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                  stderr=subprocess.STDOUT, text=True, errors="replace", timeout=limit)
        except (OSError, subprocess.TimeoutExpired) as error:
            raise Failed(f"{what}: {error}") from None
        if done.returncode:
            raise Failed(f"{what} ended with {done.returncode}: {done.stdout.strip()[-2000:]}")
        return done.stdout

    def check(self):
        """Its own check of the config, where it has one: most compositors
        start with their defaults when they can't read it."""
        check = self.about.get("check")
        if check:
            output = self.run([self.path, *self.fill(check["args"])], "the config check", 20)
            if not re.search(check.get("expect", ""), output, re.M):
                raise Failed(f"the config check found something: {output.strip()[-2000:]}")

    def ready(self):
        """The steps that only a running compositor can take, then a look at
        its log for a config it did not like."""
        if "ready" in self.about:
            self.run(["sh", str(CONFIGS / self.about["ready"]), self.connector], "the steps after its start", 30)
        bad = self.about.get("bad_log")
        found = re.search(bad, self.log(), re.M) if bad else None
        if found:
            raise Failed(f"its log says: {found.group(0)}")

    def need_alive(self):
        # dbus-run-session ends when the compositor does.
        code = self.process.poll()
        if code is not None:
            raise Failed(f"it ended by itself, with {code}")

    def log(self):
        """Its output and its own log files, which some write instead."""
        files = [self.folder / "log"]
        for pattern in self.fill(self.about.get("logs", ())):
            files += sorted(glob.glob(pattern))
        return "\n".join(counters.text(file) or "" for file in files)

    def log_tail(self, lines=40):
        clean = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]|[\x00-\x08\x0b-\x1f\x7f]", "", self.log())
        return "\n".join([line[:300] for line in clean.splitlines() if line.strip()][-lines:])

    def stop(self, grace=5, limit=None):
        """SIGTERM, then SIGKILL for whatever of it and its helpers is left.
        Returns what did not go as asked, or None. A `limit` in seconds holds
        for all of it but an unmount, which gets half a second at least: a
        mount left breaks the next start."""
        if self.process is None:
            return None
        deadline = time.monotonic() + (limit if limit is not None else float("inf"))

        def time_for(most):
            return max(0, min(most, deadline - time.monotonic()))

        said = None
        try:
            if self.process.poll() is None:
                os.kill(self.pid or self.process.pid, signal.SIGTERM)
                grace = time_for(grace)
                self.process.wait(grace)
        except ProcessLookupError:
            pass
        except subprocess.TimeoutExpired:
            said = f"it ignored SIGTERM for {grace:g} s"
        if not self.session.sweep(time_for(5)):
            said = "some of its processes outlived SIGKILL"
        try:
            self.process.wait(time_for(1))
        except subprocess.TimeoutExpired:
            pass
        # The next one finds the runtime directory as this one did.
        left, mounted = [], mount_points()
        for name in sorted(set(os.listdir(self.runtime)) - self.before):
            path = self.runtime / name
            try:
                if str(path) in mounted:
                    # A FUSE mount, as the document portal's, whose server
                    # the sweep ended: its user may unmount it, lazily.
                    self.run(["fusermount3", "-uz", str(path)], f"unmounting {path}", max(0.5, time_for(10)))
                if path.is_dir() and not path.is_symlink():
                    shutil.rmtree(path)
                else:
                    path.unlink(missing_ok=True)
            except (OSError, Failed) as error:
                left.append(f"{path} is left: {error}")
        return "; ".join(filter(None, [said, *left])) or None
