"""A whole `bench run` on the fake machine, with the rig's real rules."""

import io
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tarfile
import time
from pathlib import Path

import pytest
from fake_machine import BENCH, WAIT, until, write

sys.path.insert(0, str(BENCH))
from benchlib import rig  # noqa: E402


@pytest.fixture
def ready(machine):
    machine.add_rig()
    return machine


def bench_run(machine, *argv, **options):
    return machine.cli("run", *argv, "--bin", machine.path / "driftwm", **options)


def end_round(machine, line='{"kind": "end", "ok": true}'):
    write(machine.path / "round-ends", line)


def round_is_up(machine):
    until(lambda: (machine.path / "round-is-up").exists())
    until(lambda: '"rig": "1f0e"' in machine.undo_file.read_text())


def rig_is_down(machine):
    return (machine.path / "rig").read_text().startswith("inactive")


def replace(machine, module, old, new):
    source = machine.bench / f"benchlib/{module}.py"
    text = source.read_text()
    assert text.count(old) == 1
    source.write_text(text.replace(old, new))


def look_often(machine):
    """At every 10 s is too slow for a test."""
    replace(machine, "rig", "tick=10", "tick=0.05")


def wait_for_line(run, text):
    for line in run.stdout:
        if text in line:
            return
    raise AssertionError(f"ended without: {text}")


def battery_run(machine, *argv):
    """A battery part, up to the question to pull the charger out."""
    write(machine.home / ".cache/driftwm-bench/video.webm", "film")
    run = bench_run(machine, "battery", *argv)
    wait_for_line(run, "pull the charger out now")
    return run


def results(machine):
    return sorted(path.name for path in machine.home.glob(".local/share/driftwm-bench/*/*"))


def test_a_round_from_the_checks_to_the_machine_as_it_was(ready):
    before = ready.settings()
    run = bench_run(ready, "rest")
    round_is_up(ready)
    stopped = {"backup.timer": "inactive", "mirror.timer": "inactive", "run-r1.timer": "active"}
    assert ready.settings() == {
        "profile": "balanced", "brightness": 500, "bluetooth": "off", "wifi": "enabled", "timers": stopped}
    end_round(ready)
    told = run.communicate(timeout=WAIT)[0]
    assert run.returncode == 0, told
    assert ready.settings() == before and ready.clean()
    assert results(ready) == ["round-1.jsonl"]
    file = next(ready.home.glob(".local/share/driftwm-bench/*-rest/round-1.jsonl"))
    plan = json.loads(file.read_text().splitlines()[0])["plan"]
    assert (plan["part"], plan["entries"], plan["battery_controls"]) == ("rest", ["driftwm", "driftwm-again"], False)
    assert "left out: driftwm-tip, no --tip given" in told and "left out: sway, no sway installed" in told


def test_battery_rounds_start_once_the_charger_is_out(ready):
    run = battery_run(ready)
    assert ready.settings()["wifi"] == "disabled" and not ready.calls("systemctl start driftwm-rig")
    ready.plug(False)
    round_is_up(ready)
    assert (ready.path / "rig-home/bench/video.webm").read_text() == "film\n"
    plan = json.loads((ready.path / "rig-home/bench/plan.json").read_text())
    assert plan["battery_controls"] is True and plan["entries"][-1] == "console"
    end_round(ready)
    told = run.communicate(timeout=WAIT)[0]
    assert run.returncode == 0 and ready.settings()["wifi"] == "enabled" and ready.clean()
    assert "Wi-Fi: back to enabled; a VPN, or a connection without autoconnect, has to be brought up by hand" in told


def test_a_charger_that_comes_back_breaks_the_round_off(ready):
    look_often(ready)
    ready.sysfs("class/power_supply/BAT0/status", "Full")
    run = battery_run(ready, "--rounds", "2", "--round-wh", "1")
    ready.plug(False)
    round_is_up(ready)
    ready.plug(True)
    told = run.communicate(timeout=WAIT)[0]
    assert run.returncode == 1 and "round 1 does not count: the charger came back" in told
    assert results(ready) == ["broken-1.jsonl"] and ready.clean()


