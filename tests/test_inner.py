import configparser
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import tomllib
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
from fake_machine import WAIT

BENCH = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BENCH))

from benchlib import clients, compositor, counters, inner, table  # noqa: E402

ENTRIES = ["driftwm", "driftwm-again", "driftwm-tip", "sway", "niri", "hyprland", "gnome", "umbriel", "console"]
PLAN = {"part": "rest", "round": 1, "seed": 5, "short": False, "battery_controls": False, "entries": ENTRIES,
        "ends_at": 0}


def order(**plan):
    return [(visit.entry, visit.purpose) for visit in inner.schedule({**PLAN, **plan})]


def test_the_order_comes_from_the_seed_and_the_round():
    assert order() == order()
    assert len({tuple(order(seed=seed)) for seed in range(20)}) > 10
    assert len({tuple(order(round=number)) for number in range(20)}) > 10
    assert sorted(order()) == sorted(order(round=2))


def test_the_console_stands_at_both_ends():
    for part, first in (("rest", 0), ("battery", 1)):
        visits = order(part=part)
        assert [at for at, visit in enumerate(visits) if visit[0] == "console"] == [first, len(visits) - 1]


def test_a_battery_round_opens_warm():
    assert order(part="battery")[0] == ("driftwm", "warm-up")
    assert order(part="battery", battery_controls=True)[0] == ("driftwm", "controls")


def test_the_controls_need_driftwm_only():
    assert order(part="controls") == [("driftwm", "controls")]


