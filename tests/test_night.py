"""A whole `bench night` on the fake machine: the password, the rehearsal, the
rounds, and a machine that is as it was before it turns itself off."""

import json
import os
import re
import signal
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest
from fake_machine import BENCH, WAIT, until, write

sys.path.insert(0, str(BENCH))
from benchlib import helper  # noqa: E402

COUNTS = '{"kind": "end", "ok": true}'
BROKEN = '{"kind": "end", "ok": false, "reason": "a passing cause"}'
OUT = "pull the charger out now"
OFF = "The laptop turns itself off in 2 minutes. Ctrl+C or the charger keeps it on."


def failure(entry, reason):
    return json.dumps({"kind": "failure", "entry": entry, "reason": reason}) + "\n" + COUNTS


class Night:
    def __init__(self, machine):
        self.machine = machine
        machine.add_rig()
        self.panel = "class/drm/card1-eDP-1/amdgpu/panel_power_savings"
        machine.sysfs(self.panel, 0)
        machine.sysfs("class/backlight/amdgpu_bl1/actual_brightness", 412)
        write(machine.home / ".cache/driftwm-bench/video.webm", "film")
        write(machine.path / "system-timers/fstrim.timer", "active")
        for name in ("systemd-oomd.socket", "systemd-oomd.service", "packagekit.service"):
            write(machine.path / "services" / name, "active")
        for name in ("syncthing.service", "editor.service"):
            write(machine.path / "timers" / name, "active")
        self.end_round("rehearsal")
        self.before = self.settings()

    def end_round(self, number, line=COUNTS):
        write(self.machine.path / f"round-ends-{number}", line)

    def background(self):
        path = self.machine.path
        files = [*path.glob("services/*.service"), *path.glob("services/*.socket"),
                 *path.glob("system-timers/*.timer"), *path.glob("timers/*.service")]
        return {file.name: file.read_text().strip() for file in files
                if file.name != "driftwm-bench-root.service"}

    def settings(self):
        return {**self.machine.settings(), **self.background()}

    def dimming(self):
        # Root's part empties the file before it writes.
        while not (level := (self.machine.root / "sys" / self.panel).read_text()):
            pass
        return int(level)

    def start(self, *argv, command="night", **options):
        self.run = self.machine.cli(command, *argv, "--bin", self.machine.path / "driftwm", **options)
        return self.run

    def wait_for(self, text):
        for line in self.run.stdout:
            if text in line:
                return line
        raise AssertionError(f"ended without: {text}")

    def pull_the_charger(self):
        """And tuned answers with a power profile that dims."""
        self.wait_for(OUT)
        assert self.dimming() == 0
        self.machine.sysfs(self.panel, 3)
        self.machine.plug(False)

    def round_is_up(self, number):
        until((self.machine.path / f"up-{number}").exists)

    def end(self):
        """What it said until its end, and its last line."""
        told = self.run.communicate(timeout=WAIT)[0]
        return told, told.strip().splitlines()[-1]

    def goes_off(self, *before):
        """It turned the machine off, right after saying these lines."""
        told = self.run.communicate(timeout=WAIT)[0].splitlines()
        assert told[-1] == "bench: turning off" and "bench: The laptop turns itself off in " in told[-2], told
        assert told[-2 - len(before):-2] == [f"bench: {line}" for line in before], told
        # On disk before the machine goes.
        log = (self.machine.path / "off").read_text()
        assert all(line in log for line in before)
        return "Traceback" not in "".join(told)

    def is_back(self, dimming=3):
        # PackageKit starts by itself.
        until(lambda: not self.machine.helper.exists())
        until(self.machine.clean)
        return self.settings() == {**self.before, "packagekit.service": "inactive"} and self.dimming() == dimming

    def is_untouched(self):
        return (self.settings() == self.before and not self.machine.state.exists()
                and not self.machine.calls("rfkill") and not self.machine.calls("systemctl stop"))

    def is_on(self):
        return not (self.machine.path / "off").exists()

    def asked(self):
        return self.machine.calls("sudo -p")

    def results(self):
        return sorted(path.name for path in self.machine.home.glob(".local/share/driftwm-bench/*/*"))

    def plan(self, number):
        file = next(self.machine.home.glob(f".local/share/driftwm-bench/*/round-{number}.jsonl"))
        return json.loads(file.read_text().splitlines()[0])["plan"]


@pytest.fixture
def night(machine):
    return Night(machine)


PAUSED = {"tailscaled.service", "systemd-oomd.socket", "systemd-oomd.service", "packagekit.service", "fstrim.timer",
          "syncthing.service"}


def test_a_good_night(night):
    night.start()
    night.pull_the_charger()
    for number in (1, 2):
        night.round_is_up(number)
        assert night.dimming() == 0
        assert {name for name, state in night.background().items() if state == "inactive"} == PAUSED
        night.end_round(number)
    told, last = night.end()
    assert night.run.returncode == 0 and last == "bench: turning off", told
    assert night.is_back() and not night.is_on()
    assert night.results() == ["rehearsal.jsonl", "round-1.jsonl", "round-2.jsonl"]
    assert "panel dimming off, light 412 of 500" in told
    assert [night.plan(number)["background_stopped"] for number in (1, 2)] == [True, True]
    # Nothing is left to do when the machine goes.
    assert "poweroff" in night.machine.calls()[-1] and len(night.asked()) == 1
    log = (night.machine.home / ".local/share/driftwm-bench/night.log").read_text()
    assert all(line.removeprefix("bench: ") in log for line in told.splitlines() if line.startswith("bench: "))
    assert log.splitlines()[-1].endswith(" turning off")


def test_the_rehearsal_is_short_on_mains_and_leaves_the_battery_alone(night):
    night.start()
    night.wait_for(OUT)
    file = next(night.machine.home.glob(".local/share/driftwm-bench/*-battery/rehearsal.jsonl"))
    plan = json.loads(file.read_text().splitlines()[0])["plan"]
    assert (plan["part"], plan["short"], plan["entries"]) == ("rest", True, ["driftwm", "driftwm-again"])
    # For a scene that only the rehearsal adds to that part.
    assert plan["rehearsal"] and (night.machine.path / "rig-home/bench/video.webm").read_text() == "film\n"


