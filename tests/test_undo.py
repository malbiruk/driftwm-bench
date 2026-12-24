"""Whatever happens to a run, the machine comes back as it was."""

import errno
import json
import os
import re
import signal
import socket
import sys
import time
from pathlib import Path

import pytest
from fake_machine import BENCH, WAIT, until, write

sys.path.insert(0, str(BENCH))
from benchlib import undo  # noqa: E402

# Changes the settings as a run does, then stays.
RUN = """
import sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from benchlib import undo
changes = undo.wanted("battery")
undo.begin(changes, Path(sys.argv[1]))
print("written", flush=True)
if sys.argv[2] == "change":
    undo.apply(changes)
    print("changed", flush=True)
time.sleep(60)
"""

DURING = {
    "wifi": "disabled",
    "bluetooth": "off",
    "profile": "balanced",
    "brightness": 500,
    "timers": {"backup.timer": "inactive", "mirror.timer": "inactive", "run-r1.timer": "active"},
}


def start_run(machine, last="changed"):
    """A run in a process of its own, up to the line `last`."""
    run = machine.run(sys.executable, "-B", "-c", RUN, machine.bench, "change" if last != "written" else "stay")
    for line in run.stdout:
        if line.strip() == last:
            return run
    raise AssertionError(f"the run ended: {run.wait()}")


def killed_run(machine, **options):
    run = start_run(machine, **options)
    run.kill()
    run.wait()
    return run


def changes_made(machine):
    verbs = ("radio wifi o", "rfkill ", "SetBrightness", "set-property", " stop ", " start ")
    return [line for line in machine.calls()
            if any(verb in line for verb in verbs) and "driftwm-bench-restore" not in line]


def edit_undo(machine, **fields):
    undo = json.loads(machine.undo_file.read_text())
    undo.update(fields)
    machine.undo_file.write_text(json.dumps(undo))


def leave_for_next_login(machine):
    """The state after a power loss: the run and its guard are gone, and the
    machine has booted since."""
    run = start_run(machine)
    os.kill(machine.guard_pid(), signal.SIGKILL)
    run.kill()
    run.wait()
    undo = json.loads(machine.undo_file.read_text())
    edit_undo(machine, run={**undo["run"], "boot": "an earlier one"})


def test_every_change_is_undone(machine, monkeypatch):
    undo = machine.load_undo(monkeypatch)
    before = machine.settings()
    changes = undo.wanted("battery")
    undo.begin(changes, machine.bench)
    undo.apply(changes)
    assert machine.settings() == DURING
    assert undo.restore()
    assert machine.settings() == before
    assert machine.clean() and machine.guard_pid() is None


def test_nothing_is_changed_before_it_is_written_down_and_guarded(machine):
    start_run(machine)
    changes = changes_made(machine)
    assert len(changes) == 6
    assert all(line.startswith("undo ") for line in changes)
    calls = machine.calls()
    assert calls.index(machine.calls("restart driftwm-bench-restore")[0]) < calls.index(changes[0])


def test_on_mains_the_wifi_stays(machine, monkeypatch):
    undo = machine.load_undo(monkeypatch)
    assert "wifi" not in {entry["setting"] for entry in undo.wanted("rest")}


def test_settings_this_machine_lacks_are_skipped_and_named(machine, monkeypatch, capsys):
    (machine.path / "profile").unlink()
    (machine.path / "tools/nmcli").unlink()
    (machine.root / "sys/class/rfkill/rfkill2/type").unlink()
    for file in (machine.root / "sys/class/backlight/amdgpu_bl1").iterdir():
        file.unlink()
    (machine.root / "sys/class/backlight/amdgpu_bl1").rmdir()
    monkeypatch.setattr(os, "environ", {**os.environ})
    undo = machine.load_undo(monkeypatch)
    assert {entry["setting"] for entry in undo.wanted("battery")} == {"timer"}
    told = capsys.readouterr().out
    for name in ("power profile", "Wi-Fi", "Bluetooth", "brightness"):
        assert f"{name}: " in told


