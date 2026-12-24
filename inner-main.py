#!/usr/bin/env python3
"""What the rig's unit runs on the test screen: inner-main.py PAYLOAD_DIR."""

import os
import socket
import sys


def ready():
    """Tell systemd at once: a round takes longer than a start may. The
    variable goes, so no compositor speaks for this program."""
    address = os.environ.pop("NOTIFY_SOCKET", None)
    if not address:
        # Everything that appears in the session is killed between two
        # visits, so this never runs in a session somebody works in.
        sys.exit("inner-main.py is started by the rig's unit only")
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
        sock.sendto(b"READY=1", "\0" + address[1:] if address.startswith("@") else address)


if __name__ == "__main__":
    ready()
    # python3 -I leaves the script's own directory out.
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from benchlib import inner
    sys.exit(inner.main(sys.argv[1]))
