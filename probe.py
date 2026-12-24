#!/usr/bin/env python3
"""A window of one colour that redraws exactly as often as it is told, and
tells once it is on screen.

    probe.py --app-id ID --status FILE [--size WxH] [--colour RRGGBB]
             [--fullscreen] [--toggle N]
    probe.py --outputs

--toggle flips a 10 px square N times a second. FILE gets one JSON line when
the first frame is on screen, and one for every SIGUSR1: {"size"}. --outputs prints the compositor's outputs and ends.
Speaks the wire protocol itself, over WAYLAND_DISPLAY or the descriptor in
WAYLAND_SOCKET, so it needs nothing beyond python3."""

import argparse
import array
import json
import os
import select
import signal
import socket
import struct
import sys
import time

SQUARE = 10
XRGB8888 = 1


def u32(*values):
    return struct.pack(f"<{len(values)}I", *values)


def text(value):
    raw = value.encode() + b"\0"
    return u32(len(raw)) + raw + b"\0" * (-len(raw) % 4)


def string(body, at):
    (length,) = struct.unpack_from("<I", body, at)
    return body[at + 4:at + 4 + length - 1].decode(), at + 4 + length + (-length % 4)


def connect():
    inherited = os.environ.pop("WAYLAND_SOCKET", None)
    if inherited is not None:
        return socket.socket(fileno=int(inherited))
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.connect(os.path.join(os.environ["XDG_RUNTIME_DIR"], os.environ.get("WAYLAND_DISPLAY", "wayland-0")))
    return sock


class Wayland:
    def __init__(self, sock):
        self.sock = sock
        self.next_id = 2
        self.handlers = {1: self.on_display}
        self.buffer = b""
        self.offered = {}
        self.registry = self.new_id(self.on_registry)
        self.send(1, 1, u32(self.registry))
        self.roundtrip()

    def on_display(self, opcode, body):
        if opcode == 0:
            _, code = struct.unpack_from("<II", body)
            raise RuntimeError(f"protocol error {code}: {string(body, 8)[0]}")
        self.handlers.pop(struct.unpack_from("<I", body)[0], None)

    def on_registry(self, opcode, body):
        if opcode == 0:
            interface, at = string(body, 4)
            name, version = struct.unpack_from("<I", body)[0], struct.unpack_from("<I", body, at)[0]
            self.offered.setdefault(interface, []).append((name, version))

    def new_id(self, handler=None):
        oid = self.next_id
        self.next_id += 1
        self.handlers[oid] = handler or (lambda opcode, body: None)
        return oid

    def send(self, oid, opcode, body=b"", fd=None):
        data = struct.pack("<II", oid, (8 + len(body)) << 16 | opcode) + body
        if fd is None:
            self.sock.sendall(data)
        else:
            self.sock.sendmsg([data], [(socket.SOL_SOCKET, socket.SCM_RIGHTS, array.array("i", [fd]))])

    def bind(self, interface, version, handler=None, number=0):
        """Global `number` of that kind, in the older of the two versions."""
        if len(self.offered.get(interface, ())) <= number:
            raise RuntimeError(f"the compositor offers no {interface}")
        name, offered = self.offered[interface][number]
        if interface == "wl_compositor" and offered < version:
            raise RuntimeError(f"{interface} is version {offered}, {version} needed")
        version = min(version, offered)
        oid = self.new_id(handler)
        self.send(self.registry, 0, u32(name) + text(interface) + u32(version, oid))
        return oid

    def dispatch(self):
        data = self.sock.recv(1 << 16)
        if not data:
            raise RuntimeError("the compositor closed the connection")
        self.buffer += data
        while len(self.buffer) >= 8:
            oid, word = struct.unpack_from("<II", self.buffer)
            size = word >> 16
            if size < 8:
                raise RuntimeError(f"a message of {size} bytes")
            if len(self.buffer) < size:
                break
            body, self.buffer = self.buffer[8:size], self.buffer[size:]
            self.handlers.get(oid, lambda opcode, body: None)(word & 0xFFFF, body)

    def roundtrip(self):
        done = []
        self.send(1, 0, u32(self.new_id(lambda opcode, body: done.append(True))))
        while not done:
            self.dispatch()


def outputs(wayland):
    found = []
    for number in range(len(wayland.offered.get("wl_output", ()))):
        output = {"name": None, "width": None, "height": None, "refresh": None, "scale": 1}

        def on_output(opcode, body, output=output):
            if opcode == 1:
                flags, width, height, refresh = struct.unpack_from("<Iiii", body)
                if flags & 1:
                    output.update(width=width, height=height, refresh=refresh / 1000)
            elif opcode == 3:
                output["scale"] = struct.unpack_from("<i", body)[0]
            elif opcode == 4:
                output["name"] = string(body, 0)[0]

        wayland.bind("wl_output", 4, on_output, number)
        found.append(output)
    wayland.roundtrip()
    return found