def test_a_charger_that_is_in_at_the_end_keeps_the_laptop_on(night):
    night.start("--rounds", "1")
    night.pull_the_charger()
    night.round_is_up(1)
    write(night.machine.path / "fail/rfkill-set", "")
    night.end_round(1)
    night.wait_for("waiting for Bluetooth")
    night.machine.plug(True)
    (night.machine.path / "fail/rfkill-set").unlink()
    told, last = night.end()
    assert last == "bench: the charger is in. The laptop stays on." and OFF not in told
    assert night.run.returncode == 0 and night.is_on() and not night.machine.calls("poweroff")


def to_the_two_minutes(night):
    night.machine.patch_session(OFF_AFTER=120)
    night.end_round(1)
    night.start("--rounds", "1")
    night.pull_the_charger()
    assert night.wait_for("turns itself off") == f"bench: {OFF}\n"
    assert night.is_back()


def test_a_charger_put_in_during_the_two_minutes_keeps_the_laptop_on(night):
    to_the_two_minutes(night)
    night.machine.plug(True)
    assert night.end()[1] == "bench: the charger is in. The laptop stays on."
    assert not night.machine.calls("poweroff")


def test_ctrl_c_during_the_two_minutes_keeps_the_laptop_on(night):
    to_the_two_minutes(night)
    night.run.send_signal(signal.SIGINT)
    assert night.end()[1] == "bench: stopped: SIGINT. The laptop stays on."
    assert not night.machine.calls("poweroff")


@pytest.mark.parametrize("when", ["while it waits", "right before the end"])
def test_a_signal_that_raises_nothing_keeps_the_laptop_on_too(night, when):
    """As one that comes while Python runs a __del__."""
    night.machine.patch_session(OFF_AFTER=120 if when == "while it waits" else 1)
    replace(night, "session", "        raise KeyboardInterrupt(signalled)\n", "")
    night.end_round(1)
    night.start("--rounds", "1")
    night.pull_the_charger()
    night.wait_for("turns itself off")
    if when == "right before the end":
        asked = len(night.machine.calls("loginctl"))
        write(night.machine.path / "hang/loginctl", "")
        until(lambda: len(night.machine.calls("loginctl")) > asked)
    night.run.send_signal(signal.SIGINT)
    assert night.end()[1] == "bench: stopped: SIGINT. The laptop stays on."
    assert not night.machine.calls("poweroff")


def test_too_little_charge_is_refused_before_the_password(night):
    night.start("--round-wh", "15.1")
    told, last = night.end()
    assert night.run.returncode == 1
    assert last.startswith("bench: refused, charge: 30.0 Wh above 25%, and 2 battery round(s) take 30.2 Wh")
    assert last.endswith("The laptop stays on.")
    assert not night.asked() and night.is_untouched() and night.is_on()


def replace(night, module, old, new):
    source = night.machine.bench / f"benchlib/{module}.py"
    text = source.read_text()
    assert text.count(old) == 1
    source.write_text(text.replace(old, new))


def look_often(night):
    replace(night, "rig", "tick=10", "tick=0.05")


def in_round_1(night, *argv):
    look_often(night)
    night.end_round(2)
    night.start(*argv)
    night.pull_the_charger()
    night.round_is_up(1)
    until(lambda: '"rig": "1f0e"' in night.machine.undo_file.read_text())


def test_a_battery_that_runs_low_ends_the_night_and_turns_the_laptop_off(night):
    in_round_1(night)
    night.machine.sysfs("class/power_supply/BAT0/charge_now", 599_000)
    assert night.goes_off("stopped: the battery is below 15%")
    assert night.run.returncode == 1 and night.is_back() and night.results() == ["broken-1.jsonl", "rehearsal.jsonl"]


@pytest.mark.parametrize("what, reason", [
    ("a folder that takes no file", "the results of round 1 cannot be saved here"),
    ("no rig-run", "[Errno 2] No such file or directory")])
def test_results_that_are_lost_do_not_hide_why_the_round_ended(night, what, reason):
    in_round_1(night)
    folder = next(night.machine.home.glob(".local/share/driftwm-bench/*-battery"))
    if what == "no rig-run":
        (night.machine.bench / "rig-run").unlink()
    else:
        folder.chmod(0o555)
    night.machine.sysfs("class/power_supply/BAT0/charge_now", 599_000)
    told, last = night.end()
    folder.chmod(0o755)
    assert f"bench: stopped: the battery is below 15%; {reason}" in told.splitlines()[-3]
    assert last == "bench: turning off" and night.run.returncode == 1 and night.is_back()


def test_a_power_daemon_that_saves_power_without_the_charger_is_no_failure(night):
    night.machine.patch_session(PUT_BACK=2)
    write(night.machine.path / "power-daemon", "")
    in_round_1(night, "--rounds", "1")
    write(night.machine.path / "profile", "power-saver")
    night.end_round(1)
    told, last = night.end()
    assert last == "bench: turning off" and night.run.returncode == 0 and night.machine.clean()
    assert "power profile: set to performance again; the power daemon keeps it at power-saver while" in told
    assert "not put back" not in told and "trying every" not in told
    assert len(night.machine.calls("ActiveProfile s performance")) == 1


def test_a_charger_that_comes_back_ends_the_night_and_keeps_the_laptop_on(night):
    in_round_1(night)
    night.machine.plug(True)
    assert night.end()[1] == "bench: stopped: the charger came back. The laptop stays on."
    # With it in, tuned has set the dimming.
    assert night.run.returncode == 1 and night.is_back(0) and night.is_on()