def test_a_battery_that_runs_low_breaks_the_round_off(ready):
    look_often(ready)
    run = battery_run(ready)
    ready.plug(False)
    round_is_up(ready)
    ready.sysfs("class/power_supply/BAT0/charge_now", 600_000)
    time.sleep(0.3)
    assert run.poll() is None and not rig_is_down(ready)
    ready.sysfs("class/power_supply/BAT0/charge_now", 599_000)
    told = run.communicate(timeout=WAIT)[0]
    assert "round 1 does not count: the battery is below 15%" in told and ready.clean()


@pytest.mark.parametrize("ended", [False, True])
def test_a_machine_that_slept_breaks_the_round_off(ready, ended):
    """Closing the lid is not held up: nobody wants a laptop awake in a bag."""
    clock = "time.clock_gettime(time.CLOCK_BOOTTIME)"
    replace(ready, "session", clock, f"{clock} + (60 if Path({str(ready.path / 'slept')!r}).exists() else 0)")
    if not ended:
        look_often(ready)
    run = bench_run(ready, "rest")
    round_is_up(ready)
    assert "--what=idle:sleep " in ready.calls("systemd-inhibit")[0]
    write(ready.path / "slept", "")
    if ended:
        end_round(ready)
    told = run.communicate(timeout=WAIT)[0]
    assert run.returncode == 1 and "round 1 does not count: the machine slept" in told
    assert results(ready) == ["broken-1.jsonl"] and ready.clean()


def log_in_elsewhere(machine):
    machine.log_in_as("tty", 6)
    write(machine.path / "screen", "second")


GONE = {
    "another login": (lambda m: m.log_in_as("wayland", 6), "other logins: you are logged in on tty4 too"),
    "switched away": (log_in_elsewhere, "login: start this in a text login"),
}


@pytest.mark.parametrize("case", GONE)
def test_an_owner_who_leaves_instead_of_pulling_the_charger_gets_everything_back(ready, case):
    before = ready.settings()
    run = battery_run(ready)
    leave, reason = GONE[case]
    leave(ready)
    told = run.communicate(timeout=WAIT)[0]
    assert run.returncode == 1 and f"stopped: {reason}" in told
    assert ready.settings() == before and ready.clean() and not ready.calls("systemctl start driftwm-rig")


def test_the_login_is_checked_once_more_before_a_round(ready):
    write(ready.path / "slow/rfkill-set", 0.4)
    run = bench_run(ready, "rest")
    until(lambda: ready.calls("rfkill block"))
    ready.log_in_as("tty", 6)
    assert "stopped: other logins: you are logged in on tty4 too" in run.communicate(timeout=WAIT)[0]
    assert ready.clean() and not ready.calls("systemctl start driftwm-rig")


def test_a_screen_that_comes_back_late_does_not_end_the_next_round(ready):
    write(ready.path / "slow/screen", 0.4)
    run = bench_run(ready, "rest", "--rounds", "2")
    round_is_up(ready)
    end_round(ready)
    run.communicate(timeout=WAIT)
    assert run.returncode == 0 and results(ready) == ["round-1.jsonl", "round-2.jsonl"]


def test_a_switch_to_another_login_of_ones_own_needs_no_help_from_the_guard(ready):
    """polkit asks whether any login of a user is active, not whether the one
    that the run was started in is."""
    before = ready.settings()
    look_often(ready)
    run = battery_run(ready)
    ready.plug(False)
    round_is_up(ready)
    write(ready.path / "screen", "nobody")
    # The rig's watcher ends its unit when the screen shows something else.
    os.kill(int((ready.path / "rig").read_text().split()[2]), signal.SIGTERM)
    wait_for_line(run, "waiting for a login of yours to be on screen")
    log_in_elsewhere(ready)
    run.communicate(timeout=WAIT)
    assert ready.settings() == before and ready.clean()


