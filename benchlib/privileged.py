"""The part of a run that needs root: pauses the system's background work, and
keeps the display driver from dimming the panel while the charger is out.

    privileged.py start PID START   copies itself to HELPER and starts the unit
    privileged.py serve PID START   the unit: lasts as long as that process
    privileged.py restore           what the unit does at its end, however it ends

Root runs a copy, so nobody else can change the code while the unit is up. It
needs nothing but the standard library and undo.py beside it.
"""

import contextlib
import json
import os
import select
import shutil
import sys
import time
from pathlib import Path

# python3 -I leaves the script's own directory out. Last, so that no file in
# it is taken for a module of Python's.
sys.path.append(str(Path(__file__).resolve().parent))

import undo  # noqa: E402

PATH = "/usr/sbin:/usr/bin"
SYSTEMCTL = "/usr/bin/systemctl"
SYSTEMD_RUN = "/usr/bin/systemd-run"
STATE = undo.HELPER / "state.json"
REASON = undo.HELPER / "reason"  # why `serve` failed
SOON = 2.0  # between two looks while the panel is dimmed
LATER = 10.0  # and while it is not, when each look is in the measurement
# tuned changes the dimming a moment after the charger, and in steps.
QUIET = 15.0
START_LIMIT = 100


def say(text):
    print(text, flush=True)


def save(state):
    new = STATE.with_suffix(".new")
    new.write_text(json.dumps(state))
    new.chmod(0o644)
    new.replace(STATE)


def dimming():
    """The driver's file for it, or None."""
    return next(iter(sorted(undo.ROOT.glob("sys/class/drm/card*-eDP-*/amdgpu/panel_power_savings"))), None)


def start(pid, begun):
    if undo.helper_runs():
        raise undo.Failed(f"an earlier run still has its part with root's rights up; "
                          f"to end it: sudo systemctl stop {undo.HELPER_UNIT}")
    if undo.HELPER.exists() and not restore():
        raise undo.Failed("what an earlier run stopped does not start again")
    undo.HELPER.mkdir()
    undo.HELPER.chmod(0o755)
    for name in ("privileged.py", "undo.py"):
        shutil.copyfile(Path(__file__).resolve().parent / name, undo.HELPER / name)
    me = f"/usr/bin/python3 -I -B {undo.HELPER / 'privileged.py'}"
    # systemd-run does not say why the unit failed. Opened before that, the
    # file can be read here after restore() has removed it.
    with open(REASON, "w+") as reason:
        try:
            undo.call(SYSTEMD_RUN, "--quiet", "--collect", f"--unit={undo.HELPER_UNIT}", "--service-type=notify",
                      "-p", f"TimeoutStartSec={START_LIMIT}", "-p", f"TimeoutStopSec={undo.HELPER_STOP}",
                      "-p", f"ExecStopPost={me} restore", *me.split(), "serve", str(pid), str(begun))
        except undo.Failed as error:
            told = reason.read() or (f"it gave no reason and may have taken more than {START_LIMIT} s; "
                                     f"journalctl -u {undo.HELPER_UNIT} may tell more ({error})")
            if not STATE.exists() and not undo.helper_runs():
                shutil.rmtree(undo.HELPER, ignore_errors=True)
            raise undo.Failed(told) from None


def serve(pid, begun):
    """Puts nothing back itself: it can be killed at any point."""
    process = os.pidfd_open(pid)
    if undo.started(pid) != begun:
        raise undo.Failed("the run has ended already")
    state = {"units": undo.pausable(), "dimming": None}
    save(state)
    for unit in state["units"]:
        try:
            undo.call(SYSTEMCTL, "stop", unit)
        except undo.Failed as error:
            raise undo.Failed(f"{unit} does not stop: {error}") from None
    undo.ready()
    poll = select.poll()
    poll.register(process, select.POLLIN)
    panel, seen, since = dimming(), None, 0
    while True:
        level = panel and undo.number(panel)
        if not level or not undo.charger_out():
            seen = None
        elif level != seen:
            seen, since = level, time.monotonic()
        elif time.monotonic() - since >= QUIET:
            # A later one is tuned's answer to this program.
            if state["dimming"] is None:
                state["dimming"] = level
                save(state)
            # A compositor can forbid it for a while.
            with contextlib.suppress(OSError):
                panel.write_text("0")
        if poll.poll((SOON if level else LATER) * 1000):
            return


def restore():
    """True when all is back; what is not can be tried again."""
    try:
        state = json.loads(STATE.read_text())
    except FileNotFoundError:
        state = {"units": [], "dimming": None}
    well = True
    for unit in state["units"]:
        if unit in undo.ON_REQUEST:
            continue
        try:
            undo.call(SYSTEMCTL, "start", unit)
        except undo.Failed as error:
            say(f"{unit}: {error}")
            well = False
    try:
        panel = dimming()
        # With the charger in, tuned has set it.
        if state["dimming"] and panel and undo.number(panel) == 0 and undo.charger_out():
            panel.write_text(str(state["dimming"]))
    except OSError as error:
        say(f"panel dimming: {error.strerror}")
        well = False
    if well:
        shutil.rmtree(undo.HELPER)
    return well


def main(verb, *numbers):
    # undo.call() looks for its tools there first, and sudo can pass on the caller's.
    os.environ["PATH"] = PATH
    # Some services take long to stop.
    undo.CALL = float(undo.HELPER_STOP)
    try:
        return {"start": start, "serve": serve, "restore": restore}[verb](*map(int, numbers)) is not False
    except (undo.Failed, OSError) as error:
        say(error)
        if verb == "serve":
            with contextlib.suppress(OSError):
                REASON.write_text(str(error))
    except KeyboardInterrupt:
        say("stopped")
    return False


if __name__ == "__main__":
    # 3 tells it from sudo's own failures.
    sys.exit(0 if main(*sys.argv[1:]) else 3)