def test_a_charger_that_cannot_be_asked_any_more_is_not_taken_for_one_that_is_in(night):
    in_round_1(night, "--rounds", "1")
    (night.machine.root / "sys/class/power_supply/AC/online").unlink()
    night.end_round(1)
    assert night.goes_off()


def test_a_failure_between_the_charger_and_the_first_round_turns_the_laptop_off(night):
    night.start()
    night.wait_for(OUT)
    (night.machine.bench / "launcher").unlink()
    night.machine.plug(False)
    told, last = night.end()
    assert last == "bench: turning off" and "bench: stopped: " in told.splitlines()[-3]
    assert night.run.returncode == 1 and night.is_back(0) and not night.is_on()


def test_settings_that_cannot_be_put_back_wait_for_the_next_login(night):
    night.machine.patch_session(PUT_BACK=0.5)
    in_round_1(night, "--rounds", "1")
    write(night.machine.path / "fail/rfkill-set", "")
    night.end_round(1)
    assert night.goes_off("not put back: Bluetooth hci0. The next login, `bench restore` or a reboot brings it back.")
    assert night.run.returncode == 1 and night.machine.undo_file.exists() and night.machine.enabled.is_symlink()
    os.kill(night.machine.guard_pid(), signal.SIGKILL)
    (night.machine.path / "fail/rfkill-set").unlink()
    night.machine.log_in()
    assert night.is_back()


def test_an_undo_file_that_cannot_be_read_turns_the_laptop_off_all_the_same(night):
    in_round_1(night, "--rounds", "1")
    night.machine.undo_file.write_text("{")
    night.end_round(1)
    told, last = night.end()
    reason, by_hand = told.splitlines()[-4:-2]
    assert last == "bench: turning off" and night.run.returncode == 1 and not night.is_on()
    assert "undo.json cannot be read" in reason and "power profile and brightness by hand" in by_hand
    assert night.background()["tailscaled.service"] == "active" and night.machine.undo_file.read_text() == "{"


def test_an_undo_file_that_is_not_there_to_be_read_is_told_and_the_laptop_goes_off(night):
    night.machine.patch_session(PUT_BACK=0.5)
    in_round_1(night, "--rounds", "1")
    night.machine.undo_file.chmod(0)
    night.end_round(1)
    told, last = night.end()
    assert last == "bench: turning off" and night.run.returncode == 1 and "Traceback" not in told
    left = told.splitlines()[-3]
    assert "not put back: perhaps Wi-Fi, Bluetooth, " in left and "Permission denied" in left
    night.machine.undo_file.chmod(0o600)
    assert night.is_back()


def with_a_bug(night, before):
    replace(night, "session", before, f'{before}    if plan["part"] == "battery":\n        [][0]\n')


def test_an_exception_that_nobody_foresaw_turns_the_laptop_off(night):
    with_a_bug(night, "    still_here()\n    plan[\"ends_at\"] = time.time() + inner.estimate(plan)\n")
    night.start()
    night.pull_the_charger()
    assert night.goes_off("stopped: IndexError: list index out of range")
    assert night.run.returncode == 1 and night.is_back()


def test_a_bug_while_things_are_put_back_turns_the_laptop_off_and_the_rest_is_put_back(night):
    replace(night, "helper", "        self.held.release()\n", "        self.held.release()\n        [][0]\n")
    night.end_round(1)
    night.start("--rounds", "1")
    night.pull_the_charger()
    told, last = night.end()
    assert last == "bench: turning off" and "bench: stopped: IndexError: list index out of range" in told
    # Not by the guard, after this program has ended.
    assert "bench: Bluetooth hci0: back to unblocked" in told
    assert night.run.returncode == 1 and night.is_back()


def test_a_bug_while_the_laptop_is_turned_off_costs_only_that_try(night):
    replace(night, "session", "                call(*POWER_OFF)\n",
            "                told or [][0]\n                call(*POWER_OFF)\n")
    night.end_round(1)
    night.start("--rounds", "1")
    night.pull_the_charger()
    told, last = night.end()
    assert "turning off did not work, trying for 5 minutes: IndexError: list index out of range\n" in told
    assert last == "bench: turning off" and night.run.returncode == 0 and not night.is_on()


def test_a_bug_while_the_charger_is_asked_for_does_not_keep_the_laptop_on(night):
    night.machine.patch_session(OFF_AFTER=1)
    bug = night.machine.path / "bug"
    first = "    supply, chargers = supplies(root)\n"
    replace(night, "counters", first, f"{first}    if Path({str(bug)!r}).exists():\n        [][0]\n")
    night.end_round(1)
    night.start("--rounds", "1")
    night.pull_the_charger()
    night.wait_for("turns itself off")
    write(bug, "")
    assert night.end()[1] == "bench: turning off" and night.run.returncode == 0


def test_a_bug_while_the_system_services_are_looked_at_is_told_and_the_laptop_goes_off(night):
    first = '        """What is not back, by name."""\n'
    replace(night, "helper", first, f"{first}        [][0]\n")
    night.end_round(1)
    night.start("--rounds", "1")
    night.pull_the_charger()
    told, last = night.end()
    assert "not put back: perhaps the system's services and the panel dimming (IndexError" in told.splitlines()[-3]
    assert last == "bench: turning off" and night.run.returncode == 1


@pytest.mark.parametrize("number", [signal.SIGINT, signal.SIGTERM])
def test_somebody_who_stops_a_round_keeps_the_laptop_on(night, number):
    in_round_1(night)
    night.run.send_signal(number)
    assert night.end()[1] == f"bench: stopped: {number.name}. The laptop stays on."
    assert night.run.returncode == 1 and night.is_back() and night.is_on()


def test_a_failure_after_ctrl_c_does_not_make_it_forgotten(night):
    replace(night, "rig", '    run("stop", 60)', '    raise Failed("the rig does not stop")')
    in_round_1(night)
    night.run.send_signal(signal.SIGINT)
    last = night.end()[1]
    assert "the rig does not stop; stopped: SIGINT. The laptop stays on." in last and night.is_on() and night.is_back()