@pytest.mark.parametrize("tool", ["nmcli", "busctl", "systemctl"])
def test_a_tool_that_hangs_stops_the_run_before_it_changes_anything(machine, monkeypatch, tool):
    machine.patch_undo(CALL=0.2)
    write(machine.path / "hang" / tool, "")
    undo = machine.load_undo(monkeypatch)
    with pytest.raises(undo.Failed, match=f"{tool} did not answer"):
        undo.wanted("battery")
    assert not changes_made(machine)


def test_a_killed_run_is_undone_by_the_guard(machine):
    before = machine.settings()
    run = start_run(machine)
    assert machine.settings() == DURING
    run.kill()
    run.wait()
    until(machine.clean)
    assert machine.settings() == before
    until(lambda: machine.guard_pid() is None)


def test_killed_before_the_first_change(machine):
    before = machine.settings()
    killed_run(machine, last="written")
    until(machine.clean)
    assert machine.settings() == before
    assert not changes_made(machine)


def test_killed_while_a_change_is_on_its_way(machine):
    before = machine.settings()
    write(machine.path / "slow/nmcli-set", "0.5")
    run = machine.run(sys.executable, "-B", "-c", RUN, machine.bench, "change")
    until(lambda: machine.calls("undo nmcli radio wifi off"))
    run.kill()
    until(machine.clean)
    time.sleep(0.6)
    assert machine.settings() == before


def test_killed_while_clearing_up(machine):
    killed = "import os; undo.shutil.rmtree = lambda *_, **__: os.kill(os.getpid(), 9); undo.restore()"
    run = machine.run(sys.executable, "-B", "-c", RUN.replace("time.sleep(60)", killed), machine.bench, "change")
    run.communicate(timeout=WAIT)
    assert run.returncode == -signal.SIGKILL and not machine.clean()
    until(machine.clean)


def test_a_signal_at_any_line_of_the_lock_leaves_it_free(machine, monkeypatch):
    """The run that was interrupted takes it again, to put everything back."""
    undo = machine.load_undo(monkeypatch)
    signal.signal(signal.SIGALRM, lambda *_: pytest.fail("locked out by itself"))
    stop_at = interrupted = 1
    while interrupted:
        lines = interrupted = 0

        def trace(frame, event, _arg):
            nonlocal lines
            lines += event == "line"
            if lines == stop_at:
                raise KeyboardInterrupt
            return trace if frame.f_code.co_name == "locked" else None

        sys.settrace(trace)
        try:
            with undo.locked():
                pass
        except KeyboardInterrupt:
            interrupted = 1
        finally:
            sys.settrace(None)
        signal.alarm(3)
        with undo.locked():
            signal.alarm(0)
        stop_at += 1
    assert stop_at > 5


def test_the_guard_leaves_a_living_run_alone_and_sleeps(machine):
    start_run(machine)

    def wakeups():
        status = (Path("/proc") / str(machine.guard_pid()) / "status").read_text()
        return re.search(r"^voluntary_ctxt_switches:\s*(\d+)", status, re.M).group(1)

    time.sleep(0.3)
    before = wakeups()
    time.sleep(0.5)
    assert wakeups() == before
    assert machine.settings() == DURING


def test_restore_by_hand_refuses_while_the_run_lives(machine):
    run = start_run(machine)
    by_hand = machine.cli("restore")
    told = by_hand.communicate()[0]
    assert by_hand.returncode == 1 and f"process {run.pid}" in told
    assert machine.settings() == DURING


def test_what_was_changed_by_hand_since_is_left_alone(machine):
    run = start_run(machine)
    write(machine.path / "profile", "quiet")
    machine.sysfs("class/backlight/amdgpu_bl1/brightness", 200)
    run.kill()
    run.wait()
    until(machine.clean)
    now = machine.settings()
    assert (now["profile"], now["brightness"]) == ("quiet", 200)
    assert (now["wifi"], now["bluetooth"]) == ("enabled", "on")
    assert "somebody set it to quiet since, left alone (it was performance" in machine.guard_log()