def test_a_program_with_a_file_capability_gets_a_second_start(monkeypatch):
    monkeypatch.setattr(compositor, "binary", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(compositor, "has_capability", lambda path: path.endswith("sway"))
    visits = order()
    assert visits[visits.index(("sway", "measure")) + 1] == ("sway", "gpu")
    assert sum(purpose == "gpu" for _, purpose in visits) == 1


def with_a_capability(monkeypatch, name):
    monkeypatch.setattr(compositor, "binary", lambda entry: f"/usr/bin/{entry}")
    monkeypatch.setattr(compositor, "has_capability", lambda path: path.endswith(name))


def test_a_battery_round_shows_the_video_beside_a_terminal_in_every_start(monkeypatch):
    with_a_capability(monkeypatch, "sway")
    visits = [visit for visit in inner.schedule({**PLAN, "part": "battery"})
              if visit.entry != "console" and visit.purpose in ("measure", "gpu")]
    assert [visit.entry for visit in visits if visit.purpose == "gpu"] == ["sway"]
    for visit in visits:
        scenes = [step.scene for step in visit.steps]
        at = scenes.index("video-beside")
        assert scenes[at - 1:at + 2] == ["video", "video-beside", "video-fullscreen"]
        assert inner.replace(visit.steps[at], scene="video") == visit.steps[at - 1]


def test_the_rehearsal_shows_everybody_the_video_beside_a_terminal(monkeypatch):
    with_a_capability(monkeypatch, "sway")
    rest = {**PLAN, "short": True, "entries": [entry for entry in ENTRIES if entry != "console"]}
    visits = inner.schedule({**rest, "rehearsal": True})
    assert {visit.entry for visit in visits} == set(rest["entries"])
    assert all("video-beside" in [step.scene for step in visit.steps] for visit in visits)
    assert inner.estimate({**rest, "rehearsal": True}) > inner.estimate(rest) + 8 * 10
    assert not [step for visit in inner.schedule(rest) for step in visit.steps if "video" in step.scene]


def test_a_battery_round_starts_driftwm_once_more_without_x11():
    extra = [visit for visit in inner.schedule({**PLAN, "part": "battery"}) if visit.purpose == "no-x11"]
    assert [(visit.entry, visit.steps) for visit in extra] == [("driftwm", (inner.Step("empty", 45, 30),))]
    assert "no-x11" not in [purpose for part in ("rest", "controls") for _, purpose in order(part=part)]
    assert "no-x11" not in [purpose for _, purpose in order(part="battery", entries=["sway", "console"])]


def test_the_estimate_grows_with_the_entries_and_shrinks_with_short():
    battery = {**PLAN, "part": "battery"}
    assert inner.estimate({**battery, "entries": ["driftwm"]}) < inner.estimate(battery)
    assert inner.estimate({**battery, "short": True}) < inner.estimate(battery) / 4
    assert inner.estimate({**battery, "battery_controls": True}) > inner.estimate(battery)


def reading(at, cpu=0, switches=0, gpu=0, **more):
    nothing = {"threads": {}, "processes": {}}
    thread = {"threads": {(5, 5, 1): (cpu, switches)}, "processes": {}, "names": {5: "comp"}}
    return {"time": at, "compositor": thread,
            "gpu": {"engines": {("card", 1, "gfx"): gpu}, "memory": {}, "clients": {1}, "open": 1, "hidden": {},
                    "gone": [], "own": 5},
            "memory": {"bytes": {5: 1 << 20}, "hidden": {}, "gone": [], "swap_untold": 0, "own": 5},
            "clients": nothing, "kernel": nothing, "tool": nothing, "idle": {}, "interrupts": at * 60, "cgroups": {},
            "scope": None, **more}


def tick(t, **more):
    return {"t": t, "status": "Discharging", "online": False, "current_ua": 1_000_000, "voltage_uv": 10_000_000,
            "chip_w": 2.0, "brightness": None, "actual_brightness": None, "panel_power_savings": None, **more}


def test_a_window_becomes_rates():
    values, reasons, _ = inner.derive(
        reading(0), reading(10, cpu=200_000_000, switches=50, gpu=1_000_000_000), [tick(0), tick(5), tick(10)], "",
        "amdgpu")
    assert (values["cpu_pct"], values["wakeups_s"], values["gpu_pct"]) == (2, 5, 10)
    assert (values["battery_w"], values["chip_w"], values["gpu_interrupts_s"]) == (10, 2, 60)
    assert set(reasons) == {name for name, value in values.items() if value is None}


def test_a_gauge_without_a_number_gives_no_power_and_a_reason():
    for broken in ({"current_ua": None}, {"current_ua": 0}, {"voltage_uv": None}, {"status": "Charging"}):
        values, reasons, _ = inner.derive(reading(0), reading(10), [tick(0), tick(5, **broken)], "", "amdgpu")
        assert values["battery_w"] is None and reasons["battery_w"]


def test_work_by_processes_nobody_saw_is_told():
    scope = "user.slice/session-3.scope"
    values, _, _ = inner.derive(
        reading(0, cgroups={"user.slice": 0, scope: 0, "system.slice": 0}, scope=0),
        reading(10, cpu=100_000_000, scope=300_000,
                cgroups={"user.slice": 310_000, scope: 310_000, "system.slice": 200_000}),
        [tick(0)], scope, "amdgpu")
    assert values["unseen_pct"] == pytest.approx(2)
    assert values["outside_pct"] == pytest.approx(2)


def test_nothing_unseen_comes_out_below_zero(monkeypatch):
    """Every look costs the tool a millisecond, while the compositor keeps
    using half a core: the session's total holds all that the others count."""
    now, used = [0.0], {"compositor": 0.0, "tool": 0.0}

    def costs(value, seconds=0.001):
        def look(*_):
            seen = value()
            now[0] += seconds
            used["tool"] += seconds
            return seen
        return look

    def work(pids):
        pids = list(pids)
        who = "tool" if os.getpid() in pids else "compositor" if 5 in pids else None
        spent = now[0] / 2 if who == "compositor" else used.get(who, 0)
        return {"threads": {(1, 1, 1): (round(spent * 1e9), 0)}, "processes": {}, "names": {1: who}}

    for name, value in (("cgroups", dict), ("idle_states", dict), ("interrupts", lambda: None),
                        ("gpu", lambda: {"engines": {}, "memory": {}, "clients": set(), "open": 0, "hidden": {},
                                         "gone": [], "own": 5}),
                        ("usage", lambda: round((now[0] / 2 + used["tool"]) * 1e6))):
        monkeypatch.setattr(counters, name, costs(value))
    # Slow enough to show in any span it were read in.
    monkeypatch.setattr(counters, "memory",
                        costs(lambda: {"bytes": {}, "hidden": {}, "gone": [], "swap_untold": 0, "own": 5}, seconds=1))
    monkeypatch.setattr(counters, "work", lambda pids: costs(lambda: work(pids))())
    monkeypatch.setattr(counters, "processes", dict)
    monkeypatch.setattr(inner, "time", SimpleNamespace(monotonic=costs(lambda: now[0])))
    this = SimpleNamespace(session=SimpleNamespace(split=lambda: ({5}, {6})), driver=None, scope="s")
    running = SimpleNamespace(pid=5)
    before = inner.Round.read(this, running)
    now[0] += 10
    values, _, _ = inner.derive(before, inner.Round.read(this, running, last=True), [], "s", None)
    assert values["cpu_pct"] == pytest.approx(50, abs=0.1)
    assert 0 <= values["unseen_pct"] < 0.1


def test_the_compositors_time_is_told_by_process():
    """So that a helper's start-up work shows as the helper's."""
    two = {"threads": {(5, 5, 1): (100_000_000, 0), (6, 6, 1): (300_000_000, 0)}, "processes": {},
           "names": {5: "gnome-shell", 6: "ibus-daemon"}}
    _, _, detail = inner.derive(reading(0), reading(10, compositor=two), [tick(0)], "", "amdgpu")
    assert detail["processes"] == {"ibus-daemon": 3, "gnome-shell": 1}


def test_memory_is_read_at_the_windows_second_reading_only():
    this = SimpleNamespace(session=SimpleNamespace(split=lambda: (set(), set())), driver=None, scope="s")
    running = SimpleNamespace(pid=os.getpid())
    assert [inner.Round.read(this, running, last=last)["memory"] is None for last in (False, True)] == [True, False]


def holding(**more):
    """What derive makes of a window with a compositor, its bus and two helpers
    of one name."""
    work = {"threads": {}, "processes": {}, "names": {5: "comp", 6: "bus", 7: "helper", 8: "helper"}}

    def client(pid, spelling="resident", **regions):
        return {"pid": pid, "regions": regions, "from": spelling}

    memory = {"bytes": {5: 100 << 20, 6: 3 << 19, 7: 2 << 20, 8: 4 << 20}, "hidden": {}, "gone": [],
              "swap_untold": 0, "own": 5}
    gpu = {"engines": {}, "clients": {1, 2}, "open": 2, "hidden": {}, "gone": [], "own": 5,
           "memory": {("card", "1"): client(5, vram=30 << 20, gtt=1 << 20, cpu=0),
                      ("card", "2"): client(7, "total", vram=2 << 20)}}
    after = {**reading(10, compositor=work, memory={**memory, **more}), "gpu": {**gpu, **more}}
    return inner.derive(reading(0, compositor=work), after, [tick(0)], "", "amdgpu")


def test_memory_and_graphics_memory_are_sums_in_mib():
    values, _, _ = holding()
    assert (values["memory_mib"], values["graphics_mib"]) == (107.5, 33)


def test_memory_is_told_by_process_name():
    _, _, detail = holding()
    assert detail["memory"] == {"processes": {"comp": 100, "helper": 6, "bus": 1.5}, "left_out": [], "swap_untold": 0}


def test_graphics_memory_tells_its_regions_and_the_spellings_it_came_from():
    _, _, detail = holding()
    assert detail["graphics"] == {"processes": {"comp": 31, "helper": 2}, "left_out": [], "clients": 2,
                                  "from": ["drm-resident", "drm-total"], "regions": {"vram": 32, "gtt": 1}}


def test_what_memory_leaves_out_is_named():
    _, _, detail = holding(hidden={6: "bus, which is marked undumpable"}, gone=[7, 99])
    assert detail["memory"]["left_out"] == detail["graphics"]["left_out"] == [
        "bus, which is marked undumpable", "helper, which had ended", "process 99, which had ended"]


def test_graphics_memory_of_helpers_alone_says_so():
    helpers = {("card", "2"): {"pid": 7, "regions": {"vram": 1 << 20}, "from": "resident"}}
    after = reading(10)
    _, _, detail = inner.derive(reading(0), {**after, "gpu": {**after["gpu"], "memory": helpers}}, [tick(0)], "", "x")
    assert detail["graphics"]["left_out"] == ["the compositor's own process, of which the GPU driver reports none"]
    hidden = {**after["gpu"], "memory": helpers, "hidden": {5: "comp, which is marked undumpable"}}
    _, _, detail = inner.derive(reading(0), {**after, "gpu": hidden}, [tick(0)], "", "x")
    assert detail["graphics"]["left_out"] == ["comp, which is marked undumpable"]


def test_a_hidden_compositor_leaves_both_without_a_number():
    values, reasons, _ = holding(hidden={5: "comp, which is marked undumpable"})
    assert (values["memory_mib"], values["graphics_mib"], reasons["memory_mib"], reasons["graphics_mib"]) == (
        None, None, "the kernel hides the memory of comp, which is marked undumpable",
        "the kernel hides the GPU descriptors of comp, which is marked undumpable")


def test_the_console_has_no_memory_number():
    nobody = {"compositor": None, "gpu": None, "memory": None}
    values, reasons, _ = inner.derive(reading(0, **nobody), reading(10, **nobody), [tick(0)], "", "amdgpu")
    assert [(values[name], reasons[name]) for name in table.MEMORY] == [(None, "no compositor")] * 2


def test_interrupts_that_are_not_there_name_the_driver():
    _, reasons, _ = inner.derive(reading(0, interrupts=None), reading(10), [tick(0)], "", "virtio-pci")
    assert reasons["gpu_interrupts_s"] == "no interrupt named virtio-pci in /proc/interrupts"


def test_the_panel_is_held_against_the_first_one():
    light = {"brightness": 200, "actual_brightness": 200, "max_brightness": 400, "panel_power_savings": 0}

    def found(**more):
        return inner.disturbances({"outside_pct": None}, [tick(0, **{**light, **more}), tick(5, **{**light, **more})],
                                  light)

    assert found() == found(brightness=204, actual_brightness=196) == found(brightness=None) == []
    assert "the brightness was 400, not 200" in found(brightness=400)[0]
    assert "the light was 120" in found(actual_brightness=120)[0]
    assert "dimming was 1, not 0" in found(panel_power_savings=1)[0]
    assert "the charger changed" in inner.disturbances(
        {"outside_pct": None}, [tick(0), tick(5, online=True)], None)


def test_the_displays_own_rate_is_the_one_nearest_to_60():
    def mode(refresh, width=1920):
        return {"width": width, "height": 1080, "refresh": refresh}

    assert inner.exact_refresh([mode(144), mode(59.94), mode(60.01), mode(60, 1280)]) == 60.01
    assert inner.exact_refresh([]) is None
    with pytest.raises(inner.Broken, match="only 1920x1080 at 144 Hz, 1920x1080 at 59.4 Hz"):
        inner.exact_refresh([mode(144), mode(59.4)])


@pytest.fixture
def stage(tmp_path, monkeypatch):
    """A payload with a fake compositor and fake clients, and a session that
    holds what was started from this test and nothing else."""
    if not shutil.which("dbus-run-session"):
        pytest.skip("no dbus-run-session")
    mark = uuid.uuid4().hex
    for folder in ("payload/bin", "payload/benchlib", "programs", "run"):
        (tmp_path / folder).mkdir(parents=True)
    payload = tmp_path / "payload"
    (payload / "probe.py").symlink_to(BENCH / "probe.py")
    (payload / "video.webm").touch()

    def put(path, program, fake):
        path.write_text(f"#!/bin/sh\nexport FAKE={fake}\nexec {sys.executable} {program} \"$@\"\n")
        path.chmod(0o755)

    def program(entry, fake=""):
        put(payload / "bin" / entry, BENCH / "tests/fake_compositor.py", fake)

    def client(fake="", names=("foot", "mpv")):
        for name in names:
            (tmp_path / f"programs/{name}.d").mkdir(exist_ok=True)
            target = tmp_path / f"programs/{name}.d/{name}"
            target.unlink(missing_ok=True)
            target.symlink_to(BENCH / "tests/fake_clients.py")
            put(tmp_path / "programs" / name, target, fake)

    def pids():
        found = set()
        for pid in filter(str.isdigit, os.listdir("/proc")):
            try:
                if f"XDG_SESSION_ID={mark}".encode() in Path("/proc", pid, "environ").read_bytes():
                    found.add(int(pid))
            except OSError:
                pass
        return found

    monkeypatch.setattr(compositor, "HOME", payload)
    monkeypatch.setattr(compositor, "START_LIMIT", 4)
    monkeypatch.setattr(clients, "MAP_LIMIT", 2)
    # A fake answers at once; only a stalled machine makes it late.
    monkeypatch.setattr(clients, "ANSWER_LIMIT", 10)
    monkeypatch.setattr(inner, "MODE_LIMIT", 0.5)
    monkeypatch.setattr(inner, "TICK", 0.2)
    monkeypatch.setattr(inner, "open_display", lambda card: (None, "no display in a test"))
    monkeypatch.setattr(inner, "REST", (inner.Step("empty", 0.1, 0.3, 1), inner.Step("terminals-clock", 0.1, 0.3, 1)))
    monkeypatch.setattr(inner, "CONSOLE", (inner.Step("empty", 0.1, 0.3),))
    monkeypatch.setattr(inner.Round, "cool", lambda self: None)
    monkeypatch.setattr(counters, "outside", lambda *_: {"pct": stage.outside, "watcher_pct": 0.1, "top": {}})
    monkeypatch.setenv("XDG_SESSION_ID", mark)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "run"))
    monkeypatch.setenv("PATH", f"{tmp_path / 'programs'}:{os.environ['PATH']}")
    client()

    class Stage:
        pass

    stage = Stage()
    stage.outside = 0
    stage.program, stage.client, stage.pids = program, client, pids
    stage.payload, stage.run_dir = payload, tmp_path / "run"
    stage.session = compositor.Session(pids)

    def go(**plan):
        this = stage.round = inner.Round({**PLAN, **plan}, payload, stage.session, "")
        this.run()
        lines = [json.loads(line) for line in (payload / "results.jsonl").read_text().splitlines()]
        return lines[0], lines[1:]

    stage.go = go
    yield stage
    assert stage.session.sweep()