def test_ctrl_c_while_things_are_put_back_keeps_the_laptop_on(night):
    in_round_1(night)
    write(night.machine.path / "fail/rfkill-set", "")
    night.machine.sysfs("class/power_supply/BAT0/charge_now", 599_000)
    night.wait_for("waiting for Bluetooth")
    night.run.send_signal(signal.SIGINT)
    last = night.end()[1]
    assert last == "bench: stopped: the battery is below 15%; stopped: SIGINT. The laptop stays on."
    (night.machine.path / "fail/rfkill-set").unlink()
    assert night.is_back() and night.is_on()


def test_a_second_signal_while_roots_part_ends_leaves_the_rest_to_the_guard(night):
    night.start("rest", "--sudo", command="run")
    night.round_is_up(1)
    until(lambda: '"rig": "1f0e"' in night.machine.undo_file.read_text())
    write(night.machine.path / "slow/system-set", 0.5)
    night.run.terminate()
    until(lambda: "deactivating" in (night.machine.path / "services/driftwm-bench-root.service").read_text())
    night.run.terminate()
    told = night.end()[0]
    assert night.run.returncode == 130 and "puts the rest back" in told and "back to" not in told
    assert night.is_back(0)


@pytest.mark.parametrize("command", ["run", "night"])
def test_with_the_charger_never_asked_out_putting_back_has_no_limit(night, command):
    night.machine.patch_session(PUT_BACK=0)
    night.end_round("rehearsal", BROKEN)
    night.end_round(1)
    night.start(*["rest"] * (command == "run"), command=command)
    until(lambda: night.machine.settings()["bluetooth"] == "off")
    write(night.machine.path / "fail/rfkill-set", "")
    night.wait_for("waiting for Bluetooth")
    with pytest.raises(subprocess.TimeoutExpired):
        night.run.wait(1)
    (night.machine.path / "fail/rfkill-set").unlink()
    night.end()
    assert night.machine.settings() == {name: night.before[name] for name in night.machine.settings()}
    assert night.machine.clean() and night.is_on()


@pytest.mark.parametrize("when", ["before the two minutes", "during them"])
def test_another_login_keeps_the_laptop_on(night, when):
    night.machine.patch_session(OFF_AFTER=1)
    in_round_1(night, "--rounds", "1")
    if when == "during them":
        night.end_round(1)
        night.wait_for("turns itself off")
    night.machine.log_in_as("wayland", 6)
    night.end_round(1)
    told, last = night.end()
    assert last == "bench: you are logged in on tty4 too: log out there. The laptop stays on."
    assert "turns itself off" not in told and night.is_on() and night.is_back()


ANN = {"User": 4711, "Name": "ann"}


def test_somebody_else_who_is_logged_in_is_a_refusal(night):
    night.machine.log_in_as("wayland", 6, **ANN)
    night.start()
    last = night.end()[1]
    assert last == ("bench: refused, other users: ann is logged in too (tty4) and may have unsaved work. "
                    "The laptop stays on.")
    assert night.run.returncode == 1 and not night.asked() and night.is_untouched() and night.is_on()


def test_a_round_that_does_not_end_in_a_power_off_is_no_matter_of_other_users(night):
    night.machine.log_in_as("wayland", 6, **ANN)
    night.end_round(1)
    night.start("rest", command="run")
    night.end()
    assert night.run.returncode == 0


@pytest.mark.parametrize("own_logins", ["asked for", "not told"])
def test_somebody_else_who_logs_in_later_keeps_the_laptop_on(night, own_logins):
    in_round_1(night, "--rounds", "1")
    if own_logins == "not told":
        replace(night, "checks", "    own = own_session(root)\n", "    own = [][0]\n")
    night.machine.log_in_as("tty", 6, **ANN)
    night.end_round(1)
    told, last = night.end()
    assert last == "bench: ann is logged in too (tty4) and may have unsaved work. The laptop stays on."
    assert "turns itself off" not in told and night.is_on() and night.is_back()


def test_logins_that_cannot_be_asked_for_do_not_keep_the_laptop_on(night):
    in_round_1(night, "--rounds", "1")
    write(night.machine.path / "sessions.json", "no list")
    night.end_round(1)
    assert night.goes_off()


def test_a_round_that_broke_for_a_passing_cause_is_followed_by_the_next(night):
    night.end_round(1, BROKEN)
    night.end_round(2, failure("driftwm-again", "it died"))
    night.start()
    night.pull_the_charger()
    told, last = night.end()
    assert night.results() == ["broken-1.jsonl", "rehearsal.jsonl", "round-2.jsonl"]
    assert "bench: round 1 does not count: a passing cause\n" in told and "bench: round 2 counts\n" in told
    assert "bench:     but driftwm-again failed in it: it died\n" in told
    assert last == "bench: turning off" and night.run.returncode == 1 and not night.is_on()


def test_a_short_sleep_costs_only_its_round(night):
    source = night.machine.bench / "benchlib/session.py"
    clock = "time.clock_gettime(time.CLOCK_BOOTTIME)"
    text = source.read_text()
    assert text.count(clock) == 1
    source.write_text(text.replace(
        clock, f"{clock} + (60 if Path({str(night.machine.path / 'slept')!r}).exists() else 0)"))
    night.end_round(2)
    night.start()
    night.pull_the_charger()
    night.round_is_up(1)
    write(night.machine.path / "slept", "")
    night.end_round(1)
    told, last = night.end()
    assert "bench: round 1 does not count: the machine slept\n" in told and "bench: round 2 counts\n" in told
    assert last == "bench: turning off"


def test_a_paused_unit_that_cannot_be_looked_at_does_not_keep_the_laptop_on(night):
    write(night.machine.state / "paused.json", '["fancontrol.service"]')
    write(night.machine.path / "fail/show-fancontrol.service", "")
    night.end_round(1)
    night.start("--rounds", "1")
    night.pull_the_charger()
    assert night.end()[1] == "bench: turning off"