def test_a_run_names_the_units_that_are_still_paused(ready):
    write(ready.state / "paused.json", '["tailscaled.service"]')
    write(ready.path / "services/tailscaled.service", "inactive")
    run = bench_run(ready, "rest")
    round_is_up(ready)
    end_round(ready)
    assert "sudo systemctl start tailscaled.service" in run.communicate(timeout=WAIT)[0] and run.returncode == 0


@pytest.mark.parametrize("number", [signal.SIGINT, signal.SIGTERM, signal.SIGHUP])
def test_a_signal_ends_the_round_and_puts_everything_back(ready, number):
    before = ready.settings()
    run = bench_run(ready, "rest")
    round_is_up(ready)
    run.send_signal(number)
    told = run.communicate(timeout=WAIT)[0]
    assert run.returncode == 1 and f"stopped: {number.name}" in told
    assert ready.settings() == before and ready.clean()
    assert ready.calls("systemctl stop driftwm-rig.service") and results(ready) == ["broken-1.jsonl"]


def test_a_signal_while_the_round_starts_stops_it_too(ready):
    write(ready.path / "slow/start", 1)
    run = bench_run(ready, "rest")
    until(lambda: (ready.path / "round-is-up").exists())
    assert '"rig": "1f0e"' not in ready.undo_file.read_text()
    run.terminate()
    run.communicate(timeout=WAIT)
    assert ready.clean() and rig_is_down(ready)


def test_killed_while_the_round_starts_it_is_stopped_by_the_guard(ready):
    before = ready.settings()
    write(ready.path / "slow/start", 1)
    run = bench_run(ready, "rest")
    until(lambda: (ready.path / "round-is-up").exists())
    assert '"rig": "1f0e"' not in ready.undo_file.read_text()
    run.kill()
    until(ready.clean)
    assert rig_is_down(ready) and ready.settings() == before


def test_the_laptop_may_sleep_while_the_restore_waits(ready):
    run = bench_run(ready, "rest")
    round_is_up(ready)
    inhibitor = Path("/proc", (ready.path / "inhibitor.pid").read_text().strip())
    assert inhibitor.exists()
    write(ready.path / "fail/rfkill-set", "")
    run.terminate()
    for line in run.stdout:
        if "waiting for Bluetooth" in line:
            break
    until(lambda: "zombie" in (inhibitor / "status").read_text() if inhibitor.exists() else True)
    assert run.poll() is None
    (ready.path / "fail/rfkill-set").unlink()
    run.communicate(timeout=WAIT)
    assert ready.clean()


def test_a_killed_run_leaves_its_round_to_the_guard(ready):
    before = ready.settings()
    run = bench_run(ready, "rest")
    round_is_up(ready)
    run.kill()
    until(ready.clean)
    assert ready.settings() == before and rig_is_down(ready)


def test_a_second_signal_leaves_the_rest_to_the_guard(ready):
    before = ready.settings()
    run = bench_run(ready, "rest")
    round_is_up(ready)
    write(ready.path / "fail/rfkill-set", "")
    run.terminate()
    for line in run.stdout:
        if "waiting for Bluetooth" in line:
            break
    run.terminate()
    assert "puts the rest back" in run.communicate(timeout=WAIT)[0] and run.returncode == 130
    (ready.path / "fail/rfkill-set").unlink()
    until(ready.clean)
    assert ready.settings() == before


def test_a_round_that_the_rig_ended_does_not_count(ready):
    run = bench_run(ready, "rest", "--rounds", "2")
    round_is_up(ready)
    end_round(ready, '{"kind": "end", "ok": false, "reason": "stopped by signal 15"}')
    told = run.communicate(timeout=WAIT)[0]
    assert run.returncode == 1 and "round 1 does not count: the rig stopped it, because the screen" in told
    assert results(ready) == ["broken-1.jsonl"] and ready.clean()