def test_a_round_from_end_to_end(stage):
    for entry in ("driftwm", "driftwm-again"):
        stage.program(entry)
    header, lines = stage.go(entries=["driftwm", "driftwm-again", "driftwm-tip", "console"])
    assert header["entries"]["driftwm"]["version"].startswith("fake 1.0 (")
    assert header["scenes"] == ["empty", "terminals-clock"]
    assert header["skipped"] == {"driftwm-tip": "no bin/driftwm-tip"}
    assert header["background_stopped"] is None
    assert [line["kind"] for line in lines] == ["sample"] * 6, lines
    assert {(line["entry"], line["scene"]) for line in lines} == {
        ("console", "empty"), *((entry, scene) for entry in ("driftwm", "driftwm-again")
                                for scene in ("empty", "terminals-clock"))}
    for line in lines:
        assert set(line["reasons"]) == {name for name, value in line["values"].items() if value is None}
        if line["entry"] != "console":
            assert line["values"]["cpu_pct"] is not None
            assert line["values"]["memory_mib"] > 1
        if line["scene"] == "terminals-clock":
            assert len(line["clients"]) == 4
            assert line["clients"]["bench-clock"]["width"] == 800
    assert os.listdir(stage.run_dir) == []
    assert stage.pids() == set()


def test_the_header_tells_what_the_run_left_out_and_whether_it_stopped_the_background_work(stage):
    stage.program("driftwm")
    header, lines = stage.go(entries=["driftwm", "driftwm-tip"], left_out={"niri": "failed in the rehearsal: x"},
                             background_stopped=True)
    assert header["skipped"] == {"niri": "failed in the rehearsal: x", "driftwm-tip": "no bin/driftwm-tip"}
    assert header["background_stopped"] is True
    assert {line["entry"] for line in lines} == {"driftwm"}


def test_the_video_and_the_square_tell_what_they_did(stage, monkeypatch):
    stage.program("driftwm")
    monkeypatch.setattr(inner, "REST", (inner.Step("video-fullscreen", 0.2, 0.6), inner.Step("square-60", 0.2, 1)))
    _, (video, square) = stage.go(entries=["driftwm"])
    assert video["clients"]["bench-video"]["hwdec"] == "vaapi"
    assert video["clients"]["bench-video"]["fullscreen"] is True
    assert video["marks"] == []
    assert square["clients"]["bench-square"]["size"] == [640, 360]


@pytest.mark.parametrize("fake, reason", [
    ("die", "it ended by itself"),
    ("deaf", "no answer on a Wayland socket"),
    ("bad-config", "the config check found something: Config broken"),
    ("small", "wanted one output"),
    ("bad-shader", "its log says: Failed to compile shader: a word it does not know, using default"),
    ("unread-shader", "its log says: Failed to read shader dots.glsl: No such file, using default"),
])
def test_a_compositor_that_does_not_come_up_fails_its_visit_only(stage, monkeypatch, fake, reason):
    monkeypatch.setattr(inner, "REST", (inner.Step("empty", 0.1, 0.2),))
    stage.program("driftwm", fake)
    stage.program("driftwm-again")
    _, lines = stage.go(entries=["driftwm", "driftwm-again"])
    failed = [line for line in lines if line["kind"] == "failure"]
    assert len(failed) == 1 and failed[0]["entry"] == "driftwm" and failed[0]["scene"] is None
    assert reason in failed[0]["reason"]
    if fake != "bad-config":
        assert "fake compositor starts" in failed[0]["log"]
    assert not [line for line in lines if line["kind"] == "note"]
    assert sum(line["kind"] == "sample" and line["entry"] == "driftwm-again" for line in lines) == 1


@pytest.fixture
def busy(stage, monkeypatch):
    """driftwm at a GPU that is busy at the first `starts`: its results."""
    about = compositor.describe("driftwm")
    monkeypatch.setattr(compositor, "describe", lambda name: {**about, "logs": ["@RUNTIME@/fake.log"]})
    monkeypatch.setattr(inner, "BUSY_WAIT", 0)
    monkeypatch.setattr(inner, "REST", (inner.Step("empty", 0.1, 0.3),))

    def go(starts):
        stage.program("driftwm", f"busy-{starts}")
        return stage.go(entries=["driftwm"])[1]
    return go


def test_a_compositor_that_finds_the_gpu_busy_gets_another_try(stage, busy):
    """Its log is in the runtime directory, which each stop empties."""
    note, sample = busy(2)
    assert (note["kind"], note["entry"], note["text"]) == ("note", "driftwm", "the GPU was busy, it started at try 3")
    assert [one["try"] for one in note["busy"]] == [1, 2]
    assert sample["kind"] == "sample"
    assert os.listdir(stage.run_dir) == [] and stage.pids() == set()


def test_a_gpu_that_stays_busy_fails_the_visit(stage, busy):
    note, failed = busy(9)
    assert note["text"] == "the GPU was busy, and try 4 failed too"
    assert [one["try"] for one in note["busy"]] == [1, 2, 3, 4]
    assert failed["kind"] == "failure" and "it ended by itself" in failed["reason"]
    assert "Device or resource busy" in failed["log"]
    assert (stage.run_dir.parent / "starts").read_text() == "xxxx"


def test_another_failure_after_a_busy_gpu_ends_the_visit_at_once(stage, busy):
    note, failed = busy("1-die")
    assert note["text"] == "the GPU was busy, and try 2 failed too"
    (evidence,) = note["busy"]
    assert evidence["try"] == 1 and "it ended by itself" in evidence["reason"]
    assert evidence["log"].startswith("ERROR can't open card1: Device or resource busy (os error 16)...")
    assert len(evidence["log"]) < 400
    assert failed["kind"] == "failure" and "busy" not in failed["log"]
    assert (stage.run_dir.parent / "starts").read_text() == "xx"


def test_a_compositor_that_hangs_is_not_one_that_rests(stage, monkeypatch):
    """Alive, with its threads asleep: 0 % of a core."""
    monkeypatch.setattr(inner, "ANSWER_LIMIT", 0.5)
    monkeypatch.setattr(inner, "REST", (inner.Step("empty", 0.1, 0.3),))
    stage.program("driftwm", "hang-later")
    _, (failed,) = stage.go(entries=["driftwm"])
    assert (failed["kind"], failed["scene"]) == ("failure", "empty")
    assert "did not answer on its Wayland socket" in failed["reason"]


def test_a_client_that_never_maps_fails_its_scene_only(stage, monkeypatch):
    monkeypatch.setattr(clients, "MAP_LIMIT", 1)
    stage.program("driftwm")
    stage.client("never-map")
    monkeypatch.setattr(inner, "REST", (inner.Step("terminals", 0.2, 0.4), inner.Step("video", 0.2, 0.4),
                                        inner.Step("empty", 0.2, 0.4)))
    _, lines = stage.go(entries=["driftwm"])
    assert [(line["kind"], line["scene"]) for line in lines] == [
        ("failure", "terminals"), ("failure", "video"), ("sample", "empty")]
    assert "did not show a window" in lines[0]["reason"]


