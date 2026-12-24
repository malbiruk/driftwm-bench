"""The run's side of privileged.py, the part that needs root."""

import contextlib
import grp
import json
import os
import pwd
import shlex
import stat
import subprocess
import time

from benchlib import counters, rig, undo
from benchlib.undo import Failed, say

SUDO = "/usr/bin/sudo"
GONE = undo.HELPER_STOP + 10.0  # until the unit has put everything back
OWNERS = {0, os.getuid()}  # nobody else may change what root is going to run


def own_group(number):
    """Whether it is the group that many systems give each user, with nobody
    else in it."""
    me = pwd.getpwuid(os.getuid())
    if number != me.pw_gid:
        return False
    group = grp.getgrgid(number)
    return group.gr_name == me.pw_name and set(group.gr_mem) <= {me.pw_name}


def loose(path, above):
    """Whether somebody else can change what root finds there. `above` says
    that it is a folder above the code's own."""
    about = path.stat()
    if about.st_uid not in OWNERS:
        return True
    # As in /tmp: others can add files, but not replace ours.
    if above and about.st_mode & stat.S_ISVTX:
        return False
    if about.st_mode & stat.S_IWGRP:
        # With an access list these bits stand for everybody on it.
        with contextlib.suppress(OSError):
            os.getxattr(path, "system.posix_acl_access")
            return True
        if not own_group(about.st_gid):
            return True
    return bool(about.st_mode & stat.S_IWOTH)


def checkout():
    """Why root must not start from this checkout, or None."""
    code = rig.HERE / "benchlib"
    files = [code / "privileged.py", code / "undo.py", *code.glob("__pycache__"), *code.glob("__pycache__/undo.*")]
    for path in [*files, code, *code.parents]:
        if loose(path, above=path in code.parents):
            return (f"others than you and root can write {path}, and root would run code from there: "
                    "chmod go-w, or move the checkout to a folder of your own")
    return None


class Helper:
    """Runs as long as this process lives, or until it is released."""

    def __init__(self):
        self.units = []
        self.held = rig.Held("the part with root's rights", "/bin/sh", "-c", "echo held; exec cat >/dev/null")
        try:
            self.start()
            self.units = json.loads((undo.HELPER / "state.json").read_text())["units"]
        except BaseException:
            self.release()
            raise
        say(f"stopped until the end: {', '.join(self.units) or 'nothing, no system service or timer runs'}")

    def start(self):
        pid = self.held.child.pid
        say("your password, once: root stops the system's background work and the panel dimming, and puts them back")
        # In the foreground, with the terminal: sudo asks there.
        child = subprocess.Popen([SUDO, "-p", "bench: sudo password: ", "/usr/bin/python3", "-I", "-B",
                                  rig.HERE / "benchlib/privileged.py", "start", str(pid), str(undo.started(pid))],
                                 stdout=subprocess.PIPE, text=True)
        try:
            told = child.communicate()[0]
        except KeyboardInterrupt:
            # It may be root's by now, and end by itself as the Ctrl-C reaches it too.
            with contextlib.suppress(OSError):
                child.terminate()
            with contextlib.suppress(subprocess.TimeoutExpired):
                child.wait(undo.CALL)
            raise
        if child.returncode == 3:
            raise Failed(f"the part with root's rights did not start: {'; '.join(told.splitlines())}")
        if child.returncode:
            raise Failed("sudo did not let it start")

    def down(self):
        return undo.not_running(unit for unit in self.units if unit not in undo.ON_REQUEST)

    def left(self):
        """What is not back, by name."""
        try:
            found = self.down()
        except Failed as error:
            found = [f"perhaps the system's services ({error})"]
        with contextlib.suppress(OSError, ValueError):
            state = json.loads((undo.HELPER / "state.json").read_text())
            if state["dimming"] and counters.panel(undo.ROOT)["panel_power_savings"] == 0:
                found.append("the panel dimming")
        return found

    def release(self):
        """Waits until the unit has put everything back, and looks."""
        self.held.release()
        try:
            end = time.monotonic() + GONE
            while undo.helper_runs():
                if time.monotonic() > end:
                    say(f"{undo.HELPER_UNIT} has not ended within {GONE:g} s")
                    break
                time.sleep(0.5)
            if down := self.down():
                say("not running again; to start it (a reboot does the same):")
                say(f"    sudo systemctl start {shlex.join(down)}")
            elif self.units:
                say("the system's services and timers are back")
            undo.name_leftover()
        except Failed as error:
            say(f"whether the system's services are back is not known: {error}")