@pytest.mark.parametrize("part, left", [("battery", "performance"), ("rest", "power-saver")])
def test_power_saver_is_taken_for_a_hand_only_after_a_run_on_mains(machine, monkeypatch, part, left):
    undo = machine.load_undo(monkeypatch)
    changes = undo.wanted(part)
    undo.begin(changes, machine.bench)
    undo.apply(changes)
    write(machine.path / "profile", "power-saver")
    # As the charger is not out, a change that does not show has got lost.
    write(machine.path / "lost/busctl-set", 1 if part == "battery" else 0)
    assert undo.restore()
    assert machine.settings()["profile"] == left and machine.clean()


def test_a_backlight_that_rounds_is_not_taken_for_a_hand(machine):
    run = start_run(machine)
    machine.sysfs("class/backlight/amdgpu_bl1/brightness", 497)
    run.kill()
    run.wait()
    until(machine.clean)
    assert machine.settings()["brightness"] == 830


def test_after_a_power_loss_the_next_login_undoes_it(machine):
    before = machine.settings()
    leave_for_next_login(machine)
    # The boot loaded a brightness of its own, a new backlight name, and the
    # checkout is somewhere else by now.
    lights = machine.root / "sys/class/backlight"
    (lights / "amdgpu_bl1").rename(lights / "amdgpu_bl0")
    machine.sysfs("class/backlight/amdgpu_bl0/brightness", 640)
    machine.bench.rename(machine.path / "elsewhere")
    machine.log_in()
    until(machine.clean)
    (lights / "amdgpu_bl0").rename(lights / "amdgpu_bl1")
    assert machine.settings() == before


def test_it_waits_for_the_screen_and_changes_nothing_before(machine):
    write(machine.path / "screen", "nobody")
    before = {**machine.settings()}
    write(machine.path / "screen", "mine")
    run = start_run(machine)
    write(machine.path / "screen", "other")
    run.kill()
    run.wait()
    made = len(changes_made(machine))
    until(lambda: "a login of yours to be on screen" in machine.guard_log())
    time.sleep(0.3)
    assert len(changes_made(machine)) == made and machine.settings() == DURING
    write(machine.path / "screen", "nobody")
    time.sleep(0.2)
    write(machine.path / "screen", "mine")
    until(machine.clean)
    assert machine.settings() == before


def test_refusals_are_tried_again_until_they_stop(machine):
    before = machine.settings()
    run = start_run(machine)
    write(machine.path / "fail/nmcli-set", 4)
    run.kill()
    until(machine.clean)
    assert machine.settings() == before
    # Told once, not at every try.
    assert machine.guard_log().count("nmcli: Error: not authorized") == 1


def test_a_change_that_gets_lost_is_made_again(machine):
    machine.patch_undo(ARRIVE=0.1)
    before = machine.settings()
    run = start_run(machine)
    write(machine.path / "lost/nmcli-set", 1)
    run.kill()
    until(machine.clean)
    assert machine.settings() == before
    assert "it still reads disabled after it was set to enabled" in machine.guard_log()


def test_a_hanging_tool_holds_up_only_its_own_setting(machine):
    machine.patch_undo(CALL=0.3)
    run = start_run(machine)
    write(machine.path / "hang/nmcli", "")
    run.kill()
    until(lambda: "Wi-Fi (nmcli did not answer" in machine.guard_log())
    now = machine.settings()
    assert (now["bluetooth"], now["brightness"], now["wifi"]) == ("on", 830, "disabled")
    (machine.path / "hang/nmcli").unlink()
    until(machine.clean)
    assert machine.settings()["wifi"] == "enabled"


