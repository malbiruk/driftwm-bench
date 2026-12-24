#!/usr/bin/env python3
"""Stand-ins for foot and mpv, by the name it is called with. FAKE: never-map
keeps their windows away, small makes them too small, short makes foot's
window 13 px short of its height with the same grid, shrinks does so from
foot's second answer on, silent leaves foot's later questions unanswered and
garbled answers them with no width; with -later each starts with the third
answer. mixed is silent in bench-term-1 and shrinks in the other terminals.
resized gives foot another grid once it was asked its window's size.
software, mute and slow are about what mpv says: slow drops ten pictures a
second, and counts them anew each second. An mpv that wants a border gets a
window with a title bar, and has less room for its picture. foot writes the
time of each question for its window's size to `questions` beside itself."""

import fcntl
import json
import os
import pty
import signal
import socket
import struct
import sys
import termios
import time

FAKE = os.environ.get("FAKE", "")


def foot():
    command = [word for word in sys.argv[1:] if not word.startswith("--")]
    child, master = pty.fork()
    if not child:
        os.execvp(command[0], command)
    asked_for = next(word.partition("=")[2] for word in sys.argv if word.startswith("--window-size-pixels="))
    width, height = map(int, asked_for.split("x"))
    width, height = {"small": (width - 24, height), "short": (width, height - 13)}.get(FAKE, (width, height))
    if FAKE != "never-map":
        time.sleep(0.2)
        fcntl.ioctl(master, termios.TIOCSWINSZ, struct.pack("4H", 23, width // 8, width, 437))
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    asked = 0
    while True:
        try:
            said = os.read(master, 1000)
        except OSError:
            sys.exit(0)
        if FAKE != "never-map" and b"\033[14;2t" in said:
            asked, at = asked + 1, time.time()
            # Answered before the note, which a busy disk can hold up; and
            # the note is not cut short by the stop that the answer allows.
            signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM})
            kind = FAKE
            if FAKE == "mixed":
                kind = "silent" if "--app-id=bench-term-1" in sys.argv else "shrinks"
            odd = kind.removesuffix("-later") if asked > (2 if kind.endswith("-later") else 1) else ""
            if odd == "garbled":
                os.write(master, b"\033[4;450t")
            elif odd != "silent":
                os.write(master, b"\033[4;%d;%dt" % (437 if odd == "shrinks" else height, width))
            if FAKE == "resized":
                fcntl.ioctl(master, termios.TIOCSWINSZ, struct.pack("4H", 24, width // 8, width, 456))
            with open(os.path.join(os.path.dirname(sys.argv[0]), "questions"), "a") as questions:
                questions.write(f"{at}\n")
            signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGTERM})


def mpv():
    path = next(word.partition("=")[2] for word in sys.argv if word.startswith("--input-ipc-server="))
    full = "--fullscreen=yes" in sys.argv
    width, height = (1920, 1080) if full else (1280, 720)
    if FAKE == "small" or "--no-border" not in sys.argv:
        width, height = width - 4, height - 27
    values = {"vo-configured": FAKE != "never-map", "osd-width": width, "osd-height": height,
              "hwdec-current": "no" if FAKE == "software" else "vaapi",
              "fullscreen": full, "current-vo": "gpu", "frame-drop-count": 0}
    if FAKE == "mute":
        del values["fullscreen"]
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(path)
    listener.listen()
    while True:
        client, _ = listener.accept()
        for line in client.makefile():
            question = json.loads(line)
            name = question["command"][1]
            if FAKE == "slow":
                values["frame-drop-count"] = int(time.monotonic() % 1 * 10)
            answer = {"request_id": question["request_id"], "error": "success", "data": values[name]} \
                if name in values else {"request_id": question["request_id"], "error": "property unavailable"}
            client.sendall(b'{"event":"idle"}\n' + json.dumps(answer).encode() + b"\n")


if __name__ == "__main__":
    {"foot": foot, "mpv": mpv}[os.path.basename(sys.argv[0])]()