def test_a_list_of_paused_units_that_is_none_does_not_keep_the_laptop_on(night):
    write(night.machine.state / "paused.json", "null")
    night.end_round(1)
    night.start("--rounds", "1")
    night.pull_the_charger()
    told, last = night.end()
    assert "whether what you paused by hand runs again is not known: TypeError: " in told
    assert last == "bench: turning off" and night.run.returncode == 0


LONG = "mpv ended with 2\n" + "a line of its own\n" * 10


def test_a_failure_with_all_that_a_program_wrote_is_told_in_one_line(night):
    night.end_round(1, failure("driftwm-again", LONG))
    night.start("--rounds", "1")
    night.pull_the_charger()
    told, _ = night.end()
    assert "bench:     but driftwm-again failed in it: mpv ended with 2\n" in told and "of its own" not in told
    file = next(night.machine.home.glob(".local/share/driftwm-bench/*/round-1.jsonl"))
    assert LONG in [json.loads(line).get("reason") for line in file.read_text().splitlines()]


def test_a_last_round_that_does_not_count_turns_the_laptop_off_and_says_why(night):
    night.end_round(1)
    night.end_round(2, BROKEN)
    night.start()
    night.pull_the_charger()
    assert night.goes_off("round 2 does not count: a passing cause")
    assert night.run.returncode == 1 and night.is_back()


def test_a_wrong_password_changes_nothing(night):
    write(night.machine.path / "password", "wrong")
    night.start()
    _, last = night.end()
    assert last == "bench: stopped: sudo did not let it start. The laptop stays on."
    assert night.run.returncode == 1 and night.is_untouched() and night.is_on()


def test_ctrl_c_at_the_password_changes_nothing(night):
    write(night.machine.path / "password", "waits")
    night.start()
    until(night.asked)
    night.run.send_signal(signal.SIGINT)
    assert night.end()[1] == "bench: stopped: SIGINT. The laptop stays on."
    assert night.is_untouched() and night.is_on() and not night.machine.calls("systemd-run")


def test_a_charger_pulled_while_the_video_is_made_is_refused(night):
    write(night.machine.path / "slow/system-set", 0.1)
    night.start()
    until(night.asked)
    night.machine.plug(False)
    assert night.end()[1] == "bench: refused, charger: the charger is not plugged in. The laptop stays on."
    assert night.is_back(0) and not night.machine.calls("rfkill")


def test_a_system_service_that_does_not_stop_ends_it_with_all_the_others_back(night):
    write(night.machine.path / "fail/system-set", 1)
    night.start()
    last = night.end()[1]
    # systemd-run itself says nothing.
    assert last.startswith("bench: stopped: the part with root's rights did not start: fstrim.timer does not stop: ")
    assert last.endswith("not authorized. The laptop stays on.")
    assert night.settings() == night.before and night.is_on() and not night.machine.helper.exists()


def test_a_root_part_that_systemd_ends_while_it_starts_is_told_without_a_reason(night):
    write(night.machine.path / "slow/system-set", 0.3)
    night.start()
    until((night.machine.path / "root.pid").exists)
    os.kill(int((night.machine.path / "root.pid").read_text()), signal.SIGKILL)
    last = night.end()[1]
    assert "did not start: it gave no reason and may have taken more than 100 s" in last
    assert "journalctl -u driftwm-bench-root.service" in last and last.endswith("The laptop stays on.")
    assert night.settings() == night.before and not night.machine.helper.exists()


def test_a_start_that_can_neither_go_on_nor_go_back_names_the_line_for_it(night):
    write(night.machine.path / "fail/system-set", 10**6)
    night.start()
    told, last = night.end()
    assert f"bench:     sudo /usr/bin/python3 -I -B {night.machine.helper}/privileged.py restore\n" in told
    assert "fstrim.timer does not stop" in last


def test_the_root_part_does_not_serve_a_later_process_with_the_same_number(night):
    night.machine.helper.mkdir()
    served = night.machine.run("python3", "-I", "-B", night.machine.bench / "benchlib/privileged.py",
                               "serve", os.getpid(), 1)
    assert served.communicate(timeout=10)[0] == "the run has ended already\n"
    assert night.settings() == night.before and not (night.machine.helper / "state.json").exists()


def test_a_screen_that_is_elsewhere_does_not_hold_up_the_system_services(night):
    in_round_1(night)
    write(night.machine.path / "screen", "nobody")
    # The rig's watcher ends its unit when the screen shows something else.
    os.kill(int((night.machine.path / "rig").read_text().split()[2]), signal.SIGTERM)
    night.wait_for("waiting for a login of yours to be on screen")
    assert night.background()["tailscaled.service"] == "active" and not night.machine.helper.exists()
    write(night.machine.path / "screen", "mine")
    night.end()


def test_killed_at_night_everything_comes_back(night):
    night.start()
    night.pull_the_charger()
    night.round_is_up(1)
    night.run.kill()
    assert night.is_back() and night.is_on()


def test_a_killed_root_part_puts_its_own_things_back_and_ends_the_night(night):
    night.end_round(2)
    night.start()
    night.pull_the_charger()
    night.round_is_up(1)
    os.kill(int((night.machine.path / "root.pid").read_text()), signal.SIGKILL)
    until(lambda: not night.machine.helper.exists())
    assert night.dimming() == 3 and night.background()["tailscaled.service"] == "active"
    night.end_round(1)
    assert night.goes_off("stopped: the part with root's rights ended") and night.run.returncode == 1
    assert night.is_back() and night.results() == ["broken-1.jsonl", "rehearsal.jsonl"]


def test_a_root_part_that_is_gone_before_a_round_ends_the_night(night):
    night.start()
    night.wait_for(OUT)
    os.kill(int((night.machine.path / "root.pid").read_text()), signal.SIGKILL)
    until(lambda: not night.machine.helper.exists())
    night.machine.plug(False)
    assert night.goes_off("stopped: the part with root's rights ended")
    assert night.results() == ["rehearsal.jsonl"]