def test_results_that_cannot_be_saved_say_where_they_are(ready):
    before = ready.settings()
    write(ready.home / ".local/share/driftwm-bench", "a file where the folder should be")
    run = bench_run(ready, "rest")
    round_is_up(ready)
    end_round(ready)
    told = run.communicate(timeout=WAIT)[0]
    named = re.search(r"until the next run, (\S+) results prints them", told)
    assert run.returncode == 1 and named
    assert ready.settings() == before and ready.clean()
    shown = ready.run(named.group(1), "results").communicate(timeout=WAIT)[0]
    assert '"kind": "end"' in shown


def test_a_setting_that_cannot_be_changed_ends_the_run_before_a_round(ready):
    before = ready.settings()
    write(ready.path / "fail/rfkill-set", 1)
    run = bench_run(ready, "rest")
    assert "stopped: Bluetooth hci0: rfkill: Error: not authorized" in run.communicate(timeout=WAIT)[0]
    assert run.returncode == 1 and ready.settings() == before and ready.clean()
    assert not ready.calls("systemctl start driftwm-rig")


def test_a_guard_that_does_not_start_ends_the_run_before_a_change(ready):
    write(ready.path / "fail/systemctl-set", 1)
    run = bench_run(ready, "rest")
    assert "stopped: systemctl: Error" in run.communicate(timeout=WAIT)[0]
    assert run.returncode == 1 and ready.clean()
    assert not ready.calls("rfkill") and not ready.calls("set-property")


def test_a_child_that_cannot_hold_is_a_failure():
    with pytest.raises(rig.Failed, match="lamp: No such file"):
        rig.Held("lamp", "/nonexistent")
    with pytest.raises(rig.Failed, match="lamp: refused"):
        rig.Held("lamp", "/bin/sh", "-c", "echo refused >&2")


REFUSALS = {
    "a run is up": (lambda m: write(m.path / "rig", "active beef -"), "a rig run is up"),
    "no rules": (lambda m: write(m.path / "sudo-rules", "nothing"), "no sudo rules"),
    "a short limit": (lambda m: write(m.path / "time-limit", (20 * 60 + 4) * 10**6), "the rig stops a run after"),
    "no charger": (lambda m: m.plug(False), "the charger is not plugged in"),
    "a display": (lambda m: m.sysfs("class/drm/card1-HDMI-A-1/status", "connected"), "HDMI-A-1"),
    "another login": (lambda m: m.log_in_as("wayland", 6), "you are logged in on tty4 too"),
    "no driftwm": (lambda m: shutil.rmtree(m.driftwm),
                   "/repos/driftwm/dev/rig/hw.bash is missing: clone https://github.com/malbiruk/driftwm to "),
    "an old driftwm": (lambda m: (m.driftwm / "dev/rig/hw.bash").unlink(),
                       "or set DRIFTWM_REPO to a checkout newer than 0.24.0"),
}


@pytest.mark.parametrize("case", REFUSALS)
def test_a_refusal_leaves_no_trace(ready, case):
    before = ready.settings()
    spoil, reason = REFUSALS[case]
    spoil(ready)
    run = bench_run(ready, "rest")
    told = run.communicate(timeout=WAIT)[0]
    assert run.returncode == 1 and reason in told, told
    assert ready.settings() == before and ready.clean() and not ready.state.exists()


def test_the_driftwm_checkout_can_be_anywhere(ready):
    elsewhere = ready.path / "src/driftwm fork"
    elsewhere.parent.mkdir()
    ready.driftwm.rename(elsewhere)
    check = ready.run("env", f"DRIFTWM_REPO={elsewhere}", ready.bench / "rig-run", "check")
    assert check.communicate(timeout=WAIT)[0] == f"{10800 * 10**6}\n" and check.returncode == 0