def test_a_compositor_that_dies_in_a_scene_ends_its_visit(stage, monkeypatch):
    stage.program("driftwm", "die-later")
    monkeypatch.setattr(inner, "REST", (inner.Step("square-still", 0.1, 0.4), inner.Step("square-60", 0.1, 9),
                                        inner.Step("empty", 0.1, 9)))
    _, lines = stage.go(entries=["driftwm"])
    assert [line["kind"] for line in lines] == ["sample", "failure"]
    assert "with 3" in lines[1]["reason"] and lines[1]["scene"] == "square-60"


@pytest.mark.parametrize("fake, reason", [
    ("small", "bench-video is 1276x693, not 1280x720"),
    ("mute", "says None to being fullscreen"),
])
def test_a_video_that_is_not_the_scene_fails_it(stage, monkeypatch, fake, reason):
    stage.program("driftwm")
    stage.client(fake)
    monkeypatch.setattr(inner, "REST", (inner.Step("video", 0.1, 0.3), inner.Step("video-fullscreen", 0.1, 0.3)))
    _, lines = stage.go(entries=["driftwm"])
    assert [line["kind"] for line in lines] == ["failure", "failure"]
    assert reason in lines[0]["reason"]


def test_the_video_beside_a_terminal_tells_of_both(stage, monkeypatch):
    stage.program("driftwm")
    monkeypatch.setattr(inner, "REST", (inner.Step("video-beside", 0.1, 0.3),))
    _, (sample,) = stage.go(entries=["driftwm"])
    video, terminal = sample["clients"]["bench-video"], sample["clients"]["bench-beside"]
    assert (video["width"], video["height"], video["fullscreen"]) == (1280, 720, False)
    assert (terminal["width"], terminal["height"]) == (300, 450)
    assert sample["marks"] == []


@pytest.mark.parametrize("program, fake, reason", [
    ("foot", "never-map", "bench-beside did not show a window"),
    ("mpv", "never-map", "bench-video did not show a window"),
    ("foot", "small", "bench-beside is 276x450, not 300x450"),
    ("foot", "shrinks", "bench-beside changed size after it was shown, from 300x450 to 300x437"),
    ("mpv", "small", "bench-video is 1276x693, not 1280x720")])
def test_the_video_beside_a_terminal_needs_both(stage, monkeypatch, program, fake, reason):
    stage.program("driftwm")
    stage.client(fake, [program])
    monkeypatch.setattr(inner, "REST", (inner.Step("video-beside", 0.1, 0.3),))
    _, (failed,) = stage.go(entries=["driftwm"])
    assert failed["kind"] == "failure" and reason in failed["reason"]


def test_the_terminal_beside_the_video_comes_once_the_video_is_shown(stage, monkeypatch):
    """GNOME opens each window in the middle: the video would hide a terminal
    that was there first."""
    seen = []

    def noted(kind, name):
        original = getattr(kind, name)

        def run(self, *args, **kwargs):
            seen.append((kind.__name__, name))
            result = original(self, *args, **kwargs)
            seen.append((kind.__name__, name, "done"))
            return result

        monkeypatch.setattr(kind, name, run)

    noted(clients.Video, "wait_shown")
    noted(clients.Terminal, "__init__")
    stage.program("driftwm")
    monkeypatch.setattr(inner, "REST", (inner.Step("video-beside", 0.1, 0.3),))
    _, (sample,) = stage.go(entries=["driftwm"])
    assert sample["kind"] == "sample"
    assert seen.index(("Video", "wait_shown", "done")) < seen.index(("Terminal", "__init__"))


@pytest.fixture
def with_x11(stage, monkeypatch):
    """driftwm with an Xwayland, started as usual and to do without it: the
    lines of the results."""
    def go():
        stage.program("driftwm", "x11")
        monkeypatch.setattr(inner, "schedule", lambda plan: [
            inner.Visit("driftwm", inner.REST[:1], purpose) for purpose in ("measure", "no-x11")])
        return stage.go(entries=["driftwm"])[1]
    return go


def test_the_start_without_x11_gives_memory_alone(stage, with_x11):
    stage.outside = 5
    usual, again, without = with_x11()
    assert usual["purpose"] == again["purpose"] == "measure" and without["purpose"] == "no-x11"
    assert "Xwayland" in usual["detail"]["memory"]["processes"]
    assert without["detail"]["memory"]["processes"] and "Xwayland" not in without["detail"]["memory"]["processes"]
    assert set(without["values"]) == {"memory_mib", "graphics_mib"} and without["values"]["memory_mib"] > 1


def test_a_start_without_x11_that_has_it_all_the_same_fails(stage, with_x11, monkeypatch):
    about = compositor.describe("driftwm")
    monkeypatch.setattr(compositor, "describe", lambda name: {**about, "without_x11": {}})
    usual, failed = with_x11()
    assert usual["kind"] == "sample"
    assert (failed["kind"], failed["purpose"]) == ("failure", "no-x11")
    assert failed["reason"] == "X11 is off in its config, but Xwayland ran"


def test_a_square_that_does_not_fill_the_screen_fails_the_scene(stage, monkeypatch):
    stage.program("driftwm", "windowed")
    monkeypatch.setattr(inner, "REST", (inner.Step("white", 0.1, 0.3), inner.Step("square-still", 0.1, 0.3)))
    _, lines = stage.go(entries=["driftwm"])
    assert [line["kind"] for line in lines] == ["failure", "sample"]
    assert "bench-square is 640x360, not 1920x1080" in lines[0]["reason"]


@pytest.mark.parametrize("fake, size", [("small", "776x450"), ("short", "800x437")])
def test_terminals_of_another_size_fail_the_scene_or_are_marked(stage, monkeypatch, fake, size):
    """Marked where the compositor can't be told a size. A window short of a
    row still has the grid of the right one."""
    stage.program("driftwm")
    stage.client(fake)
    monkeypatch.setattr(inner, "REST", (inner.Step("terminals", 0.1, 0.3),))
    _, (failed,) = stage.go(entries=["driftwm"])
    assert f"bench-term-1 is {size}, not 800x450" in failed["reason"]
    about = compositor.describe("driftwm")
    monkeypatch.setattr(compositor, "describe", lambda name: {**about, "sizes_windows": False})
    _, (sample,) = stage.go(entries=["driftwm"])
    assert sample["marks"][0] == [None, f"bench-term-1 is {size}, not 800x450"]


def test_terminals_are_asked_their_size_only_where_nothing_is_counted(stage, monkeypatch):
    """foot draws after each question: they come after each attempt's counts,
    and each attempt and scene after that settles first."""
    spans = {"read": [], "frames": []}

    def timed(name):
        original = getattr(inner.Round, name)

        def run(*args, **kwargs):
            start = time.time()
            try:
                return original(*args, **kwargs)
            finally:
                spans[name].append((start, time.time()))

        monkeypatch.setattr(inner.Round, name, run)

    timed("read")
    timed("frames")
    stage.program("driftwm")
    stage.outside = 5
    # Longer than writing a sample on a busy disk, which comes between two
    # attempts too.
    settle = 1.5
    monkeypatch.setattr(inner, "REST", (inner.Step("terminals", settle, 0.3), inner.Step("empty", settle, 0.3)))
    _, samples = stage.go(entries=["driftwm"])
    asked = sorted(float(line) for line in (stage.payload.parent / "programs/foot.d/questions").read_text().split())
    reads, frames = spans["read"], spans["frames"]
    assert [sample["attempt"] for sample in samples] == [1, 2, 1, 2]
    assert stage.round.repeats == 2
    assert len(asked) == 9
    assert asked[2] <= reads[0][0] - settle
    for attempt in (0, 1):
        after = asked[3 + 3 * attempt:6 + 3 * attempt]
        assert max(reads[2 * attempt + 1][1], frames[attempt][1]) <= after[0]
        assert after[-1] <= reads[2 * attempt + 2][0] - settle
    assert samples[1]["clients"]["bench-term-1"] == {"columns": 100, "rows": 23, "width": 800, "height": 450}