def test_a_setting_that_is_back_belongs_to_the_owner_again(machine):
    run = start_run(machine)
    write(machine.path / "fail/nmcli-set", "")
    run.kill()
    until(lambda: machine.settings()["brightness"] == 830)
    until(lambda: "brightness" not in machine.undo_file.read_text())
    machine.sysfs("class/backlight/amdgpu_bl1/brightness", 500)
    (machine.path / "fail/nmcli-set").unlink()
    until(machine.clean)
    assert machine.settings()["brightness"] == 500


def test_a_login_at_the_screen_can_do_what_the_guard_is_refused(machine):
    """polkit may judge the guard by an older login over ssh. It is stuck for
    good then, and must not lock `bench restore` out."""
    run = start_run(machine)
    machine.log_in_as("tty", 7, Seat="")
    write(machine.path / "display-login", 7)
    run.kill()
    until(lambda: "type: python3" in machine.guard_log())
    over_ssh = machine.cli("restore", login=7)
    assert "Wi-Fi (nmcli: Error: not authorized, no seat)" in over_ssh.stdout.readline()
    assert machine.settings()["wifi"] == "disabled"
    by_hand = [over_ssh, *(machine.cli("restore") for _ in range(3))]
    for command in by_hand:
        told = command.communicate(timeout=WAIT)[0]
        assert command.returncode == 0 and "Traceback" not in told
    until(machine.clean)
    assert machine.settings()["wifi"] == "enabled"
    assert "Traceback" not in machine.guard_log()


def test_two_who_put_things_back_take_turns(machine, monkeypatch):
    undo = machine.load_undo(monkeypatch)
    leave_for_next_login(machine)
    with undo.locked():
        by_hand = machine.cli("restore")
        time.sleep(0.3)
        assert machine.settings() == DURING
    by_hand.communicate(timeout=WAIT)
    assert machine.clean() and machine.settings()["wifi"] == "enabled"


def test_restore_works_from_the_copy_alone(machine):
    before = machine.settings()
    leave_for_next_login(machine)
    machine.bench.rename(machine.path / "elsewhere")
    by_hand = machine.run("python3", machine.state / "guard/bench", "restore")
    by_hand.communicate(timeout=WAIT)
    assert by_hand.returncode == 0 and machine.clean()
    assert {**machine.settings(), "brightness": 0} == {**before, "brightness": 0}


def test_the_rigs_own_run_is_stopped_first(machine):
    run = start_run(machine)
    write(machine.path / "rig", "active 1f0e -")
    write(machine.path / "screen", "other")
    edit_undo(machine, rig="1f0e")
    run.kill()
    until(machine.clean)
    assert machine.calls("sudo -n /usr/bin/systemctl stop driftwm-rig.service")


def test_a_run_of_somebody_else_on_the_rig_is_waited_for(machine):
    run = start_run(machine)
    write(machine.path / "rig", "active beef -")
    edit_undo(machine, rig="1f0e")
    run.kill()
    until(lambda: "the rig's run to end" in machine.guard_log())
    time.sleep(0.2)
    assert not machine.calls("sudo") and machine.settings() == DURING
    write(machine.path / "rig", "inactive - -")
    until(machine.clean)


def test_a_later_run_on_the_rig_is_not_taken_for_ours(machine):
    run = start_run(machine)
    edit_undo(machine, rig="starting")
    write(machine.path / "fail/nmcli-set", "")
    run.kill()
    until(lambda: "waiting for Wi-Fi" in machine.guard_log())
    write(machine.path / "rig", "active beef -")
    until(lambda: "the rig's run to end" in machine.guard_log())
    time.sleep(0.2)
    assert not machine.calls("sudo")
    write(machine.path / "rig", "inactive - -")
    (machine.path / "fail/nmcli-set").unlink()
    until(machine.clean)