def test_bench_and_the_rig_keep_each_other_out(ready):
    lock = ready.home / ".cache/driftwm-rig/hw/lock"
    holder = ready.run(ready.bench / "rig-run", "hold", stdin=subprocess.PIPE)
    assert holder.stdout.readline() == "held\n"
    assert subprocess.run(["flock", "-n", lock, "true"]).returncode == 1
    run = bench_run(ready, "rest")
    assert "another rig --hw up, test or profile is running" in run.communicate(timeout=WAIT)[0] and run.returncode == 1
    # What happens to its pipe when the run is killed.
    holder.stdin.close()
    holder.wait(timeout=WAIT)
    assert subprocess.run(["flock", "-n", lock, "true"]).returncode == 0


def test_nothing_of_an_earlier_round_is_left_for_the_next(ready):
    write(ready.path / "rig-home/planted", "")
    write(ready.path / "opt/bash", "")
    run = bench_run(ready, "rest")
    round_is_up(ready)
    assert not (ready.path / "rig-home/planted").exists()
    assert os.listdir(ready.path / "opt") == ["driftwm"]
    end_round(ready)
    run.communicate(timeout=WAIT)


PACK = """
import sys, tarfile
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from benchlib import rig

def interrupted(*_):
    raise KeyboardInterrupt

tarfile.TarFile.__exit__ = interrupted
try:
    rig.stage({"driftwm": Path(sys.argv[2])}, None, {})
except KeyboardInterrupt:
    print("stopped")
"""


def test_a_signal_at_the_end_of_the_packing_leaves_no_traceback(ready):
    stage = ready.run(sys.executable, "-B", "-c", PACK, ready.bench, ready.path / "driftwm")
    assert stage.communicate(timeout=WAIT)[0] == "stopped\n"


def test_the_payload(tmp_path):
    release, tip = tmp_path / "release", tmp_path / "tip"
    for path, text in ((release, "R" * 5000), (tip, "T")):
        write(path, text)
        path.chmod(0o755)
    video = tmp_path / "film"
    write(video, "V")
    # As cargo leaves it.
    (tmp_path / "deps").hardlink_to(release)
    buffer = io.BytesIO()
    rig.pack(buffer, {"driftwm": release, "driftwm-again": release, "driftwm-tip": tip}, video, {"part": "battery"})
    buffer.seek(0)
    with tarfile.open(fileobj=buffer) as tar:
        tar.extractall(tmp_path / "out", filter="data")
    out = tmp_path / "out"
    assert {path.name for path in out.iterdir()} == {
        "benchlib", "bin", "compositors", "inner-main.py", "plan.json", "probe.py", "video.webm"}
    assert (out / "bin/driftwm").read_text() == (out / "bin/driftwm-again").read_text() == release.read_text()
    assert not (out / "bin/driftwm-again").samefile(out / "bin/driftwm")
    assert (out / "bin/driftwm-tip").read_text() == "T\n"
    assert all(os.access(path, os.X_OK) for path in (out / "bin").iterdir())
    assert not list(out.rglob("__pycache__"))
    assert json.loads((out / "plan.json").read_text()) == {"part": "battery"}


@pytest.mark.parametrize("text, reason", [
    ('{"kind": "header"}\n{"kind": "end", "ok": true}\n', None),
    ('{"kind": "end", "ok": false, "reason": "the charger came back"}\n', "the charger came back"),
    ('{"kind": "header"}\n', "its results have no end"),
    ('{"kind": "end", "ok": false, "reason": "stopped by signal 15"}\n{"kind": "note", "text": "a mount is left"}\n',
     "the rig stopped it, because the screen was switched away or its time limit was reached"),
    ('{"kind": "note", "text": "a mount is left"}\n', "its results have no end"),
    ('{"kind": "end", "ok": tr', "its results have no end"),
    ("", "its results have no end"),
])
def test_verdict(text, reason):
    assert rig.verdict(text.encode()) == reason