@pytest.mark.parametrize("times", [1, 2])
def test_a_root_part_is_asked_twice_whether_it_still_runs(night, times):
    night.start("--rounds", "1")
    night.pull_the_charger()
    night.round_is_up(1)
    write(night.machine.path / "fail/show-driftwm-bench-root.service", times)
    night.end_round(1)
    told, last = night.end()
    assert last == "bench: turning off"
    if times == 1:
        assert "round-1.jsonl" in night.results()
    else:
        assert "\nbench: stopped: whether the part with root's rights still runs is not known: " in told
        assert "broken-1.jsonl" in night.results()


def test_dimming_that_cannot_be_put_back_is_told_with_the_line_for_it(night):
    night.start("--rounds", "1")
    night.pull_the_charger()
    night.round_is_up(1)
    (night.machine.root / "sys" / night.panel).chmod(0o444)
    night.end_round(1)
    told = night.end()[0]
    assert "not put back: the panel dimming. The next" in told.splitlines()[-3] and night.run.returncode == 1
    assert "the system's services and timers are back" in told
    assert f"bench:     sudo /usr/bin/python3 -I -B {night.machine.helper}/privileged.py restore\n" in told


def test_only_dimming_that_has_settled_is_remembered(night):
    """tuned goes there in steps."""
    source = night.machine.bench / "benchlib/privileged.py"
    source.write_text(re.sub("^QUIET = .*$", "QUIET = 1.5", source.read_text(), flags=re.M))
    night.end_round(1)
    night.start("--rounds", "1")
    night.wait_for(OUT)
    night.machine.sysfs(night.panel, 1)
    night.machine.plug(False)
    time.sleep(0.3)
    night.machine.sysfs(night.panel, 3)
    night.end()
    assert night.is_back(3)


def test_dimming_that_tuned_sets_again_goes_off_again_and_the_first_comes_back(night):
    night.start("--rounds", "1")
    night.pull_the_charger()
    night.round_is_up(1)
    night.machine.sysfs(night.panel, 1)
    until(lambda: night.dimming() == 0)
    night.end_round(1)
    night.end()
    assert night.is_back(3)


def test_nothing_touches_the_dimming_while_the_charger_is_in(night):
    night.start()
    night.wait_for(OUT)
    night.machine.sysfs(night.panel, 2)
    time.sleep(0.6)
    assert night.dimming() == 2


def test_dimming_that_cannot_be_turned_off_does_not_stop_the_night(night):
    night.machine.patch_session(DIMMED=1)
    night.end_round(1)
    night.start("--rounds", "1")
    night.wait_for(OUT)
    night.machine.sysfs(night.panel, 3)
    (night.machine.root / "sys" / night.panel).chmod(0o444)
    night.machine.plug(False)
    told, last = night.end()
    assert "panel dimming level 3" in told and "the panel dimming stays on" in told
    assert last == "bench: turning off" and night.run.returncode == 0


def test_a_panel_without_such_dimming_is_not_waited_for(night):
    (night.machine.root / "sys" / night.panel).unlink()
    night.end_round(1)
    night.start("--rounds", "1")
    night.wait_for(OUT)
    night.machine.plug(False)
    told, last = night.end()
    assert "dimming" not in told and last == "bench: turning off"


@pytest.mark.parametrize("answer", ["yes", "no"])
def test_a_rehearsal_in_which_another_compositor_fails_asks_once(night, answer):
    niri = night.machine.path / "programs/niri"
    write(niri, "#!/bin/sh\necho niri 26")
    niri.chmod(0o755)
    night.end_round("rehearsal", failure("niri", "no output"))
    # As the round itself writes what the plan leaves out.
    night.end_round(1, '{"kind": "header", "skipped": {"niri": "failed in the rehearsal: no output"}}\n' + COUNTS)
    night.start("--rounds", "1", stdin=subprocess.PIPE)
    night.run.stdin.write(f"{answer}\n")
    night.run.stdin.flush()
    night.wait_for("niri failed in the rehearsal: no output")
    if answer == "no":
        told, last = night.end()
        assert "Go on without niri? Type yes: " in told
        assert last == "bench: stopped: niri failed in the rehearsal: no output. The laptop stays on."
        assert night.is_back(0) and night.is_on() and night.results() == ["rehearsal.jsonl"]
        return
    night.pull_the_charger()
    told, last = night.end()
    assert last == "bench: turning off" and night.run.returncode == 0
    assert "round 1 counts" in told and "failed in it" not in told
    plan = night.plan(1)
    assert plan["entries"] == ["driftwm", "driftwm-again", "console"]
    assert plan["left_out"] == {"niri": "failed in the rehearsal: no output"}


@pytest.mark.parametrize("line, reason", [
    (failure("driftwm-again", "it died"), "driftwm-again failed in the rehearsal: it died"),
    ('{"kind": "header", "skipped": {"driftwm": "--version ended with 1"}}\n' + COUNTS,
     "driftwm failed in the rehearsal: --version ended with 1"),
    (failure("driftwm", LONG), "driftwm failed in the rehearsal: mpv ended with 2"),
    (BROKEN, "the rehearsal broke off: a passing cause")])
def test_a_rehearsal_that_driftwm_does_not_pass_ends_the_night(night, line, reason):
    night.end_round("rehearsal", line)
    night.start()
    told, last = night.end()
    assert last == f"bench: stopped: {reason}. The laptop stays on." and "Go on" not in told
    assert night.run.returncode == 1 and night.is_back(0) and night.is_on() and OUT not in told
    assert "of its own" not in told


def test_a_reason_without_an_end_is_cut(night):
    night.end_round("rehearsal", failure("driftwm", "x" * 500))
    night.start()
    last = night.end()[1]
    assert last.startswith("bench: stopped: driftwm failed in the rehearsal: xxx")
    assert last.endswith("xxx. The laptop stays on.") and len(last) < 250


