import os
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import json
import pytest

BENCH = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(BENCH), str(BENCH / "tests")]

from fake_compositor import Server  # noqa: E402


@pytest.fixture
def probe(tmp_path):
    """Starts probe.py against a server on the other end of a socket pair."""
    started = []

    def start(*words, **server):
        ours, theirs = socket.socketpair()
        fake = Server(ours, **server)
        threading.Thread(target=fake.serve, daemon=True).start()
        process = subprocess.Popen(
            [sys.executable, "-I", "-B", str(BENCH / "probe.py"), *words], pass_fds=[theirs.fileno()],
            env={**os.environ, "WAYLAND_SOCKET": str(theirs.fileno())},
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        theirs.close()
        started.append((process, ours))
        return process, fake

    yield start
    for process, ours in started:
        process.kill()
        process.communicate()
        ours.close()


def wait_for(look, limit=5):
    deadline = time.monotonic() + limit
    while not (found := look()):
        assert time.monotonic() < deadline, "nothing came"
        time.sleep(0.01)
    return found


def lines(path):
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def test_outputs_reads_the_current_mode(probe):
    process, _ = probe("--outputs")
    out, _ = process.communicate(timeout=10)
    assert json.loads(out) == [{"name": "FAKE-1", "width": 1920, "height": 1080, "refresh": 60.0, "scale": 1}]


def test_a_still_window_draws_once_and_answers_the_ping(probe, tmp_path):
    status = tmp_path / "status"
    process, fake = probe("--app-id", "a", "--status", str(status), "--size", "200x100")
    assert wait_for(lambda: lines(status)) == [{"size": [200, 100]}]
    time.sleep(0.3)
    process.send_signal(signal.SIGUSR1)
    assert wait_for(lambda: lines(status)[1:]) == [{"size": [200, 100]}]
    assert [entry[0] for entry in fake.log].count("commit") == 1
    assert ("pong", 77) in fake.log
    assert ("damage", 200, 100) in fake.log


def test_the_square_flips_as_often_as_told_and_damages_only_itself(probe, tmp_path):
    status = tmp_path / "status"
    process, fake = probe("--app-id", "a", "--status", str(status), "--toggle", "20")
    wait_for(lambda: lines(status))
    first = len(fake.log)
    time.sleep(1)
    frames = [entry for entry in fake.log[first:] if entry[0] == "commit"]
    assert 17 <= len(frames) <= 23
    assert all(here != there for here, there in zip(frames, frames[1:]))
    assert {entry[1:] for entry in fake.log[first:] if entry[0] == "damage"} == {(10, 10)}


def test_the_size_the_compositor_asks_for_is_taken(probe, tmp_path):
    status = tmp_path / "status"
    _, fake = probe("--app-id", "a", "--status", str(status), "--fullscreen", "--colour", "ffffff",
                    configure=[(0, 0), (1920, 1080)])
    wait_for(lambda: lines(status))
    wait_for(lambda: ("buffer", 1920, 1080) in fake.log)
    assert ("fullscreen",) in fake.log


def test_pixels_have_the_colour_asked_for(probe, tmp_path):
    status = tmp_path / "status"
    _, fake = probe("--app-id", "a", "--status", str(status), "--size", "50x50", "--colour", "102030")
    wait_for(lambda: lines(status))
    pixels = os.pread(fake.fds[0], 2 * 50 * 50 * 4, 0)
    assert pixels[:4] == bytes((0x30, 0x20, 0x10, 0xFF))
    plain, marked = pixels[:10000], pixels[10000:]
    assert sum(plain[at:at + 4] != marked[at:at + 4] for at in range(0, 10000, 4)) == 100


def test_a_window_that_never_maps_reports_nothing(probe, tmp_path):
    process, _ = probe("--app-id", "a", "--status", str(tmp_path / "status"), maps=False)
    time.sleep(0.5)
    assert process.poll() is None
    assert lines(tmp_path / "status") == []


def test_a_compositor_that_goes_away_ends_it_with_a_reason(probe, tmp_path):
    process, fake = probe("--app-id", "a", "--status", str(tmp_path / "status"))
    wait_for(lambda: lines(tmp_path / "status"))
    fake.sock.shutdown(socket.SHUT_RDWR)
    _, err = process.communicate(timeout=5)
    assert process.returncode == 1
    assert "closed the connection" in err
