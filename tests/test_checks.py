"""Every reason to refuse a run, and what doctor lists."""

import json
import os
import sys

import pytest
from fake_machine import BENCH, write

sys.path.insert(0, str(BENCH))
from benchlib import checks, undo  # noqa: E402


@pytest.fixture
def ready(machine, monkeypatch):
    """A machine that passes every check, seen by the checks."""
    machine.add_rig()
    for name, value in machine.environment().items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(checks, "RIG_PATH", str(machine.path / "programs"))
    monkeypatch.setattr(checks, "USB_LIST", machine.home / ".config/driftwm-bench/usb.json")
    monkeypatch.setattr(undo, "ROOT", machine.root)
    monkeypatch.setattr(undo, "PAUSED", machine.state / "paused.json")
    return machine


def test_a_ready_machine_is_not_refused(ready):
    root = ready.root
    reasons = [checks.charger("rest", root), checks.charger("battery", root), checks.charge(1, 25, root),
               checks.screens(root), checks.usb(root), checks.login(root), checks.other_logins(root),
               checks.other_users(root), checks.programs()]
    assert reasons == [None] * 9


def test_charger(ready):
    ready.plug(False)
    assert "not plugged in" in checks.charger("rest", ready.root)
    ready.plug(True)
    ready.sysfs("class/power_supply/BAT0/status", "Discharging")
    assert "discharging although" in checks.charger("battery", ready.root)


def test_a_machine_without_a_battery_has_no_battery_part(ready):
    ready.sysfs("class/power_supply/BAT0/type", "UPS")
    assert checks.charger("rest", ready.root) is None
    assert "no battery" in checks.charger("battery", ready.root)


def test_charge_counts_what_is_above_a_quarter(ready):
    # 3.0 of 4.0 Ah at 15 V: 2.0 Ah, 30 Wh, are above a quarter.
    assert checks.charge(1, 29.9, ready.root) is None
    assert "30.0 Wh above 25%, and 1 battery round(s) take 30.1 Wh" in checks.charge(1, 30.1, ready.root)
    assert "take 50.0 Wh" in checks.charge(2, 25, ready.root)


@pytest.mark.parametrize("charged, rounds", [(0.55, 0), (0.60, 1), (0.80, 1), (0.92, 2), (1, 2)])
def test_how_many_rounds_fit_into_the_laptops_battery(ready, charged, rounds):
    """At the 80 % limit it is one."""
    for name, value in (("charge_full", 5_843_000), ("charge_now", round(5_843_000 * charged)),
                        ("voltage_now", 7_700_000)):
        ready.sysfs(f"class/power_supply/BAT0/{name}", value)
    fitting = [number for number in (1, 2, 3) if checks.charge(number, checks.ROUND_WH, ready.root) is None]
    assert len(fitting) == rounds


def test_a_gauge_that_does_not_count_charge(ready):
    (ready.root / "sys/class/power_supply/BAT0/charge_now").unlink()
    assert "does not say" in checks.charge(1, 25, ready.root)


def test_screens(ready):
    ready.sysfs("class/drm/card1-DP-2/status", "disconnected")
    assert checks.screens(ready.root) is None
    ready.sysfs("class/drm/card1-DP-2/status", "connected")
    assert checks.screens(ready.root) == "unplug the display on DP-2"
    ready.sysfs("class/drm/card1-DP-2/status", "disconnected")
    ready.sysfs("class/drm/card1-eDP-1/status", "disconnected")
    assert "found 0" in checks.screens(ready.root)


def test_the_same_panel_on_two_cards_counts_twice(ready):
    ready.sysfs("class/drm/card0-eDP-1/status", "connected")
    assert "found 2" in checks.screens(ready.root)


def test_a_panel_that_cannot_show_what_the_others_do(ready):
    ready.sysfs("class/drm/card1-eDP-1/modes", "2880x1920\n1920x1200")
    assert checks.screens(ready.root) == "the display eDP-1 has no mode 1920x1080, and every round needs it"


def plug_usb(machine, bus, controller, port, device, name, hub="usb"):
    directory = machine.root / f"sys/devices/pci0000:00/{controller}/{hub}{bus}/{bus}-{port}"
    vendor, product = device.split(":")
    for file, value in (("idVendor", vendor), ("idProduct", product), ("devpath", port), ("product", name),
                        ("serial", "S3CRET")):
        write(directory / file, value)
    link = machine.root / f"sys/bus/usb/devices/{bus}-{port}"
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(directory)
    return link