def test_a_terminal_made_shorter_than_a_row_after_it_was_shown_fails_the_scene(stage, monkeypatch):
    """It keeps its grid."""
    stage.program("driftwm")
    stage.client("shrinks")
    monkeypatch.setattr(inner, "REST", (inner.Step("terminals", 0.1, 0.3),))
    _, (failed,) = stage.go(entries=["driftwm"])
    assert "bench-term-1 changed size after it was shown, from 800x450 to 800x437" in failed["reason"]


@pytest.mark.parametrize("fake, why", [("silent", "no answer within 3 s"),
                                       ("garbled", "an answer that is no size: b'\\x1b[4;450t'")])
def test_a_terminal_that_gives_no_size_after_the_counts_says_why(stage, monkeypatch, fake, why):
    stage.program("driftwm")
    stage.client(fake)
    if fake == "silent":
        monkeypatch.setattr(clients, "ANSWER_LIMIT", 3)
    monkeypatch.setattr(inner, "REST", (inner.Step("terminals", 0.1, 0.3),))
    _, (failed,) = stage.go(entries=["driftwm"])
    assert f"bench-term-1 gave no size when asked again: {why}" in failed["reason"]
    assert not failed["every_attempt"]


def rendered(stage, repeats):
    """The table of the stage's round, ended as main() ends it, and the cells
    of driftwm's row."""
    path = stage.payload / "results.jsonl"
    with open(path, "a") as results:
        results.write(json.dumps({"kind": "end", "ok": True, "repeats": repeats}) + "\n")
    text = table.render([path])
    row = next(cells for cells in (line.split("|") for line in text.splitlines())
               if len(cells) > 2 and cells[1].split()[:1] == ["driftwm"])
    return text, [cell.strip() for cell in row[2:-1]]


def test_an_attempt_is_written_only_once_its_size_was_asked_again(stage, monkeypatch):
    stage.program("driftwm")
    stage.client("shrinks")
    stage.outside = 5
    monkeypatch.setattr(inner, "REST", (inner.Step("terminals", 0.1, 0.3),))
    _, (failed,) = stage.go(entries=["driftwm"])
    assert failed["kind"] == "failure" and failed["every_attempt"]


def test_a_repeat_counts_once_its_window_has_begun(stage, monkeypatch):
    """Here the first attempt's size check ends the scene before it."""
    stage.program("driftwm")
    stage.client("shrinks")
    stage.outside = 5
    monkeypatch.setattr(inner, "REST", (inner.Step("terminals", 0.1, 0.3),))
    stage.go(entries=["driftwm"])
    assert stage.round.repeats == 0


def test_a_wrong_size_is_told_before_a_size_that_is_not_known(stage, monkeypatch):
    """bench-term-1 gives none, and is asked first."""
    stage.program("driftwm")
    stage.client("mixed")
    monkeypatch.setattr(clients, "ANSWER_LIMIT", 3)
    monkeypatch.setattr(inner, "REST", (inner.Step("terminals", 0.1, 0.3),))
    _, (failed,) = stage.go(entries=["driftwm"])
    assert failed["reason"] == "bench-term-2 changed size after it was shown, from 800x450 to 800x437"
    assert failed["every_attempt"]


def test_a_size_that_changes_on_the_second_attempt_keeps_nothing_of_the_first(stage, monkeypatch):
    """The scene did not keep its picture: neither attempt counts."""
    stage.program("driftwm")
    stage.client("shrinks-later")
    stage.outside = 5
    monkeypatch.setattr(inner, "REST", (inner.Step("terminals", 0.1, 0.3),))
    _, (first, _) = stage.go(entries=["driftwm"])
    assert first["attempt"] == 1
    text, cells = rendered(stage, 1)
    assert cells == ["failed [1]"]
    assert "[1] driftwm: bench-term-1 changed size after it was shown, from 800x450 to 800x437" in text
    assert "another try" not in text


def test_a_size_that_cannot_be_read_on_the_second_attempt_keeps_the_first(stage, monkeypatch):
    """The first passed its own check: the second fails like any other."""
    stage.program("driftwm")
    stage.client("silent-later")
    stage.outside = 5
    monkeypatch.setattr(clients, "ANSWER_LIMIT", 3)
    monkeypatch.setattr(inner, "REST", (inner.Step("terminals", 0.1, 0.3),))
    _, (first, failed) = stage.go(entries=["driftwm"])
    assert first["attempt"] == 1 and not failed["every_attempt"]
    text, cells = rendered(stage, 1)
    assert re.fullmatch(r"[\d.]+", cells[0])
    assert "another try failed: bench-term-1 gave no size when asked again: no answer within 3 s" in text


@pytest.mark.parametrize("during", ["read", "frames"])
def test_a_terminal_that_ends_is_told_as_ended(stage, monkeypatch, during):
    """Not as a terminal of no size, whether it ended while the window was
    counted or while its pictures were."""

    def cmdline(pid):
        try:
            return Path(f"/proc/{pid}/cmdline").read_bytes()
        except OSError:
            return b""

    def end_one():
        pid = next(pid for pid in stage.pids() if b"--app-id=bench-term-1" in cmdline(pid))
        os.kill(pid, signal.SIGKILL)
        while Path(f"/proc/{pid}/stat").read_text().rpartition(") ")[2][0] != "Z":
            time.sleep(0.01)

    original = getattr(inner.Round, during)

    def run(self, *args, **kwargs):
        if during == "frames" or kwargs.get("last"):
            end_one()
        return original(self, *args, **kwargs)

    monkeypatch.setattr(inner.Round, during, run)
    stage.program("driftwm")
    monkeypatch.setattr(inner, "REST", (inner.Step("terminals", 0.1, 0.3),))
    _, (failed,) = stage.go(entries=["driftwm"])
    assert "bench-term-1 ended by itself, with -9" in failed["reason"]
    assert not failed["every_attempt"]


def test_a_terminal_that_changes_size_after_it_was_shown_fails_the_scene(stage, monkeypatch):
    stage.program("driftwm")
    stage.client("resized")
    monkeypatch.setattr(inner, "REST", (inner.Step("terminals", 0.1, 0.3),))
    _, (failed,) = stage.go(entries=["driftwm"])
    assert ("bench-term-1 changed size after it was shown, from 100x23 cells in 800x437 px "
            "to 100x24 cells in 800x456 px") in failed["reason"]


def test_decoding_by_the_cpu_is_a_mark_and_no_failure(stage, monkeypatch):
    stage.program("driftwm")
    stage.client("software")
    monkeypatch.setattr(inner, "REST", (inner.Step("video", 0.1, 0.3),))
    _, (sample,) = stage.go(entries=["driftwm"])
    assert sample["marks"] == [[None, "the video was decoded by the CPU"]]


def test_pictures_the_player_dropped_are_marked(stage, monkeypatch):
    """A third of them, less those between a tick and the count's next start."""
    stage.program("driftwm")
    stage.client("slow")
    monkeypatch.setattr(inner, "REST", (inner.Step("video", 0.1, 2),))
    _, (sample,) = stage.go(entries=["driftwm"])
    (where, text), = sample["marks"]
    assert where is None
    assert 20 < float(re.search(r"dropped ([\d.]+) % of the video", text).group(1)) < 35


class Display:
    """What drm.Display tells of the screen."""

    def __init__(self, mode=(1920, 1080, 59.94), modes=((1920, 1080, 59.94),), rate=0):
        self.mode, self.all, self.rate = mode and self.named(*mode), [self.named(*one) for one in modes], rate

    @staticmethod
    def named(width, height, refresh):
        return {"width": width, "height": height, "refresh": refresh}

    def modes(self, connector):
        return self.all

    def lit(self):
        return (1, self.mode) if self.mode else (None, None)

    def frames(self, seconds):
        return self.rate, None


@pytest.fixture
def screen(stage, monkeypatch):
    """The stage with a display to look at."""
    stage.program("driftwm")
    monkeypatch.setattr(inner, "REST", (inner.Step("empty", 0.1, 0.1, 1),))
    monkeypatch.setattr(counters, "connector_id", lambda card, connector: 77)

    def put(**about):
        monkeypatch.setattr(inner, "open_display", lambda card: (Display(**about), None))
    return put


