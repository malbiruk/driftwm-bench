"""driftwm's rig as a place to run a round in: every rule of it is in
dev/rig/hw.bash of a driftwm checkout, reached through `rig-run`."""

import io
import json
import os
import select
import signal
import subprocess
import tarfile
import tempfile
import time
from pathlib import Path

from benchlib import undo
from benchlib.undo import Failed

HERE = Path(__file__).resolve().parent.parent
PAYLOAD = ("benchlib", "probe.py", "compositors", "inner-main.py")


class Held:
    """A child that holds something for as long as this process lives: it
    says "held" once it has it, and lets go when its stdin closes."""

    def __init__(self, what, *argv):
        try:
            self.child = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                          stderr=subprocess.PIPE, start_new_session=True)
        except OSError as error:
            raise Failed(f"{what}: {error.strerror}") from None
        answered, _, _ = select.select([self.child.stdout], [], [], undo.CALL)
        if not answered or self.child.stdout.readline() != b"held\n":
            self.child.kill()
            lines = self.child.communicate()[1].decode(errors="replace").splitlines()
            raise Failed(f"{what}: {lines[-1] if lines else 'no answer'}")

    def release(self):
        self.child.stdin.close()


def run(verb, timeout, stdin=subprocess.DEVNULL):
    """One command of rig-run."""
    child = subprocess.Popen([HERE / "rig-run", verb], stdin=stdin, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             start_new_session=True)
    try:
        out, err = child.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        raise Failed(f"rig-run {verb} took more than {timeout} s") from None
    finally:
        if child.returncode is None:
            # A start cut off half-way could still come through after the stop.
            try:
                child.wait(5)
            except subprocess.TimeoutExpired:
                os.killpg(child.pid, signal.SIGKILL)
    if child.returncode:
        raise Failed(err.decode(errors="replace").strip() or f"rig-run {verb} failed")
    return out


def lock():
    return Held("the rig", HERE / "rig-run", "hold")


def stay_awake():
    """Closing the lid still sleeps, as it must for a laptop in a bag."""
    return Held("systemd-inhibit", "systemd-inhibit", "--what=idle:sleep", "--mode=block",
                "--who=driftwm bench", "--why=a benchmark is running",
                "/bin/sh", "-c", "echo held; exec cat >/dev/null")


def time_limit():
    """How long the rig lets a run go on, in seconds."""
    out = run("check", 60).decode().strip()
    if not out.isdigit():
        raise Failed(f"the rig's time limit is not a number: {out!r}")
    return int(out) / 1e6


def pack(file, binaries, video, plan):
    """Writes the payload as a tar: the code, the driftwm builds by entry
    name, the video and the plan."""
    # Without dereference, the second copy of a build that cargo keeps under
    # two names would be a link.
    with tarfile.open(fileobj=file, mode="w", dereference=True) as tar:
        def keep(member):
            return None if "__pycache__" in member.name else member

        for name in PAYLOAD:
            tar.add(HERE / name, name, filter=keep)
        for entry, path in binaries.items():
            tar.add(path, f"bin/{entry}")
        if video:
            tar.add(video, "video.webm")
        data = json.dumps(plan).encode()
        member = tarfile.TarInfo("plan.json")
        member.size = len(data)
        tar.addfile(member, io.BytesIO(data))


def stage(binaries, video, plan):
    # Not straight into the pipe: a tarfile that a signal leaves open writes
    # its end later, when the pipe is closed.
    with tempfile.TemporaryFile() as file:
        pack(file, binaries, video, plan)
        file.seek(0)
        run("stage", 600, file)


def start():
    """Starts the round; its main process and its invocation."""
    out = run("start", 120).decode()
    unit = dict(line.partition("=")[::2] for line in out.splitlines())
    if not unit.get("MainPID", "").isdigit() or not unit.get("InvocationID"):
        raise Failed("the round ended at once")
    return int(unit["MainPID"]), unit["InvocationID"]


def stop():
    run("stop", 60)


def wait(pid, broken, tick=10):
    """Waits for the round to end. Asks `broken` every `tick` seconds, and
    returns the reason if it gives one. Nothing else: whatever this process
    does shows up in the measurement."""
    try:
        fd = os.pidfd_open(pid)
    except OSError:
        return None
    try:
        poll = select.poll()
        poll.register(fd, select.POLLIN)
        while not poll.poll(tick * 1000):
            if reason := broken():
                return reason
        return None
    finally:
        os.close(fd)


def wait_until_down(seconds=30):
    """The unit has steps of its own after the round: the screen goes back."""
    end = time.monotonic() + seconds
    while undo.rig_state()[0] not in ("inactive", "failed"):
        if time.monotonic() > end:
            raise Failed(f"the rig's unit did not end within {seconds} s")
        time.sleep(0.5)


def verdict(results):
    """Why a round that nobody here stopped does not count, by the last line
    of its results that is not a note about its stop; None when it does."""
    for line in reversed(results.splitlines()):
        try:
            last = json.loads(line)
            if last["kind"] == "note":
                continue
            if last["kind"] == "end":
                if last["ok"] is True:
                    return None
                if str(last["reason"]).endswith("stopped by signal 15"):
                    return "the rig stopped it, because the screen was switched away or its time limit was reached"
                return str(last["reason"])
        except (ValueError, KeyError, TypeError):
            pass
        break
    return "its results have no end"