def test_usb_is_confirmed_once_and_then_compared(ready, capsys):
    checks.USB_LIST.unlink()
    plug_usb(ready, 1, "0000:c5:00.4", "1", "2541:fa03", "Finger Print")
    assert "not confirmed yet" in checks.usb(ready.root)
    assert checks.usb(ready.root, ask=lambda _: "no") == "unplug what is not built in"
    assert not checks.USB_LIST.exists()
    assert checks.usb(ready.root, ask=lambda _: "yes") is None
    assert "Finger Print" in capsys.readouterr().out
    assert "S3CRET" not in checks.USB_LIST.read_text()

    def never(_):
        raise AssertionError("asked again")

    assert checks.usb(ready.root, ask=never) is None
    plug_usb(ready, 3, "0000:c7:00.0", "1.2", "046d:c534", "USB Receiver")
    assert "unplug: 046d:c534 0000:c7:00.0/1.2 USB Receiver" in checks.usb(ready.root, ask=never)


def test_a_usb_bus_numbered_anew_is_the_same_device(ready):
    link = plug_usb(ready, 1, "0000:c5:00.4", "1", "2541:fa03", "Finger Print")
    write(checks.USB_LIST, json.dumps(list(checks.usb_devices(ready.root))))
    link.unlink()
    plug_usb(ready, 3, "0000:c5:00.4", "1", "2541:fa03", "Finger Print")
    assert checks.usb(ready.root) is None
    plug_usb(ready, 3, "0000:c5:00.4", "2", "2541:fa03", "Finger Print")
    assert "c5:00.4/2" in checks.usb(ready.root)


def test_a_broken_usb_list_is_not_taken_for_a_confirmed_one(ready):
    checks.USB_LIST.write_text("{")
    assert "cannot be read" in checks.usb(ready.root)


@pytest.mark.parametrize("session", [
    {"kind": "wayland"}, {"kind": "tty", "Seat": ""}, {"kind": "tty", "Active": "no", "State": "online"},
    {"kind": "tty", "State": "closing"}])
def test_only_a_text_login_at_the_screen_will_do(ready, session):
    ready.log_in_as(**session)
    assert "start this in a text login" in checks.login(ready.root)


def test_a_program_outside_any_login_is_refused(ready):
    write(ready.root / "proc/self/cgroup", "0::/user.slice/user-1000.slice/user@1000.service/tmux.scope")
    assert "start this in a text login" in checks.login(ready.root)


@pytest.mark.parametrize("session", [
    {"kind": "wayland"}, {"kind": "tty"}, {"kind": "unspecified"}, {"kind": "wayland", "Seat": ""}])
def test_there_must_be_no_other_login_at_the_screen(ready, session):
    ready.log_in_as(login=6, **session)
    assert checks.other_logins(ready.root) == "you are logged in on tty4 too: log out there"
    ready.log_in_as(login=6, State="closing", **session)
    assert checks.other_logins(ready.root) is None


def test_a_login_over_ssh_is_refused(ready):
    ready.log_in_as("tty", 7, Seat="", Remote="yes")
    assert "logged in over ssh too" in checks.other_logins(ready.root)
    ready.log_in_as("tty", 7, Seat="", Remote="yes", State="closing")
    assert checks.other_logins(ready.root) is None


ANN = {"User": 4711, "Name": "ann"}


@pytest.mark.parametrize("session, told", [
    ({**ANN, "kind": "wayland"}, "ann is logged in too (tty4) and may have unsaved work"),
    ({**ANN, "kind": "tty", "State": "online"}, "ann is logged in too (tty4) and may have unsaved work"),
    ({**ANN, "kind": "tty", "TTY": "", "Remote": "yes"}, "ann is logged in too (session 6) and may have unsaved work"),
    ({"User": 0, "Name": "root", "Class": "user-early", "kind": "tty"},
     "root is logged in too (tty4) and may have unsaved work"),
    ({**ANN, "kind": "wayland", "State": "closing"}, None),
    ({**ANN, "kind": "unspecified", "Class": "manager"}, None),
    ({"User": 979, "Name": "driftrig", "Class": "user-light", "kind": "wayland"}, None)])
def test_somebody_else_who_is_logged_in_is_named(ready, session, told):
    ready.log_in_as(login=6, **session)
    assert checks.other_users(ready.root) == told
    # It is no login of one's own.
    assert checks.other_logins(ready.root) is None