@pytest.mark.parametrize("mode, reason", [
    (None, "the display was off"),
    ((1920, 1080, 144), "the display was at 1920x1080 at 144 Hz"),
    ((1280, 720, 60), "the display was at 1280x720 at 60 Hz"),
])
def test_a_scene_in_another_mode_fails(stage, screen, mode, reason):
    screen(mode=mode)
    _, lines = stage.go(entries=["driftwm"])
    assert [(line["kind"], line["reason"]) for line in lines] == [("failure", reason)]


def test_the_console_may_have_another_mode_but_says_so(stage, screen, monkeypatch):
    screen(mode=(1920, 1200, 60))
    number = counters.number
    monkeypatch.setattr(counters, "number", lambda path: 600 if str(path).endswith("/consoleblank") else number(path))
    header, lines = stage.go(entries=["driftwm", "console"])
    console = [line for line in lines if line["entry"] == "console"]
    assert [line["kind"] for line in console] == ["sample"] * 2
    assert header["console_blank_s"] == 600
    texts = [text for _, text in console[0]["marks"]]
    assert "the console ran at 1920x1200 at 60 Hz" in texts
    assert any("dark after 600 s" in text for text in texts)


def test_a_display_without_the_mode_ends_the_round_at_once(stage, screen):
    screen(modes=((2560, 1440, 165), (1920, 1080, 120)))
    with pytest.raises(inner.Broken, match="only 2560x1440 at 165 Hz, 1920x1080 at 120 Hz"):
        stage.go(entries=["driftwm"])


def test_a_config_gets_the_displays_exact_rate(stage, tmp_path):
    def config(refresh):
        running = compositor.Compositor("niri", tmp_path / "visit", stage.session, "eDP-1", refresh)
        running.prepare()
        return (tmp_path / "visit/home/.config/niri/config.kdl").read_text()

    text = config(59.94)
    assert 'output "eDP-1"' in text and 'mode "1920x1080@59.940"' in text
    with pytest.raises(compositor.Failed, match="exact refresh rate"):
        config(None)


@pytest.mark.parametrize("config", ["driftwm/config.toml", "sway/config", "niri/config.kdl", "hyprland/hyprland.lua",
                                    "umbriel/config.toml"])
def test_every_config_names_the_rate(config):
    """Left to themselves some take the fastest mode of that size."""
    assert re.search("1920x1080@(60|@REFRESH@)", (compositor.CONFIGS / config).read_text())


def test_sway_leaves_the_size_to_the_windows():
    """Its `resize set` sizes the frame, border and title bar included, which
    leaves a window with a title bar smaller than asked."""
    rules = [line for line in (compositor.CONFIGS / "sway/config").read_text().splitlines() if "for_window" in line]
    assert len(rules) == 7 and not any("resize" in rule for rule in rules)


def centred(width, height, right, up):
    """driftwm's way of saying where a window is, as its left and top edge."""
    return clients.SCREEN[0] / 2 + right - width / 2, clients.SCREEN[1] / 2 - up - height / 2


def places(config, name):
    """((left, top), (width, height) or None where the window decides) of a
    window in a config."""
    text = (compositor.CONFIGS / config).read_text()
    if config == "driftwm/config.toml":
        rule = next(rule for rule in tomllib.loads(text)["window_rules"] if rule["app_id"] == name)
        return centred(*rule["size"], *rule["position"]), tuple(rule["size"])
    if config == "umbriel/config.toml":
        rule = next(rule for rule in tomllib.loads(text)["window_rule"] if rule["match"]["app_id"] == f"^{name}$")
        size, place = rule["default_floating_size_px"], rule["default_position"]
        return (place["x"], place["y"]), (size["width"], size["height"])
    pattern = {"sway/config": rf"{name}\$.* position ()()(\d+) (\d+)",
               "hyprland/hyprland.lua": rf'"{name}", (\d+), (\d+), (\d+), (\d+)',
               "niri/config.kdl": rf"{name}\$[^}}]*fixed (\d+); }}[^}}]*fixed (\d+); }}[^}}]*x=(\d+) y=(\d+)"}[config]
    width, height, left, top = re.search(pattern, text).groups()
    return (int(left), int(top)), (int(width), int(height)) if width else None


@pytest.mark.parametrize("config", ["driftwm/config.toml", "sway/config", "niri/config.kdl", "hyprland/hyprland.lua",
                                    "umbriel/config.toml"])
def test_the_terminal_beside_the_video_stands_free_at_the_same_place_everywhere(config):
    (left, top), size = places(config, "bench-beside")
    video, _ = places(config, "bench-video")
    assert video == (320, 180)
    assert ((left, top), size or (300, 450)) == ((10, 315), (300, 450))


def test_the_console_is_written_to_without_changing_its_blanking():
    """That setting is the whole machine's, and nothing would put it back."""
    ours, theirs = os.openpty()
    console = inner.Console()
    console.fd = theirs
    console.say("next: sway")
    written = os.read(ours, 1000).decode()
    os.close(ours)
    os.close(theirs)
    assert "next: sway" in written
    assert not re.search(r"\x1b\[(9|14);", written)


def test_pictures_that_do_not_fit_the_scene_are_marked(stage, screen, monkeypatch):
    monkeypatch.setattr(inner, "REST", (inner.Step("video", 0.1, 0.3, 15), inner.Step("empty", 0.1, 0.3, 15)))
    screen(rate=0)
    _, (video, empty) = stage.go(entries=["driftwm"])
    assert video["marks"] == [["frames_s", "0 new pictures a second, the scene makes 30"]]
    assert empty["marks"] == []
    screen(rate=29.4)
    _, (video, _) = stage.go(entries=["driftwm"])
    assert video["marks"] == []


def test_gpu_time_without_a_hidden_helper_says_so(stage, monkeypatch):
    stage.program("driftwm")
    spent = iter(range(0, 10**12, 10**8))
    monkeypatch.setattr(counters, "gpu", lambda pids, own: {
        "engines": {("card", "1", "gfx"): next(spent)}, "memory": {}, "clients": {("card", "1")}, "open": 1,
        "hidden": {7: "fusermount3, which runs as another user or group"}, "gone": [], "own": own})
    monkeypatch.setattr(inner, "REST", (inner.Step("empty", 0.1, 0.3),))
    _, (sample,) = stage.go(entries=["driftwm"])
    assert sample["values"]["gpu_pct"] > 0
    assert sample["marks"] == [["gpu_pct", "leaves out what the kernel hides: fusermount3, which runs as another "
                                           "user or group"]]


def test_each_attempt_has_its_own_memory_reading(stage, monkeypatch):
    stage.program("driftwm")
    stage.outside = 5
    reads = iter(range(1, 100))
    monkeypatch.setattr(counters, "memory", lambda pids, own: {
        "bytes": {own: next(reads) << 20}, "hidden": {}, "gone": [], "swap_untold": 0, "own": own})
    monkeypatch.setattr(inner, "REST", (inner.Step("empty", 0.1, 0.3),))
    _, samples = stage.go(entries=["driftwm"])
    assert [sample["values"]["memory_mib"] for sample in samples] == [1, 2]


def test_memory_that_is_not_all_says_so(stage, monkeypatch):
    stage.program("driftwm")
    monkeypatch.setattr(counters, "memory", lambda pids, own: {
        "bytes": {own: 1 << 20}, "hidden": {7: "keeper, which is marked undumpable"}, "gone": [],
        "swap_untold": 3 << 20, "own": own})
    monkeypatch.setattr(inner, "REST", (inner.Step("empty", 0.1, 0.3),))
    _, (sample,) = stage.go(entries=["driftwm"])
    assert sample["marks"] == [["memory_mib", "leaves out keeper, which is marked undumpable"],
                               ["memory_mib", "shared memory in swap may be missing: the kernel does not tell its "
                                              "part"]]


def test_the_start_for_what_is_hidden_gives_gpu_time_and_both_memories(stage, monkeypatch):
    stage.program("driftwm")
    monkeypatch.setattr(inner, "schedule", lambda plan: [inner.Visit("driftwm", inner.REST[:1], "gpu")])
    _, (sample,) = stage.go(entries=["driftwm"])
    assert set(sample["values"]) == {"gpu_pct", "memory_mib", "graphics_mib"}


def test_work_in_threads_that_come_and_go_is_counted(stage, monkeypatch):
    """4 ms of every 20 and a little: close to a fifth of a core."""
    stage.program("driftwm", "churn")
    monkeypatch.setattr(inner, "REST", (inner.Step("empty", 0.1, 1.5),))
    _, (sample,) = stage.go(entries=["driftwm"])
    assert sample["values"]["cpu_pct"] > 8
    assert sample["detail"]["cpu_from"] == "processes"
    assert sample["marks"][0][0] == "wakeups_s"