class Window:
    def __init__(self, wayland, app_id, size, colour, fullscreen, status):
        self.wayland, self.size, self.status = wayland, size, status
        # Memory order is B, G, R, X.
        self.pixel = bytes.fromhex(colour)[::-1] + b"\xff"
        self.presented = False
        self.wanted, self.drawn = size, None
        self.buffers, self.shown = [], 0
        compositor = wayland.bind("wl_compositor", 4)
        self.shm = wayland.bind("wl_shm", 1)
        self.wm = wayland.bind("xdg_wm_base", 1, self.on_wm)
        self.presentation = wayland.bind("wp_presentation", 1)
        self.surface, self.xdg = wayland.new_id(), wayland.new_id(self.on_surface)
        self.toplevel = wayland.new_id(self.on_toplevel)
        wayland.send(compositor, 0, u32(self.surface))
        wayland.send(self.wm, 2, u32(self.xdg, self.surface))
        wayland.send(self.xdg, 1, u32(self.toplevel))
        wayland.send(self.toplevel, 2, text(app_id))
        wayland.send(self.toplevel, 3, text(app_id))
        if fullscreen:
            wayland.send(self.toplevel, 11, u32(0))
        wayland.send(self.surface, 6)

    def on_wm(self, opcode, body):
        self.wayland.send(self.wm, 3, body)

    def on_toplevel(self, opcode, body):
        if opcode == 0:
            width, height = struct.unpack_from("<ii", body)
            # 0 leaves the size to the client.
            self.wanted = (width or self.size[0], height or self.size[1])
        elif opcode == 1:
            raise RuntimeError("the compositor closed the window")

    def on_surface(self, opcode, body):
        self.wayland.send(self.xdg, 4, body)
        if self.drawn != self.wanted:
            self.allocate(*self.wanted)
        self.commit(*self.wanted)

    def allocate(self, width, height):
        """Two whole pictures, one with the square and one without, which never
        change: a redraw costs this client next to nothing, and a picture the
        compositor still holds can be handed over again."""
        for buffer in self.buffers:
            self.wayland.send(buffer, 0)
        stride = width * 4
        plain = self.pixel * (width * height)
        marked = bytearray(plain)
        side = min(SQUARE, width, height)
        for row in range(side):
            marked[row * stride:row * stride + side * 4] = bytes(255 - part for part in self.pixel) * side
        fd = os.memfd_create("probe", os.MFD_CLOEXEC)
        with os.fdopen(fd, "wb") as file:
            file.write(plain)
            file.write(marked)
            file.flush()
            pool = self.wayland.new_id()
            self.wayland.send(self.shm, 0, u32(pool, 2 * len(plain)), fd=fd)
        self.buffers = [self.wayland.new_id(), self.wayland.new_id()]
        for number, buffer in enumerate(self.buffers):
            self.wayland.send(pool, 0, u32(buffer, number * len(plain), width, height, stride, XRGB8888))
        self.wayland.send(pool, 1)
        self.drawn = (width, height)

    def commit(self, width, height):
        self.wayland.send(self.surface, 1, u32(self.buffers[self.shown], 0, 0))
        self.wayland.send(self.surface, 9, u32(0, 0, width, height))
        if not self.presented:
            self.wayland.send(self.presentation, 1, u32(self.surface, self.wayland.new_id(self.on_feedback)))
        self.wayland.send(self.surface, 6)

    def toggle(self):
        if self.drawn:
            self.shown = 1 - self.shown
            self.commit(SQUARE, SQUARE)

    def on_feedback(self, opcode, body):
        if opcode == 1 and not self.presented:
            self.presented = True
            self.report()

    def report(self, *_):
        os.write(self.status, (json.dumps({"size": self.drawn}) + "\n").encode())


def run(window, rate):
    wayland = window.wayland
    due = time.monotonic()
    while True:
        wait = max(0, due - time.monotonic()) if rate else None
        if select.select([wayland.sock], [], [], wait)[0]:
            wayland.dispatch()
        if rate and time.monotonic() >= due:
            window.toggle()
            # After a stall it goes on from now instead of catching up.
            due = max(due + 1 / rate, time.monotonic())


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--outputs", action="store_true")
    parser.add_argument("--app-id")
    parser.add_argument("--status")
    parser.add_argument("--size", default="640x360")
    parser.add_argument("--colour", default="808080")
    parser.add_argument("--fullscreen", action="store_true")
    parser.add_argument("--toggle", type=float, default=0)
    args = parser.parse_args()
    if not args.outputs and not (args.app_id and args.status):
        parser.error("--app-id and --status, or --outputs")
    wayland = Wayland(connect())
    if args.outputs:
        print(json.dumps(outputs(wayland)))
        return 0
    status = os.open(args.status, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_CLOEXEC, 0o600)
    size = tuple(int(part) for part in args.size.split("x"))
    window = Window(wayland, args.app_id, size, args.colour, args.fullscreen, status)
    signal.signal(signal.SIGUSR1, window.report)
    run(window, args.toggle)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, RuntimeError) as error:
        sys.exit(f"probe: {error}")