@pytest.mark.parametrize("session, populated, told", [
    (ANN, 1, "ann has logged out (pts/1), but left programs running that may hold unsaved work"),
    (ANN, 0, None),
    ({"User": 979, "Name": "driftrig", "Class": "user-light"}, 1, None),
    ({"User": 60578, "Name": "gdm-greeter", "Class": "greeter"}, 1, None)])
def test_programs_that_somebody_else_left_running_count_like_a_login(ready, session, populated, told):
    ready.log_in_as("tty", 6, **session, TTY="pts/1", Remote="yes", Scope="session-6.scope", State="closing")
    write(ready.root / f"sys/fs/cgroup/user.slice/user-{session['User']}.slice/session-6.scope/cgroup.events",
          f"populated {populated}\nfrozen 0")
    assert checks.other_users(ready.root) == told


def test_missing_programs_are_named(ready):
    for name in ("mpv", "ffmpeg", "dbus-run-session"):
        (ready.path / "programs" / name).unlink()
    assert checks.programs() == (
        "mpv, ffmpeg, dbus-run-session missing: sudo dnf install mpv ffmpeg-free dbus-daemon")


def test_a_full_disk(ready, monkeypatch):
    monkeypatch.setattr(checks, "DISK_GB", 10**9)
    assert f"GB free on {checks.Path.home()}" in checks.disk()


def test_a_check_that_cannot_be_made_is_a_refusal(ready, monkeypatch):
    monkeypatch.setattr(undo, "CALL", 0.2)
    write(ready.path / "hang/loginctl", "")
    assert list(checks.failures([("login", checks.login)])) == [("login", "loginctl did not answer within 0.2 s")]


def test_timers_due(ready):
    write(ready.path / "list-timers", json.dumps(
        [{"next": 2_000 * 10**6, "unit": "late.timer"}, {"next": 900 * 10**6, "unit": "soon.timer"},
         {"next": None, "unit": "never.timer"}]))
    assert checks.timers_due(1_000) == [(900, "soon.timer")]


def cpu(machine, group, seconds):
    write(machine.root / "sys/fs/cgroup" / group / "cpu.stat", f"usage_usec {round(seconds * 1e6)}\nuser_usec 1")


def test_background_names_the_busy_units_and_the_lines_to_pause_them(ready, monkeypatch, capsys):
    """Judged as a sample is: without this login itself."""
    user = f"user.slice/user-{os.getuid()}.slice"

    def after(seconds):
        cpu(ready, "system.slice", 110 + seconds * 0.02)
        cpu(ready, "system.slice/tailscaled.service", 100 + seconds * 0.02)
        cpu(ready, "user.slice", 60 + seconds * 0.101)
        cpu(ready, f"{user}/session-5.scope", 5 + seconds * 0.1)
        cpu(ready, f"{user}/user@1.service/app.slice/sync.service", 7 + seconds * 0.001)

    after(0)
    write(ready.path / "system-timers/fstrim.timer", "active")
    write(ready.path / "system-timers/run-u7.timer", "active")
    for name in ("packagekit.service", "systemd-oomd.service", "systemd-oomd.socket"):
        write(ready.path / "services" / name, "active")
    monkeypatch.setattr(checks.time, "sleep", after)
    checks.background(60, ready.root)
    lines = [line.strip() for line in capsys.readouterr().out.splitlines()]
    assert "2.00 % of a core  tailscaled.service" in lines
    assert "0.10 % of a core  sync.service" in lines
    assert any(line.startswith("2.10 % together, too much") for line in lines)
    # A timer made on the spot could not be started again, and PackageKit
    # starts by itself.
    again = "fstrim.timer tailscaled.service systemd-oomd.socket systemd-oomd.service"
    assert f"sudo systemctl stop {again} packagekit.service" in lines
    assert f"sudo systemctl start {again}" in lines
    assert any("tailscaled takes its ssh along" in line for line in lines)
    assert not [line for line in ready.calls() if " sudo " in line or "systemctl stop" in line]

    # Asked again with one of them paused, it must not forget that one.
    for name in ("tailscaled", "packagekit"):
        write(ready.path / f"services/{name}.service", "inactive")
    checks.background(60, ready.root)
    assert "ssh along" not in capsys.readouterr().out
    undo.name_paused()
    assert "    sudo systemctl start tailscaled.service\n" in capsys.readouterr().out
