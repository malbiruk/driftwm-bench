"""The display as the kernel shows it, through a descriptor that is nobody's
master: its modes, and which framebuffer each plane holds."""

import ctypes
import errno
import fcntl
import os
import struct
import time

CLIENT_CAP_UNIVERSAL_PLANES = 2
CONNECTOR = "<4Q12I"
CRTC = struct.Struct("<Q7I")
MODE = struct.Struct("<I10H3I32s")
PLANE = struct.Struct("<6IQ")


def request(number, size=0, direction=3):
    return direction << 30 | size << 16 | ord("d") << 8 | number


DROP_MASTER = request(0x1F, direction=0)
SET_CLIENT_CAP = request(0x0D, 16, direction=1)
GET_RESOURCES = request(0xA0, 64)
GET_CRTC = request(0xA1, CRTC.size + MODE.size)
GET_CONNECTOR = request(0xA7, struct.calcsize(CONNECTOR))
GET_PLANE_RESOURCES = request(0xB5, 16)
GET_PLANE = request(0xB6, PLANE.size)


def read_mode(raw):
    """A drm_mode_modeinfo as {"width", "height", "refresh"}, or None. The
    rate is cut to mHz as the strictest reader of a config does it, which takes
    a configured rate only when it is the same to the last digit."""
    clock, width, _, _, total_width, _, height, _, _, total_height, *_ = MODE.unpack(raw)
    if not clock or not total_width or not total_height:
        return None
    refresh = (clock * 1_000_000 // total_width + total_height // 2) // total_height
    return {"width": width, "height": height, "refresh": refresh / 1000}


class Display:
    """Whoever opens the node while no compositor holds it becomes its master,
    and no compositor could set a mode after that: so the right is given up
    at once. The kernel lets its first holder do that without root."""

    def __init__(self, path):
        self.fd = os.open(path, os.O_RDWR | os.O_CLOEXEC)
        try:
            try:
                fcntl.ioctl(self.fd, DROP_MASTER)
            except OSError as error:
                # This descriptor never was the master, because another one
                # is: EACCES to a user, EINVAL to root.
                if error.errno not in (errno.EACCES, errno.EINVAL):
                    raise
            fcntl.ioctl(self.fd, SET_CLIENT_CAP, struct.pack("<QQ", CLIENT_CAP_UNIVERSAL_PLANES, 1))
            self.crtcs = self.ids(GET_RESOURCES, "<4Q8I", array=1, count=5)
            self.planes = self.ids(GET_PLANE_RESOURCES, "<QI4x", array=0, count=1)
        except OSError:
            self.close()
            raise

    def close(self):
        os.close(self.fd)

    def items(self, number, layout, array, count, size, known=()):
        """The raw items of a list: asked once for its length, then for them.
        The other lists' lengths go in as 0, so the kernel leaves them out."""
        fields = [0] * len(struct.unpack(layout, bytes(struct.calcsize(layout))))
        for place, value in known:
            fields[place] = value
        length = struct.unpack(layout, fcntl.ioctl(self.fd, number, struct.pack(layout, *fields)))[count]
        items = ctypes.create_string_buffer(max(1, length) * size)
        fields[array], fields[count] = ctypes.addressof(items), length
        fcntl.ioctl(self.fd, number, struct.pack(layout, *fields))
        return [items.raw[at * size:(at + 1) * size] for at in range(length)]

    def ids(self, *where, **places):
        return [int.from_bytes(item, "little") for item in self.items(*where, **places, size=4)]

    def modes(self, connector):
        """The modes of a connector, by its number, as the kernel last read
        them."""
        raw = self.items(GET_CONNECTOR, CONNECTOR, array=1, count=4, size=MODE.size, known=[(8, connector)])
        return [mode for mode in map(read_mode, raw) if mode]

    def lit(self):
        """(crtc id, mode) of the display that is on, or (None, None)."""
        for crtc in self.crtcs:
            answer = fcntl.ioctl(self.fd, GET_CRTC, CRTC.pack(0, 0, crtc, *[0] * 5) + bytes(MODE.size))
            valid, mode = CRTC.unpack_from(answer)[7], read_mode(answer[CRTC.size:])
            if valid and mode:
                return crtc, mode
        return None, None

    def framebuffers(self, crtc):
        """{plane id: framebuffer id} of every plane lit, the pointer's and
        scanned-out windows' included."""
        planes = {}
        for plane in self.planes:
            _, on, framebuffer, *_ = PLANE.unpack(
                fcntl.ioctl(self.fd, GET_PLANE, PLANE.pack(plane, 0, 0, 0, 0, 0, 0)))
            if on == crtc and framebuffer:
                planes[plane] = framebuffer
        return planes

    def frames(self, seconds):
        """(how often a second any plane got a new framebuffer, None), or
        (None, why that is not known). Asks four times a refresh."""
        crtc, mode = self.lit()
        if crtc is None:
            return None, "the display is off"
        refresh = 1 / mode["refresh"]
        changes = polls = missed = 0
        start = last = time.monotonic()
        before = self.framebuffers(crtc)
        while last - start < seconds:
            time.sleep(max(0, start + (polls + 1) * refresh / 4 - time.monotonic()))
            polls += 1
            now = time.monotonic()
            # Pictures can have come and gone unseen in a gap this long.
            missed += now - last if now - last > refresh else 0
            last = now
            after = self.framebuffers(crtc)
            changes += after != before
            before = after
        if missed > 0.05 * (last - start):
            return None, "the display was not read often enough to count its pictures"
        return round(changes / (last - start), 2), None
