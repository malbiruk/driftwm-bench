"""The programs each compositor is shown: terminals, a video, our own window."""

import fcntl
import json
import os
import re
import select
import signal
import socket
import struct
import subprocess
import sys
import termios
import time

from . import compositor, counters

MAP_LIMIT = 15
ANSWER_LIMIT = 2
SCREEN = (1920, 1080)


class Failed(Exception):
    """The screen does not show what the scene is about."""


class WrongSize(Failed):
    """A window is known to be of another size than the scene's, so no
    attempt at the scene showed the picture it is about."""


class Client:
    """`words` run in a session of their own, with the output in a file.
    `marks` are the things a reader of its numbers has to know."""

    def __init__(self, running, name, words):
        self.name, self.marks = name, []
        self.sized = running.about.get("sizes_windows", True)
        self.log = running.folder / f"{name}.log"
        with open(self.log, "wb") as log:
            self.process = subprocess.Popen(words, env=running.env, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                            cwd=running.env["HOME"], start_new_session=True)
        running.session.client(self.process.pid)

    def need_alive(self):
        code = self.process.poll()
        if code is not None:
            raise Failed(f"{self.name} ended by itself, with {code}: {self.log_tail()}")

    def log_tail(self):
        return (counters.text(self.log) or "")[-1000:]

    def wait_shown(self):
        deadline = time.monotonic() + MAP_LIMIT
        while not self.shown():
            self.need_alive()
            if time.monotonic() > deadline:
                raise Failed(f"{self.name} did not show a window within {MAP_LIMIT} s: {self.log_tail()}")
            time.sleep(0.1)

    def look(self):
        """What it says of itself now; Failed when that is not the scene."""

    def begin(self):
        """Before a window of measuring."""
        self.marks = []
        self.look()

    def tick(self):
        """Every few seconds of that window."""

    def end(self):
        """After it: what this client has to say."""
        return self.look()

    def after_counts(self):
        """After each attempt's last count, where a question disturbs
        nothing counted. end() has looked at most clients already."""

    def mark(self, text):
        if text not in self.marks:
            self.marks.append(text)

    def need_size(self, found, wanted, what="{}x{}"):
        """Where a compositor can't be told sizes, another one is marked. The
        whole screen is the whole screen everywhere."""
        if found == wanted:
            return
        if not found:
            raise Failed(f"{self.name} is of unknown size")
        text = f"{self.name} is {what.format(*found)}, not {what.format(*wanted)}"
        if self.sized or wanted == SCREEN:
            raise WrongSize(text)
        self.mark(text)

    def ask_to_stop(self):
        try:
            os.killpg(self.process.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass

    def stop(self):
        try:
            self.process.wait(3)
        except subprocess.TimeoutExpired:
            os.killpg(self.process.pid, signal.SIGKILL)
            self.process.wait()


class Terminal(Client):
    """foot, running `command`. Its config names no colours: their section is
    called differently from version to version, and the built-in ones are the
    same for every compositor."""

    def __init__(self, running, name, command=("sleep", "infinity"), size=(800, 450)):
        super().__init__(running, name, ["foot", f"--config={compositor.CONFIGS / 'foot.ini'}",
                                         "--window-size-pixels={}x{}".format(*size), f"--app-id={name}",
                                         f"--title={name}", *command])
        self.size, self.grid, self.window_size = size, None, None

    def tty(self):
        """The terminal of the program foot runs, opened, or None."""
        for pid, process in counters.processes().items():
            if process["ppid"] == self.process.pid:
                try:
                    return os.open(f"/proc/{pid}/fd/0", os.O_RDWR | os.O_NOCTTY)
                except OSError:
                    continue
        return None

    def winsize(self):
        """(rows, columns, width, height) of its terminal, or None."""
        tty = self.tty()
        if tty is None:
            return None
        try:
            return struct.unpack("4H", fcntl.ioctl(tty, termios.TIOCGWINSZ, bytes(8)))
        except OSError:
            return None
        finally:
            os.close(tty)

    def shown(self):
        """foot tells its terminal the size once the compositor has
        configured the window, and no earlier."""
        self.grid = self.winsize()
        return bool(self.grid and self.grid[2] and self.grid[3])

    def wait_shown(self):
        """Asks the window's size here, once, before the scene settles: foot
        draws again after each question."""
        super().wait_shown()
        self.window_size, why = self.window()
        if why:
            raise Failed(f"{self.name} gave no size when asked: {why}")

    def window(self):
        """((width, height), None) of the window, as foot answers XTWINOPS
        14;2 on its terminal, or (None, why not). The terminal's own size holds
        whole cells only. While it asks, the terminal does not echo, which
        would put the answer on the screen, nor wait for a line's end."""
        tty = self.tty()
        if tty is None:
            return None, "the program in it is gone"
        answer, closed = b"", False
        try:
            saved = termios.tcgetattr(tty)
            quiet = [*saved[:3], saved[3] & ~(termios.ICANON | termios.ECHO), *saved[4:6], list(saved[6])]
            quiet[6][termios.VMIN] = quiet[6][termios.VTIME] = 0
            termios.tcsetattr(tty, termios.TCSANOW, quiet)
            try:
                termios.tcflush(tty, termios.TCIFLUSH)
                os.write(tty, b"\033[14;2t")
                deadline = time.monotonic() + ANSWER_LIMIT
                while not answer.endswith(b"t"):
                    if not select.select([tty], [], [], max(0, deadline - time.monotonic()))[0]:
                        break
                    more = os.read(tty, 64)
                    if not more:
                        closed = True
                        break
                    answer += more
            finally:
                termios.tcsetattr(tty, termios.TCSANOW, saved)
        except (OSError, termios.error) as error:
            return None, f"its terminal failed: {error}"
        finally:
            os.close(tty)
        found = re.fullmatch(rb"\033\[4;(\d+);(\d+)t", answer)
        if found:
            return (int(found.group(2)), int(found.group(1))), None
        if closed:
            return None, "its terminal was closed"
        if not answer:
            return None, f"no answer within {ANSWER_LIMIT} s"
        if not answer.endswith(b"t"):
            return None, f"only {answer!r} within {ANSWER_LIMIT} s"
        return None, f"an answer that is no size: {answer!r}"

    def look(self):
        """With no byte through the terminal: the window keeps the size it
        answered while the terminal keeps its own."""
        grid = self.winsize()
        if grid is None:
            raise Failed(f"{self.name}'s terminal has no size to read")
        if grid != self.grid:
            raise WrongSize(f"{self.name} changed size after it was shown, from {cells(self.grid)} to {cells(grid)}")
        self.need_size(self.window_size, self.size)
        return {"columns": grid[1], "rows": grid[0], "width": self.window_size[0], "height": self.window_size[1]}

    def after_counts(self):
        """Asks the window's size again: one made shorter than a row keeps its
        grid. No count sees what foot draws after the question."""
        now, why = self.window()
        if why:
            raise Failed(f"{self.name} gave no size when asked again: {why}")
        if now != self.window_size:
            was, now = ("{}x{}".format(*size) for size in (self.window_size, now))
            raise WrongSize(f"{self.name} changed size after it was shown, from {was} to {now}")


def cells(winsize):
    return "{1}x{0} cells in {2}x{3} px".format(*winsize)


class Video(Client):
    RATE = 30

    def __init__(self, running, name, fullscreen):
        self.socket = running.folder / "mpv"
        self.socket.unlink(missing_ok=True)
        self.ipc, self.fullscreen = None, fullscreen
        super().__init__(running, name, [
            "mpv", "--no-config", "--hwdec=auto-safe", "--no-audio", "--loop", "--no-osc", "--osd-level=0",
            "--no-input-terminal", "--no-border", "--geometry=1280x720",
            f"--fullscreen={'yes' if fullscreen else 'no'}", f"--wayland-app-id={name}", f"--title={name}",
            f"--input-ipc-server={self.socket}", str(compositor.HOME / "video.webm")])

    def ask(self, name):
        if self.ipc is None:
            try:
                self.ipc = Ipc(self.socket)
            except OSError:
                return None
        return self.ipc.ask(name)

    def shown(self):
        return bool(self.ask("vo-configured")) and bool(self.ask("osd-width"))

    def look(self):
        said = {"width": self.ask("osd-width"), "height": self.ask("osd-height"), "fullscreen": self.ask("fullscreen"),
                "hwdec": self.ask("hwdec-current")}
        if said["fullscreen"] is not self.fullscreen:
            raise Failed(f"{self.name} says {said['fullscreen']} to being fullscreen, not {self.fullscreen}")
        size = (said["width"], said["height"])
        self.need_size(None if None in size else size, SCREEN if self.fullscreen else (1280, 720))
        if said["hwdec"] in (None, "no"):
            self.mark("the video was decoded by the CPU" if said["hwdec"] else "the player does not say what decodes")
        return said

    def begin(self):
        super().begin()
        self.began, self.dropped, self.last = time.monotonic(), 0, self.ask("frame-drop-count") or 0

    def tick(self):
        """Its count starts again from 0 each time the video does."""
        now = self.ask("frame-drop-count")
        if now is not None:
            self.dropped += now - self.last if now >= self.last else now
            self.last = now

    def end(self):
        self.tick()
        share = self.dropped / (self.RATE * (time.monotonic() - self.began))
        if share > 0.01:
            self.mark(f"the player dropped {100 * share:.1f} % of the video's pictures")
        return {**self.look(), "dropped": self.dropped}

    def stop(self):
        super().stop()
        if self.ipc:
            self.ipc.close()


class Ipc:
    """mpv's JSON socket. An answer can come after its question was given up:
    the numbers tell a late one from the one waited for."""

    def __init__(self, path):
        self.socket = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            self.socket.connect(str(path))
        except OSError:
            self.socket.close()
            raise
        self.number, self.buffer = 0, b""

    def close(self):
        self.socket.close()

    def ask(self, name, limit=2):
        """A property's value, or None when it has none or none came."""
        self.number += 1
        question = {"command": ["get_property", name], "request_id": self.number}
        deadline = time.monotonic() + limit
        try:
            self.socket.settimeout(limit)
            self.socket.sendall(json.dumps(question).encode() + b"\n")
            while True:
                line, found, rest = self.buffer.partition(b"\n")
                if found:
                    self.buffer = rest
                    answer = json.loads(line)
                    if answer.get("request_id") == self.number and "event" not in answer:
                        return answer.get("data")
                    continue
                self.socket.settimeout(max(0.01, deadline - time.monotonic()))
                data = self.socket.recv(1 << 16)
                if not data:
                    return None
                self.buffer += data
        except (OSError, ValueError):
            return None


class Probe(Client):
    """probe.py; `options` are its own."""

    def __init__(self, running, name, *options):
        self.wanted = SCREEN if "--fullscreen" in options else (640, 360)
        self.status = running.folder / f"{name}.status"
        self.status.unlink(missing_ok=True)
        super().__init__(running, name, [sys.executable, "-I", "-B", str(compositor.HOME / "probe.py"),
                                         "--app-id", name, "--status", str(self.status), *options])

    def lines(self):
        return (counters.text(self.status) or "").splitlines()

    def shown(self):
        return bool(self.lines())

    def look(self):
        known = len(self.lines())
        self.process.send_signal(signal.SIGUSR1)
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            lines = self.lines()
            if len(lines) > known:
                said = json.loads(lines[-1])
                self.need_size(tuple(said["size"]), self.wanted)
                return said
            time.sleep(0.01)
        raise Failed(f"{self.name} does not answer: {self.log_tail()}")


def outputs(env, limit):
    """What probe.py sees of the compositor's outputs, or None."""
    try:
        done = subprocess.run([sys.executable, "-I", "-B", str(compositor.HOME / "probe.py"), "--outputs"], env=env,
                              stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=limit)
        return json.loads(done.stdout) if done.returncode == 0 else None
    except (subprocess.TimeoutExpired, ValueError):
        return None