def test_your_services_that_sync_are_stopped_and_come_back(machine, monkeypatch):
    """One of them can take a while to stop: longer than any tool may."""
    machine.patch_undo(CALL=1.0)
    write(machine.path / "slow/service-set", 1.3)
    services = {"syncthing.service": "active", "editor.service": "active", "tailscaled.service": "inactive"}
    for name, state in services.items():
        write(machine.path / "timers" / name, state)

    def now():
        return {name: (machine.path / "timers" / name).read_text().strip() for name in services}

    undo = machine.load_undo(monkeypatch)
    changes = undo.wanted("rest")
    undo.begin(changes, machine.bench)
    undo.apply(changes)
    assert now() == {**services, "syncthing.service": "inactive"}
    assert undo.restore() and now() == services and machine.clean()


def test_a_device_that_comes_back_late_is_waited_for(machine):
    machine.patch_undo(GRACE=5)
    switch = machine.root / "sys/class/rfkill/rfkill2"
    run = start_run(machine)
    switch.rename(machine.path / "pulled")
    run.kill()
    until(lambda: "Bluetooth hci0 (the device is not there)" in machine.guard_log())
    (machine.path / "pulled").rename(switch)
    until(machine.clean)
    assert machine.settings()["bluetooth"] == "on"


def test_a_device_that_never_comes_back_is_given_up(machine):
    run = start_run(machine)
    (machine.root / "sys/class/rfkill/rfkill2").rename(machine.path / "pulled")
    run.kill()
    until(machine.clean)
    assert "Bluetooth hci0: the device is not there, so it cannot be put back to unblocked" in machine.guard_log()
    assert machine.settings()["wifi"] == "enabled"


def test_half_an_undo_file_under_its_temporary_name_means_nothing(machine):
    """Killed while writing it: no change was made yet."""
    write(machine.state / "undo.json.new", '{"run": {"boot"')
    restore = machine.cli("restore")
    restore.communicate()
    assert restore.returncode == 0 and not changes_made(machine)


@pytest.mark.parametrize("text", ["", '{"run": {"boot": "x", "pid": 1', "[]", '{"run": {}, "rig": null, "entries": []}',
                                  '{"rig": null, "run": {"boot": "x", "pid": 1, "start": 1}, '
                                  '"entries": [{"setting": "wifi"}]}'])
def test_an_undo_file_that_cannot_be_read_is_kept_and_stops_everything(machine, text):
    run = start_run(machine)
    machine.undo_file.write_text(text)
    run.kill()
    until(lambda: "cannot be read" in machine.guard_log())
    until(lambda: machine.guard_pid() is None)
    for command in (["restore"], ["doctor"]):
        bench = machine.cli(*command)
        told = bench.communicate(timeout=WAIT)[0]
        assert bench.returncode == 1 and "nmcli radio wifi on" in told and "Traceback" not in told
    assert machine.undo_file.read_text() == text and machine.enabled.is_symlink()


def test_a_leftover_is_put_back_before_any_other_command(machine):
    leave_for_next_login(machine)
    table = machine.cli("table", "nothing.jsonl")
    table.communicate(timeout=WAIT)
    assert machine.clean() and machine.settings()["wifi"] == "enabled"


def test_nothing_else_is_done_while_a_run_is_going(machine):
    start_run(machine)
    for command in (["table", "nothing.jsonl"], ["doctor"], ["run", "rest", "--bin", "/bin/true"]):
        bench = machine.cli(*command)
        assert "still going" in bench.communicate(timeout=WAIT)[0] and bench.returncode == 1
    assert machine.settings() == DURING


def test_a_full_home_stops_a_run_before_it_changes_anything(machine, monkeypatch):
    undo = machine.load_undo(monkeypatch)
    before = machine.settings()

    def full(*_):
        raise OSError(errno.ENOSPC, "No space left on device")

    changes = undo.wanted("battery")
    monkeypatch.setattr(undo.os, "fsync", full)
    with pytest.raises(OSError):
        undo.begin(changes, machine.bench)
    assert undo.restore()
    assert machine.clean() and machine.settings() == before and not changes_made(machine)