def test_a_disturbed_window_is_counted_again_four_times_a_round(stage, monkeypatch):
    stage.program("driftwm")
    stage.outside = 5
    monkeypatch.setattr(inner, "REST", (inner.Step("empty", 0, 0.05),) * 6)
    _, lines = stage.go(entries=["driftwm"])
    assert [line["attempt"] for line in lines] == [1, 2] * 4 + [1, 1]
    assert all(line["disturbed"] == ["other programs used 5.0 % of a core"] for line in lines)


@pytest.fixture
def panel(stage, monkeypatch):
    """A panel that is as bright as `look` says at that moment."""
    def put(look):
        monkeypatch.setattr(counters, "panel", lambda *_: {
            "brightness": look(), "actual_brightness": None, "max_brightness": 400, "panel_power_savings": None})
    return put


def test_a_window_is_not_repeated_for_a_panel_that_stays_changed(stage, panel, monkeypatch):
    stage.program("driftwm")
    panel(lambda: 400 if '"sample"' in (stage.payload / "results.jsonl").read_text() else 200)
    monkeypatch.setattr(inner, "REST", (inner.Step("empty", 0, 0.2),) * 2)
    _, (first, second) = stage.go(entries=["driftwm"])
    assert first["disturbed"] == []
    assert second["disturbed"] == ["the brightness was 400, not 200 as under the first compositor"]


def test_a_panel_that_changes_before_the_first_compositor_has_settled_is_the_one(stage, panel, monkeypatch):
    """A power profile for the battery dims a moment after the charger is out."""
    stage.program("driftwm")
    panel(lambda: 120 if any(stage.run_dir.glob("wayland-*")) else 200)
    monkeypatch.setattr(inner, "REST", (inner.Step("empty", 0, 0.2),) * 2)
    _, lines = stage.go(entries=["driftwm"])
    assert [line["disturbed"] for line in lines] == [[], []]


def test_two_builds_with_one_version_number_are_told_apart(stage):
    stage.program("driftwm")
    stage.program("driftwm-tip", "another")
    _, one = compositor.available("driftwm")
    _, other = compositor.available("driftwm-tip")
    assert one != other and one.startswith("fake 1.0") and other.startswith("fake 1.0")


def test_a_helper_that_left_its_parent_is_the_compositors_and_is_stopped(stage):
    stage.program("driftwm", "helper")
    running = compositor.Compositor("driftwm", stage.payload / "visit", stage.session, None)
    running.start(clients.outputs)
    terminal = clients.Terminal(running, "bench-term-1")
    terminal.wait_shown()
    commands = {pid: (counters.text(f"/proc/{pid}/cmdline") or "").replace("\0", " ") for pid in stage.pids()}
    helper = next(pid for pid, command in commands.items() if "sleep 300" in command and "sh" not in command)
    inside = next(pid for pid, command in commands.items() if command.startswith("sleep infinity"))
    ours, theirs = stage.session.split()
    assert {running.pid, running.process.pid, helper} <= ours
    assert {terminal.process.pid, inside} <= theirs
    assert not ours & theirs and os.getpid() not in ours | theirs
    assert running.stop() is None
    assert stage.pids() == set()


def test_a_mount_left_in_the_runtime_directory_is_unmounted_then_removed(stage, monkeypatch):
    """The document portal's FUSE mount outlives its server, which the sweep
    ends: a dead mount can only be unmounted."""
    stage.program("driftwm", "doc")
    log, tool = stage.run_dir.parent / "unmounted", stage.run_dir.parent / "programs/fusermount3"
    tool.write_text(f'#!/bin/sh\necho "$@" >>{log}\n')
    tool.chmod(0o755)
    monkeypatch.setattr(compositor, "mount_points", lambda: {str(stage.run_dir / "doc")})
    monkeypatch.setattr(inner, "REST", (inner.Step("empty", 0.1, 0.3),))
    _, lines = stage.go(entries=["driftwm"])
    assert [line["kind"] for line in lines] == ["sample"]
    assert log.read_text() == f"-uz {stage.run_dir / 'doc'}\n"
    assert os.listdir(stage.run_dir) == []


def test_what_cannot_be_cleaned_up_is_a_note_and_the_round_goes_on(stage, monkeypatch):
    stage.program("driftwm", "doc-locked")
    monkeypatch.setattr(inner, "REST", (inner.Step("empty", 0.1, 0.3),))
    try:
        _, lines = stage.go(entries=["driftwm", "console"])
    finally:
        (stage.run_dir / "doc/by-app").chmod(0o700)
    assert [line["kind"] for line in lines] == ["sample", "sample", "note", "sample"]
    assert f"{stage.run_dir / 'doc'} is left: [Errno 13] Permission denied" in lines[2]["text"]


def test_a_stop_with_a_limit_keeps_it_with_its_clean_up(stage, monkeypatch):
    stage.program("driftwm", "doc")
    (stage.run_dir.parent / "programs/fusermount3").write_text("#!/bin/sh\nexec sleep 30\n")
    (stage.run_dir.parent / "programs/fusermount3").chmod(0o755)
    monkeypatch.setattr(compositor, "mount_points", lambda: {str(stage.run_dir / "doc")})
    running = compositor.Compositor("driftwm", stage.payload / "visit", stage.session, None)
    running.start(clients.outputs)
    started = time.monotonic()
    said = running.stop(grace=0.5, limit=1.5)
    assert time.monotonic() - started < 2.5
    assert f"{stage.run_dir / 'doc'} is left: unmounting {stage.run_dir / 'doc'}: " in said


def test_a_mount_is_unmounted_even_when_the_sweep_used_up_the_limit(stage, monkeypatch):
    stage.program("driftwm", "doc")
    log, tool = stage.run_dir.parent / "unmounted", stage.run_dir.parent / "programs/fusermount3"
    tool.write_text(f'#!/bin/sh\necho "$@" >>{log}\n')
    tool.chmod(0o755)
    monkeypatch.setattr(compositor, "mount_points", lambda: {str(stage.run_dir / "doc")})
    sweep = stage.session.sweep

    def slow(limit=5):
        time.sleep(limit)
        return sweep(2)

    monkeypatch.setattr(stage.session, "sweep", slow)
    running = compositor.Compositor("driftwm", stage.payload / "visit", stage.session, None)
    running.start(clients.outputs)
    assert running.stop(grace=0.5, limit=1.5) is None
    assert log.read_text() == f"-uz {stage.run_dir / 'doc'}\n"
    assert os.listdir(stage.run_dir) == []


def test_a_compositor_that_ignores_sigterm_is_killed(stage):
    stage.program("driftwm", "ignore-term")
    running = compositor.Compositor("driftwm", stage.payload / "visit", stage.session, None)
    running.start(clients.outputs)
    started = time.monotonic()
    assert running.stop(grace=0.5) == "it ignored SIGTERM for 0.5 s"
    assert time.monotonic() - started < 3
    assert stage.pids() == set()
    assert os.listdir(stage.run_dir) == []


# main() as the unit runs it, but for the session: the one in here is marked
# by a variable.
MAIN = """
import errno, os, signal, sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from benchlib import compositor, counters, inner

def pids(scope):
    found = set()
    for pid in filter(str.isdigit, os.listdir("/proc")):
        try:
            if f"XDG_SESSION_ID={os.environ['XDG_SESSION_ID']}".encode() in Path("/proc", pid, "environ").read_bytes():
                found.add(int(pid))
        except OSError:
            pass
    return found

compositor.HOME = Path(sys.argv[2])
compositor.session_pids = pids
counters.own_cgroup = lambda: "user.slice/session-3.scope"
inner.open_display = lambda card: (None, "no display in a test")
inner.Round.cool = lambda self: None
options = sys.argv[3:]
if "charger" in options:
    inner.WARM_UP, inner.TICK = (inner.Step("empty", 0.1, 1),), 0.2
    counters.Sensors.tick = lambda self: {"online": True}
if "quick" in options:
    inner.REST = (inner.Step("empty", 0.1, 0.3),)
write, fsync = inner.Round.write, os.fsync

def written(self, kind, **fields):
    if kind == "end" and "full-disk" in options:
        raise OSError(errno.ENOSPC, "No space left on device")
    if kind == "end" and "signal-at-end" in options:
        os.kill(os.getpid(), signal.SIGTERM)
    return write(self, kind, **fields)

def synced(fd):
    with open(Path(sys.argv[2], "fsyncs"), "a") as times:
        times.write(f"{time.time()}\\n")
    fsync(fd)

def stop_breaks(self, grace=5, limit=None):
    raise RuntimeError("the stop broke")

inner.Round.write, os.fsync = written, synced
if "stop-fails" in options:
    compositor.Compositor.stop = stop_breaks
sys.exit(inner.main(sys.argv[2]))
"""