def test_a_refused_power_off_is_tried_again(night):
    write(night.machine.path / "fail/poweroff-set", 3)
    night.end_round(1)
    night.start("--rounds", "1")
    night.pull_the_charger()
    told, last = night.end()
    assert told.count("turning off did not work, trying for 5 minutes: ") == 1
    assert last == "bench: turning off" and not night.is_on() and len(night.machine.calls("poweroff")) == 4


def test_a_power_off_that_stays_refused_is_given_up(night):
    night.machine.patch_session(OFF_TRIES=0.3)
    write(night.machine.path / "fail/poweroff-set", 10**6)
    night.end_round(1)
    night.start("--rounds", "1")
    night.pull_the_charger()
    assert "it could not be turned off: " in (last := night.end()[1]) and "not authorized. The laptop stays on" in last


def test_after_a_refused_power_off_a_signal_keeps_the_laptop_on_again(night):
    night.machine.patch_session(OFF_AGAIN=60)
    write(night.machine.path / "fail/poweroff-set", 1)
    night.end_round(1)
    night.start("--rounds", "1")
    night.pull_the_charger()
    night.wait_for("turning off did not work")
    night.run.send_signal(signal.SIGTERM)
    assert night.end()[1] == "bench: stopped: SIGTERM. The laptop stays on." and night.is_on()


@pytest.mark.parametrize("number", [signal.SIGINT, signal.SIGTERM, signal.SIGHUP])
def test_a_signal_counts_while_the_power_off_has_no_answer(night, number):
    write(night.machine.path / "hang/poweroff-set", "")
    night.end_round(1)
    night.start("--rounds", "1")
    night.pull_the_charger()
    until(lambda: night.machine.calls("poweroff"))
    night.run.send_signal(number)
    assert night.end()[1] == f"bench: stopped: {number.name}. The laptop stays on." and night.is_on()


def with_jobs(night, state="activating", before="inactive"):
    """Timers that start at once what they missed, when they come back."""
    for timer, folder, service in (("fstrim", "services", "scrub"), ("backup", "timers", "photos")):
        write(night.machine.path / "jobs" / f"{timer}.timer", f"{service}.service {state}")
        write(night.machine.path / folder / f"{service}.service", before)
        write(night.machine.path / "since" / f"{service}.service", 1)
    night.before = night.settings()
    night.end_round(1)


def job_ends(night, folder, name):
    write(night.machine.path / folder / name, "inactive")


@pytest.mark.parametrize("state", ["activating", "active"])
def test_the_power_off_waits_for_the_jobs_that_the_timers_missed(night, state):
    """systemd calls a job of type `simple` active as soon as it runs."""
    with_jobs(night, state)
    night.start("--rounds", "1")
    night.pull_the_charger()
    told = night.wait_for(" to finish, ")
    assert told == "bench: waiting for scrub.service, photos.service to finish, 30 minutes at most\n"
    job_ends(night, "services", "scrub.service")
    assert "waiting for photos.service to finish" in night.wait_for(" to finish, ")
    time.sleep(0.5)
    assert night.is_on() and night.run.poll() is None and not night.machine.calls("poweroff")
    job_ends(night, "timers", "photos.service")
    told, last = night.end()
    assert told.splitlines() == ["bench: turning off"] and night.run.returncode == 0 and night.is_back()


@pytest.mark.parametrize("state, before", [("active", "active"), ("exited", "inactive")])
def test_a_daemon_or_a_finished_job_does_not_hold_up_the_power_off(night, state, before):
    with_jobs(night, state, before)
    night.start("--rounds", "1")
    night.pull_the_charger()
    told, last = night.end()
    assert "waiting for scrub" not in told and "waiting for photos" not in told
    assert last == "bench: turning off" and night.run.returncode == 0


def test_a_job_that_takes_too_long_is_not_waited_for(night):
    night.machine.patch_session(JOBS=0.5)
    with_jobs(night)
    night.start("--rounds", "1")
    night.pull_the_charger()
    night.wait_for("waiting for scrub.service")
    told, last = night.end()
    assert "the laptop goes off although this still runs: scrub.service, photos.service\n" in told
    assert last == "bench: turning off" and not night.is_on()


@pytest.mark.parametrize("charge", [599_000, None])
def test_a_job_does_not_run_the_battery_empty(night, charge):
    with_jobs(night)
    night.start("--rounds", "1")
    night.pull_the_charger()
    night.wait_for("waiting for scrub.service")
    if charge:
        night.machine.sysfs("class/power_supply/BAT0/charge_now", charge)
    else:
        (night.machine.root / "sys/class/power_supply/BAT0/charge_now").unlink()
    told, last = night.end()
    assert "the laptop goes off although this still runs: scrub.service, photos.service\n" in told
    assert last == "bench: turning off" and not night.is_on()


def test_a_charger_put_in_while_a_job_runs_keeps_the_laptop_on(night):
    with_jobs(night)
    night.start("--rounds", "1")
    night.pull_the_charger()
    night.wait_for("waiting for scrub.service")
    night.machine.plug(True)
    assert night.end()[1] == "bench: the charger is in. The laptop stays on." and not night.machine.calls("poweroff")


@pytest.mark.parametrize("options", [(), ("--short",)])
def test_it_says_that_the_laptop_goes_off_before_it_asks_for_the_password(night, options):
    write(night.machine.path / "password", "waits")
    night.start(*options)
    until(night.asked)
    night.run.send_signal(signal.SIGINT)
    before, asked, _ = night.end()[0].partition("sudo password")
    assert asked and "this turns the laptop off, also with --short" in before


@pytest.mark.parametrize("name, mode", [
    ("benchlib/privileged.py", 0o646), ("benchlib/undo.py", 0o646), ("benchlib", 0o757), ("benchlib", 0o1777),
    ("benchlib/__pycache__", 0o1777), ("../../repos", 0o757)])
