#!/usr/bin/env python3
"""A Wayland server that knows just enough for probe.py, as a program that
can stand in for a compositor: it passes a config check, opens a socket, and
misbehaves as FAKE asks (deaf, never-map, ignore-term, die, helper, small,
windowed, churn, x11). x11 starts an Xwayland unless its config says no. hang-later answers two clients, the look at its socket and
the one at its mode, and nobody after them. doc leaves a folder in the runtime
directory, doc-locked one that can't be removed. busy-2 finds the GPU busy at its first
two starts and says so in a log of its own, in the runtime directory; busy-1-die
dies of something else after the first. ignore-term notes the time of
each SIGTERM in its output."""

import array
import itertools
import os
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
import tomllib

GLOBALS = [("wl_compositor", 6), ("wl_shm", 1), ("xdg_wm_base", 6), ("wp_presentation", 1), ("wl_output", 4)]


def u32(*values):
    return struct.pack(f"<{len(values)}I", *values)


def text(value):
    raw = value.encode() + b"\0"
    return u32(len(raw)) + raw + b"\0" * (-len(raw) % 4)


class Server:
    """One client. `log` gets what it did, in words."""

    def __init__(self, sock, configure=((0, 0),), answer=True, maps=True, mode=(1920, 1080, 60000), full=False):
        self.sock, self.configure, self.maps, self.mode = sock, configure, maps, mode
        self.answer, self.full = answer, full
        self.kinds = {1: "wl_display"}
        self.log, self.feedback = [], []
        self.fds = []

    def event(self, oid, opcode, body=b""):
        self.sock.sendall(struct.pack("<II", oid, (8 + len(body)) << 16 | opcode) + body)

    def serve(self):
        buffer = b""
        try:
            while True:
                data, ancillary, _, _ = self.sock.recvmsg(1 << 16, socket.CMSG_SPACE(64))
                if not data:
                    return
                for _, _, fds in ancillary:
                    self.fds += array.array("i", fds[:len(fds) // 4 * 4])
                buffer += data
                while len(buffer) >= 8:
                    oid, word = struct.unpack_from("<II", buffer)
                    if len(buffer) < word >> 16:
                        break
                    body, buffer = buffer[8:word >> 16], buffer[word >> 16:]
                    self.request(self.kinds.get(oid), oid, word & 0xFFFF, body)
        except OSError:
            return

    def request(self, kind, oid, opcode, body):
        words = struct.unpack(f"<{len(body) // 4}I", body) if body else ()
        if (kind, opcode) == ("wl_display", 0):
            if self.answer:
                self.event(words[0], 0, u32(0))
                self.event(1, 1, u32(words[0]))
        elif (kind, opcode) == ("wl_display", 1):
            for name, (interface, version) in enumerate(GLOBALS, 1):
                self.event(words[0], 0, u32(name) + text(interface) + u32(version))
            self.kinds[words[0]] = "wl_registry"
        elif kind == "wl_registry":
            interface = GLOBALS[words[0] - 1][0]
            self.kinds[words[-1]] = interface
            if interface == "wl_output":
                self.event(words[-1], 1, u32(1, *self.mode))
                self.event(words[-1], 3, u32(1))
                self.event(words[-1], 4, text("FAKE-1"))
        elif (kind, opcode) in (("wl_compositor", 0), ("wl_shm", 0)):
            self.kinds[words[0]] = {"wl_compositor": "wl_surface", "wl_shm": "wl_shm_pool"}[kind]
        elif (kind, opcode) == ("wl_shm_pool", 0):
            self.kinds[words[0]] = "wl_buffer"
            self.log.append(("buffer", words[2], words[3]))
        elif (kind, opcode) == ("xdg_wm_base", 2):
            self.kinds[words[0]], self.xdg = "xdg_surface", words[0]
            self.event(oid, 0, u32(77))
        elif (kind, opcode) == ("xdg_wm_base", 3):
            self.log.append(("pong", words[0]))
        elif (kind, opcode) == ("xdg_surface", 1):
            self.kinds[words[0]], self.toplevel = "xdg_toplevel", words[0]
        elif (kind, opcode) == ("xdg_toplevel", 11):
            self.log.append(("fullscreen",))
            if self.full:
                self.configure = [self.mode[:2]]
        elif (kind, opcode) == ("wl_surface", 1):
            self.attached = words[0]
        elif (kind, opcode) == ("wl_surface", 9):
            self.log.append(("damage", *words[2:]))
        elif (kind, opcode) == ("wp_presentation", 1):
            self.feedback.append(words[1])
        elif (kind, opcode) == ("wl_surface", 6):
            self.commit()

    def commit(self):
        if not getattr(self, "attached", None):
            if self.maps:
                for serial, size in enumerate(self.configure, 1):
                    self.event(self.toplevel, 0, u32(*size, 0))
                    self.event(self.xdg, 0, u32(serial))
            return
        self.log.append(("commit", self.attached))
        for callback in self.feedback:
            self.event(callback, 1, bytes(28))
            self.event(1, 1, u32(callback))
        self.feedback = []


def churn():
    """Work that only ever runs in threads which are gone a moment later."""
    def burn():
        end = time.thread_time() + 0.004
        while time.thread_time() < end:
            pass

    while True:
        thread = threading.Thread(target=burn)
        thread.start()
        thread.join()
        time.sleep(0.016)


def main():
    fake = os.environ.get("FAKE", "") or (open("fake").read().strip() if os.path.exists("fake") else "")
    if "--version" in sys.argv:
        print("fake 1.0")
        return
    if "--check-config" in sys.argv:
        print("Config broken" if fake == "bad-config" else "Config OK")
        return
    print("fake compositor starts", flush=True)
    if fake == "die":
        sys.exit("fake: no display")
    if fake == "bad-shader":
        print("ERROR driftwm: Failed to compile shader: a word it does not know, using default", flush=True)
    if fake == "unread-shader":
        print("ERROR driftwm: Failed to read shader dots.glsl: No such file, using default", flush=True)
    if fake.startswith("busy"):
        _, times, *then = fake.split("-")
        runtime = os.environ["XDG_RUNTIME_DIR"]
        with open(os.path.join(os.path.dirname(runtime), "starts"), "a+") as starts:
            starts.write("x")
            starts.seek(0)
            if len(starts.read()) <= int(times):
                with open(os.path.join(runtime, "fake.log"), "w") as log:
                    log.write("up\n\x1b[31mERROR\x1b[0m can't open card1: Device or resource busy (os error 16)"
                              + "." * 9999)
                sys.exit("fake: no display")
        if then == ["die"]:
            sys.exit("fake: no display")
    if fake == "ignore-term":
        signal.signal(signal.SIGTERM, lambda *_: print(f"fake: SIGTERM at {time.time()}, ignored", flush=True))
    if fake == "helper":
        # A helper that leaves its parent and its process group.
        subprocess.Popen(["sh", "-c", "setsid sleep 300 & exit 0"])
    if fake == "x11":
        with open(sys.argv[sys.argv.index("--config") + 1], "rb") as file:
            wanted = tomllib.load(file).get("xwayland", {}).get("enabled", True)
        if wanted:
            # A script's process has the script's name.
            with open("Xwayland", "w") as script:
                script.write("#!/bin/sh\nwhile :; do sleep 1; done\n")
            os.chmod("Xwayland", 0o755)
            subprocess.Popen(["./Xwayland"])
    if fake.startswith("doc"):
        # What the document portal leaves behind: the folder of its mount.
        folder = os.path.join(os.environ["XDG_RUNTIME_DIR"], "doc", "by-app")
        os.makedirs(folder)
        open(os.path.join(folder, "file"), "w").close()
        if fake == "doc-locked":
            os.chmod(folder, 0o500)
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(os.path.join(os.environ["XDG_RUNTIME_DIR"], "wayland-7"))
    listener.listen()
    if fake == "churn":
        threading.Thread(target=churn, daemon=True).start()
    if fake == "die-later":
        threading.Timer(2.5, lambda: os._exit(3)).start()
    for number in itertools.count(1):
        client, _ = listener.accept()
        mode = (1280, 800, 60000) if fake == "small" else (1920, 1080, 60000)
        server = Server(client, answer=fake != "deaf" and not (fake == "hang-later" and number > 2),
                        maps=fake != "never-map", mode=mode,
                        full=fake != "windowed")
        threading.Thread(target=server.serve, daemon=True).start()


if __name__ == "__main__":
    main()