def test_a_home_that_fills_up_later_does_not_stop_the_restore(machine, monkeypatch):
    undo = machine.load_undo(monkeypatch)
    before = machine.settings()
    changes = undo.wanted("battery")
    undo.begin(changes, machine.bench)
    undo.apply(changes)
    write(machine.path / "fail/nmcli-set", 3)

    def full(*_):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(undo, "write_durably", full)
    assert undo.restore()
    assert machine.settings() == before and machine.clean()


def test_a_closed_terminal_does_not_stop_the_restore(machine):
    before = machine.settings()
    leave_for_next_login(machine)
    machine.sysfs("class/backlight/amdgpu_bl1/brightness", 500)
    reading, writing = os.pipe()
    os.close(reading)
    restore = machine.cli("restore", stdout=writing)
    os.close(writing)
    restore.wait(timeout=WAIT)
    assert machine.clean() and machine.settings() == before


def test_a_pid_used_again_is_not_the_run(machine):
    """The undo file names a living process, but not the one that wrote it."""
    run = start_run(machine)
    undo = json.loads(machine.undo_file.read_text())
    os.kill(machine.guard_pid(), signal.SIGKILL)
    run.kill()
    run.wait()
    edit_undo(machine, run={**undo["run"], "pid": os.getpid()})
    machine.log_in()
    until(machine.clean)
    assert machine.settings()["wifi"] == "enabled"


def test_a_profile_that_could_not_be_set_again_is_left_alone(machine, monkeypatch, capsys):
    write(machine.path / "profile", "unknown")
    undo = machine.load_undo(monkeypatch)
    assert "profile" not in {entry["setting"] for entry in undo.wanted("rest")}
    assert "power profile: skipped, the present one reads unknown" in capsys.readouterr().out


def add_laptop_switch(machine):
    """Beside the adapter's own switch, one that cuts the adapter off."""
    for name, value in (("type", "bluetooth"), ("name", "tpacpi_bluetooth_sw"), ("soft", 0)):
        machine.sysfs(f"class/rfkill/rfkill1/{name}", value)
    write(machine.path / "cuts/1", "rfkill2")


def test_bluetooth_that_its_owner_turned_off_stays_off(machine, monkeypatch, capsys):
    """BlueZ would turn it on as soon as the switch opens again."""
    add_laptop_switch(machine)
    write(machine.path / "bluez/hci0", "false")
    undo = machine.load_undo(monkeypatch)
    assert "bluetooth" not in {entry["setting"] for entry in undo.wanted("rest")}
    assert "Bluetooth hci0: off already, left alone" in capsys.readouterr().out


def test_a_bluez_that_does_not_run_is_not_started(machine, monkeypatch):
    (machine.path / "bluez/hci0").unlink()
    undo = machine.load_undo(monkeypatch)
    assert "bluetooth" in {entry["setting"] for entry in undo.wanted("rest")}
    assert not (machine.path / "bluez-started").exists()


def test_an_adapter_that_goes_with_the_laptops_switch_comes_back_with_it(machine, monkeypatch):
    add_laptop_switch(machine)
    before = machine.settings()
    undo = machine.load_undo(monkeypatch)
    changes = undo.wanted("battery")
    undo.begin(changes, machine.bench)
    undo.apply(changes)
    assert not (machine.root / "sys/class/rfkill/rfkill2").exists()
    assert machine.settings() == {**DURING, "bluetooth": None}
    assert undo.restore()
    assert machine.settings() == before and machine.clean()


def test_a_state_directory_that_cannot_be_written_does_not_stop_the_restore(machine):
    before = machine.settings()
    run = start_run(machine)
    for file in machine.state.iterdir():
        if file.is_file():
            file.chmod(0o400)
    machine.state.chmod(0o500)
    try:
        run.kill()
        until(lambda: machine.settings() == before)
    finally:
        machine.state.chmod(0o700)
    until(machine.clean)