def start_main(stage, *options, **plan):
    (stage.payload / "plan.json").write_text(json.dumps({**PLAN, "short": True, **plan}))
    return subprocess.Popen([sys.executable, "-c", MAIN, str(BENCH), str(stage.payload), *options],
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def results(stage):
    return [json.loads(line) for line in (stage.payload / "results.jsonl").read_text().splitlines()]


def stop_in_a_visit(stage, *options):
    """Starts a round, stops it once its compositor is up: the exit status,
    the seconds that took, and the time the signal was sent."""
    round_ = start_main(stage, *options, entries=["driftwm"])
    deadline = time.monotonic() + WAIT
    while not any(stage.run_dir.glob("wayland-*")):
        assert time.monotonic() < deadline
        time.sleep(0.05)
    time.sleep(1)
    asked, sent = time.monotonic(), time.time()
    round_.send_signal(signal.SIGTERM)
    return round_.wait(WAIT), time.monotonic() - asked, sent


@pytest.mark.parametrize("fake", ["", "ignore-term"])
def test_a_stopped_round_is_down_before_the_unit_loses_patience(stage, fake):
    stage.program("driftwm", fake)
    status, took, sent = stop_in_a_visit(stage)
    assert status == 0 and took < 4
    lines = results(stage)
    kinds = [line["kind"] for line in lines]
    end = lines[kinds.index("end")]
    assert kinds.count("end") == 1
    assert end == {"kind": "end", "at": end["at"], "ok": False, "reason": f"stopped by signal {signal.SIGTERM.value}"}
    assert stage.pids() == set()
    after = lines[kinds.index("end") + 1:]
    if fake == "":
        assert after == []
        return
    # The end line comes first, and only flushed: what follows may be cut
    # short by SIGKILL, and an fsync on a busy disk would take the time.
    # Then what the stop left is told.
    told = float(re.search(r"SIGTERM at ([\d.]+)", (stage.payload / "visit/log").read_text()).group(1))
    fsyncs = [float(word) for word in (stage.payload / "fsyncs").read_text().split()]
    assert end["at"] < told + 1
    assert not [fsync for fsync in fsyncs if sent <= fsync <= told] and fsyncs[-1] > told
    assert after == [{"kind": "note", "at": after[0]["at"], "entry": "driftwm", "text": "it ignored SIGTERM for 0.5 s"}]


def test_a_stop_whose_end_line_cannot_be_written_still_stops_the_compositor(stage):
    stage.program("driftwm")
    status, _, _ = stop_in_a_visit(stage, "full-disk")
    assert status != 0
    assert stage.pids() == set()
    assert os.listdir(stage.run_dir) == []


def test_a_broken_compositor_stop_still_ends_everything(stage):
    stage.program("driftwm")
    status, _, sent = stop_in_a_visit(stage, "stop-fails")
    assert status != 0
    assert stage.pids() == set()
    # The end line is on the disk all the same.
    end = [line for line in results(stage) if line["kind"] == "end"]
    fsyncs = [float(word) for word in (stage.payload / "fsyncs").read_text().split()]
    assert end and fsyncs[-1] > sent


@pytest.mark.parametrize("how", ["done", "charger"])
def test_a_signal_while_the_round_ends_changes_nothing(stage, how):
    stage.program("driftwm")
    if how == "done":
        round_ = start_main(stage, "quick", "signal-at-end", entries=["driftwm"], short=False)
    else:
        round_ = start_main(stage, "charger", "signal-at-end", part="battery", entries=["driftwm"], short=False)
    assert round_.wait(WAIT) == 0
    end = results(stage)[-1]
    assert end["kind"] == "end" and end["ok"] == (how == "done")
    assert stage.pids() == set()


def test_the_charger_breaks_a_battery_round(stage):
    stage.program("driftwm")
    round_ = start_main(stage, "charger", part="battery", entries=["driftwm"], short=False)
    assert round_.wait(WAIT) == 0
    assert results(stage)[-1]["reason"] == "the charger came back"
    assert not any(line["kind"] == "sample" for line in results(stage))


def test_a_round_with_nothing_to_measure_does_not_pass(stage):
    round_ = start_main(stage, entries=["driftwm", "console"])
    assert round_.wait(WAIT) == 0
    assert "driftwm, no bin/driftwm" in results(stage)[-1]["reason"]


def test_an_answer_that_comes_late_is_not_taken_for_the_next(tmp_path):
    import socket
    ours, theirs = socket.socketpair()
    ipc = clients.Ipc.__new__(clients.Ipc)
    ipc.socket, ipc.number, ipc.buffer = ours, 0, b""
    assert ipc.ask("a", limit=0.05) is None
    theirs.sendall(b'{"request_id":1,"data":"late"}\n{"event":"idle","request_id":2}\nnot json')
    theirs.sendall(b'\n{"request_id":3,"data":"mine"}\n')
    assert ipc.ask("b", limit=0.2) is None
    assert ipc.ask("c", limit=0.2) == "mine"
    theirs.close()
    assert ipc.ask("d", limit=0.2) is None


def test_every_compositor_has_its_files_and_a_reason_for_each_change():
    for name in compositor.ENTRIES:
        about = compositor.describe(name)
        assert about["changes"]
        assert all(change["what"] and change["why"] for change in about["changes"])
        for source in [*about.get("files", {}).values(), *([about["ready"]] if "ready" in about else [])]:
            assert (compositor.CONFIGS / source).is_file()


def test_every_compositor_tells_of_its_black_background():
    for name in compositor.ENTRIES:
        assert sum("plain black background" in change["what"] for change in compositor.describe(name)["changes"]) == 1


@pytest.mark.parametrize("config, setting", [
    ("niri/config.kdl", r"^layout \{[^}]*^\s*background-color \"#000000\"$"),
    ("hyprland/hyprland.lua", r"^    misc = \{[^}]*^\s*disable_hyprland_logo = true,$"),
    ("hyprland/hyprland.lua", r"^    misc = \{[^}]*^\s*background_color = \"rgba\(000000ff\)\",$")])
def test_a_config_sets_the_black_background(config, setting):
    assert re.search(setting, (compositor.CONFIGS / config).read_text(), re.M)


def test_gnomes_settings_have_no_picture_and_a_black_colour():
    settings = configparser.ConfigParser()
    settings.read(compositor.CONFIGS / "gnome/keyfile")
    background = settings["org/gnome/desktop/background"]
    assert background["picture-options"] == "'none'" and background["primary-color"] == "'#000000'"


def test_driftwms_dot_grid_is_where_its_config_looks_for_it():
    """Without it driftwm draws its default, which is light."""
    background = tomllib.loads((compositor.CONFIGS / "driftwm/config.toml").read_text())["background"]
    assert background["type"] == "shader"
    grid = compositor.describe("driftwm")["files"][background["path"].removeprefix("~/")]
    assert "BG_COLOR = vec4(0.0, 0.0, 0.0, 1.0)" in (compositor.CONFIGS / grid).read_text()


@pytest.mark.parametrize("address", ["notify", "@bench-test-{}"])
def test_the_unit_hears_ready_at_once_and_only_from_a_session_the_round_runs(tmp_path, address):
    """Outside a login session of its own it has to refuse: between two
    visits it kills what appeared in its session."""
    import socket
    address = address.format(os.getpid()) if "@" in address else str(tmp_path / address)
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as listener:
        listener.bind("\0" + address[1:] if address.startswith("@") else address)
        listener.settimeout(5)
        (tmp_path / "plan.json").write_text("not a plan")
        done = subprocess.run([sys.executable, "-I", "-B", str(BENCH / "inner-main.py"), str(tmp_path)],
                              env={"PATH": "/usr/bin", "NOTIFY_SOCKET": address}, capture_output=True, timeout=10)
        assert listener.recv(100) == b"READY=1"
    assert done.returncode
    assert not (tmp_path / "results.jsonl").exists()