def test_root_starts_nothing_that_somebody_else_can_change(night, name, mode):
    path = night.machine.bench / name
    if name.endswith("__pycache__"):
        path.mkdir()
    path.chmod(mode)
    night.start()
    last = night.end()[1]
    assert f"bench: refused, checkout: others than you and root can write {path.resolve()}, and root " in last
    assert night.run.returncode == 1 and not night.asked() and night.is_untouched()


def test_the_checkout_may_stand_in_a_folder_where_everybody_has_their_own_files(night):
    night.machine.bench.parent.chmod(0o1777)
    night.start()
    night.wait_for(OUT)


def test_a_run_without_root_does_not_mind_who_can_change_the_checkout(night):
    (night.machine.bench / "benchlib").chmod(0o757)
    night.end_round(1)
    night.start("rest", command="run")
    night.end()
    assert night.run.returncode == 0


def test_a_group_may_write_only_if_nobody_else_is_in_it(night, monkeypatch):
    path = night.machine.bench / "benchlib/undo.py"
    monkeypatch.setattr(helper, "OWNERS", {os.getuid()})
    path.chmod(0o664)
    me = SimpleNamespace(pw_name="me", pw_gid=path.stat().st_gid)
    monkeypatch.setattr(helper.pwd, "getpwuid", lambda _: me)
    for name, members, loose in (("me", [], False), ("me", ["me"], False), ("me", ["me", "ann"], True),
                                 ("users", [], True)):
        monkeypatch.setattr(helper.grp, "getgrgid", lambda _: SimpleNamespace(gr_name=name, gr_mem=members))
        assert helper.loose(path, above=False) is loose
    me.pw_gid += 1
    assert helper.loose(path, above=False)


def test_roots_part_takes_no_tool_from_the_callers_path(night):
    theirs = night.machine.path / "theirs"
    write(theirs / "systemctl", f"#!/bin/sh\ntouch {theirs}/used\nexec {night.machine.path}/tools/systemctl \"$@\"")
    (theirs / "systemctl").chmod(0o755)
    told = night.machine.run("env", f"PATH={theirs}:{night.machine.path}/tools", "/usr/bin/python3", "-I", "-B",
                             night.machine.bench / "benchlib/privileged.py", "start", os.getpid(), 1)
    assert "the run has ended already" in told.communicate(timeout=WAIT)[0]
    assert night.machine.calls("systemctl show") and not (theirs / "used").exists()


def test_without_its_stand_in_the_power_off_finds_nothing(night):
    """The tests must not be able to turn off the machine they run on."""
    for name in ("session", "helper", "privileged"):
        source = (night.machine.bench / f"benchlib/{name}.py").read_text()
        assert not re.search("/usr/bin/(system|sudo)", source)
        assert "/usr/sbin" not in source
    ask = "import sys; sys.path.insert(0, sys.argv[1])\nfrom benchlib import session\nprint(session.POWER_OFF[0])"
    asked = night.machine.run("python3", "-B", "-c", ask, night.machine.bench)
    assert asked.communicate(timeout=WAIT)[0].strip() == str(night.machine.path / "tools/systemctl")
    assert night.machine.environment()["DBUS_SYSTEM_BUS_ADDRESS"] == "unix:path=/nonexistent"


def test_a_part_run_with_sudo_pauses_the_system_and_leaves_the_laptop_on(night):
    night.start("rest", "--sudo", command="run")
    until(lambda: night.machine.undo_file.exists() and (night.machine.path / "up-1").exists())
    assert {name for name, state in night.background().items() if state == "inactive"} == PAUSED
    night.end_round(1)
    told, _ = night.end()
    assert night.run.returncode == 0 and night.is_back(0) and night.is_on() and "The laptop" not in told
    assert night.plan(1)["background_stopped"] is True


def test_a_part_run_without_sudo_asks_for_no_password(night):
    night.end_round(1)
    night.start("rest", command="run")
    night.end()
    assert night.run.returncode == 0 and not night.asked()
    assert night.plan(1)["background_stopped"] is False
    assert night.background() == {name: night.before[name] for name in night.background()}


def left_behind(night):
    """The state after root's part could not start a service again."""
    night.end_round(1)
    night.start("--rounds", "1")
    night.wait_for(OUT)
    write(night.machine.path / "fail/system-set", 10**6)
    night.run.kill()
    until(lambda: "inactive" in (night.machine.path / "services/driftwm-bench-root.service").read_text())
    until(night.machine.clean)
    write(night.machine.path / "fail/system-set", 0)
    assert night.background()["tailscaled.service"] == "inactive"


def test_restore_names_the_line_that_puts_the_rest_back(night):
    left_behind(night)
    told = night.machine.cli("restore").communicate(timeout=WAIT)[0]
    line = f"sudo /usr/bin/python3 -I -B {night.machine.helper}/privileged.py restore"
    assert f"    {line}\n" in told
    night.machine.run(*line.split()[1:]).communicate(timeout=WAIT)
    assert night.is_back(0)
    assert "privileged.py" not in night.machine.cli("restore").communicate(timeout=WAIT)[0]


def test_the_next_night_puts_back_what_the_last_one_left(night):
    left_behind(night)
    night.start("--rounds", "1")
    night.pull_the_charger()
    assert night.end()[1] == "bench: turning off" and night.is_back()


def test_a_service_that_stays_down_is_named_with_the_line_to_start_it(night):
    night.end_round(1)
    night.start("--rounds", "1")
    night.pull_the_charger()
    # The first that is started again is the timer.
    until(lambda: night.dimming() == 0)
    write(night.machine.path / "fail/system-set", 1)
    told, last = night.end()
    assert "bench:     sudo systemctl start fstrim.timer\n" in told and last == "bench: turning off"
    assert "not put back: fstrim.timer. The next" in told.splitlines()[-3] and night.run.returncode == 1
    assert night.background()["tailscaled.service"] == "active"