def test_what_is_said_is_on_disk_at_once(tmp_path, monkeypatch):
    synced = []
    monkeypatch.setattr(undo, "log", tmp_path / "new/night.log")
    monkeypatch.setattr(os, "fsync", lambda fd: synced.append((os.fstat(fd).st_ino, os.fstat(fd).st_size)))
    undo.say("stopped: a name with \udcff in it")
    file = undo.log.stat()
    assert file.st_size and (file.st_ino, file.st_size) in synced
    assert {(tmp_path / "new").stat().st_ino, tmp_path.stat().st_ino} <= {inode for inode, _ in synced}


def test_a_full_disk_leaves_no_half_file(tmp_path, monkeypatch):
    def full(_fd):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(os, "fsync", full)
    with pytest.raises(OSError):
        undo.write_durably(tmp_path / "undo.json", b"{}")
    assert list(tmp_path.iterdir()) == []


def test_a_folder_that_was_there_stays(machine):
    (machine.unit.parent / "default.target.wants").mkdir(parents=True)
    killed_run(machine)
    until(lambda: not os.path.lexists(machine.state / "guard"))
    assert os.listdir(machine.unit.parent) == ["default.target.wants"]
    assert os.listdir(machine.unit.parent / "default.target.wants") == []


def test_folders_a_dead_run_made_go_with_the_next_run(machine):
    wants = machine.unit.parent / "default.target.wants"
    wants.mkdir(parents=True)
    made = [machine.unit.parent.parent, machine.unit.parent, wants]
    write(machine.state / "guard/made.json", json.dumps([str(folder) for folder in made]))
    killed_run(machine)
    until(machine.clean)


def test_ctrl_z_does_not_stop_a_restore(machine):
    run = start_run(machine)
    write(machine.path / "screen", "nobody")
    run.kill()
    until(lambda: "trying every" in machine.guard_log())
    by_hand = machine.cli("restore")
    by_hand.stdout.readline()
    for pid in (machine.guard_pid(), by_hand.pid):
        os.kill(pid, signal.SIGTSTP)
        time.sleep(0.1)
        assert "State:\tT" not in Path(f"/proc/{pid}/status").read_text()
    write(machine.path / "screen", "mine")
    by_hand.communicate(timeout=WAIT)
    until(machine.clean)


def test_restore_names_the_units_that_are_still_paused(machine):
    write(machine.state / "paused.json", '["fstrim.timer", "tailscaled.service"]')
    write(machine.path / "services/tailscaled.service", "inactive")
    write(machine.path / "system-timers/fstrim.timer", "active")
    told = machine.cli("restore").communicate(timeout=WAIT)[0]
    assert "    sudo systemctl start tailscaled.service\n" in told and "a reboot does the same" in told
    write(machine.path / "services/tailscaled.service", "active")
    assert "systemctl start" not in machine.cli("restore").communicate(timeout=WAIT)[0]


@pytest.mark.parametrize("text", ["", "{"])
def test_a_broken_list_of_paused_units_does_not_spoil_a_restore(machine, text):
    before = machine.settings()
    leave_for_next_login(machine)
    machine.sysfs("class/backlight/amdgpu_bl1/brightness", 500)
    write(machine.state / "paused.json", text)
    restore = machine.cli("restore")
    told = restore.communicate(timeout=WAIT)[0]
    assert restore.returncode == 0 and "paused" not in told and machine.settings() == before


def test_a_guard_with_nothing_to_do_removes_itself(machine):
    leave_for_next_login(machine)
    machine.undo_file.unlink()
    machine.log_in()
    until(machine.clean)
    until(lambda: machine.guard_pid() is None)
    assert "Traceback" not in machine.guard_log()


def test_the_guard_reports_ready_once_it_watches(machine, monkeypatch):
    undo = machine.load_undo(monkeypatch)
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as manager:
        manager.bind(str(machine.path / "notify"))
        manager.settimeout(5)
        monkeypatch.setenv("NOTIFY_SOCKET", str(machine.path / "notify"))
        undo.ready()
        assert manager.recv(64) == b"READY=1"
    assert "NOTIFY_SOCKET" not in os.environ
