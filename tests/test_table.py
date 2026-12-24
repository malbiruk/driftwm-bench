import json
import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from benchlib import compositor, table  # noqa: E402

MACHINE = {"model": "Some Laptop", "cpu": "Some CPU", "gpu": "Some GPU", "screen": "eDP-1 1920x1080",
           "kernel": "7.3", "mesa": "26.3.1", "power_profile": "balanced", "brightness_pct": 40,
           "battery_health_pct": None, "battery_cycles": 12}
NAMES = ["driftwm", "driftwm-again", "sway", "gnome", "console"]


def header(**more):
    entries = {name: {"version": f"{name} 1.0", "changes": [{"what": "a change", "why": "its reason"}], "note": None}
               for name in NAMES}
    entries["gnome"]["note"] = "runs as gnome-shell alone, which flatters it"
    return {"kind": "header", "part": "battery", "round": 1, "seed": 1, "short": False, "machine": MACHINE,
            "entries": entries, "skipped": {"umbriel": "no umbriel installed"}, "order": ["driftwm"],
            "scenes": ["empty"], "no_display": None, **more}


def sample(entry, scene="empty", attempt=1, purpose="measure", disturbed=(), marks=(), clients=None, ticks=(),
           processes=None, **values):
    every = {metric: None for metric, _, _ in table.METRICS} | {"unseen_pct": 0, "watcher_pct": None} | values
    return {"kind": "sample", "entry": entry, "scene": scene, "attempt": attempt, "purpose": purpose,
            "disturbed": list(disturbed), "marks": marks, "clients": clients or {}, "ticks": list(ticks),
            "detail": {"memory": {"processes": processes or {}}}, "values": every, "reasons": {name: f"no {name} here" for name, value in every.items() if value is None}}


def failure(entry, scene=None, reason="it ended by itself, with 1\nmore", purpose="measure"):
    return {"kind": "failure", "entry": entry, "purpose": purpose, "scene": scene, "reason": reason, "log": "x"}


END = {"kind": "end", "ok": True, "repeats": 2}


@pytest.fixture
def render(tmp_path):
    def go(*rounds):
        paths = []
        for number, lines in enumerate(rounds, 1):
            paths.append(tmp_path / f"round-{number}.jsonl")
            paths[-1].write_text("\n".join(line if isinstance(line, str) else json.dumps(line) for line in lines))
        return table.render(paths)
    return go


def rows(text, name):
    """The cells of an entry's row in every table, the marks beside its name
    first."""
    return [[cells[1].strip()[len(name):].strip(), *(cell.strip() for cell in cells[2:-1])]
            for cells in (line.split("|") for line in text.splitlines())
            if len(cells) > 2 and cells[1].split()[:1] == [name]]


def row(text, name):
    return rows(text, name)[0][1:]


def note(text, mark):
    """What a mark such as [2] stands for."""
    number = re.search(r"\[\d+\]", mark).group(0)
    return next(line for line in text.splitlines() if line.startswith(number))


def test_one_round_says_what_it_is_worth(render):
    text = render([header(), sample("driftwm", battery_w=4.0), sample("sway", battery_w=4.5), END])
    assert "One round, no spread: shows big waste only." in text
    assert "not comparable" not in text
    assert "Some Laptop" in text and "| Battery health, % | not known |" in text
    assert "umbriel**: left out, no umbriel installed" in text
    assert "which flatters it" in text
    assert "a change: its reason" in text


def test_a_cell_has_the_value_and_the_distance_to_driftwm(render):
    text = render([header(), sample("sway", battery_w=4.5, cpu_pct=1.2), sample("driftwm", battery_w=4.0, cpu_pct=1.5),
                   sample("driftwm-again", battery_w=3.95, cpu_pct=1.5), END])
    assert row(text, "driftwm") == ["4.00", "1.500"]
    assert row(text, "sway") == ["4.50 (+0.50)", "1.200 (-0.300)"]
    names = [line.split("|")[1].strip() for line in text.splitlines() if line.startswith("| ")]
    assert names.index("driftwm") < names.index("driftwm-again") < names.index("sway")


def test_an_unknown_value_is_never_a_zero(render):
    text = render([header(), sample("driftwm", gpu_pct=0.5), sample("sway"), END])
    cell, = row(text, "sway")
    assert cell.startswith("n/a")
    assert "no gpu_pct here" in note(text, cell)


def test_a_repeated_window_replaces_the_disturbed_one(render):
    text = render([header(), sample("driftwm", battery_w=9.0, disturbed=["other programs used 5.0 % of a core"]),
                   sample("driftwm", attempt=2, battery_w=4.0), END])
    assert row(text, "driftwm") == ["4.00"]
    assert "attempt 1: other programs used 5.0 % of a core" in text
    assert rows(text, "driftwm")[0][0] == ""
    assert re.search(r"disturbed them: 2 in \S+/round-1.jsonl \(battery\)\.", text)


def test_each_file_is_told_by_its_folder_and_part(tmp_path):
    """Every file of a run is its round 1."""
    paths = []
    for folder, lines in (("a-rest", [header(part="rest"), sample("driftwm", cpu_pct=1.0), {**END, "repeats": 1}]),
                          ("b-rest", [header(part="rest"), sample("driftwm", cpu_pct=1.0), END]),
                          ("c-controls", mains_controls())):
        (tmp_path / folder).mkdir()
        paths.append(tmp_path / folder / "round-1.jsonl")
        paths[-1].write_text("\n".join(json.dumps(line) for line in lines))
    text = table.render(paths)
    assert ("disturbed them: 1 in a-rest/round-1.jsonl (rest), 2 in b-rest/round-1.jsonl (rest), "
            "2 in c-controls/round-1.jsonl (controls).") in text
    assert "Controls in c-controls/round-1.jsonl (controls):" in text


def test_a_mark_of_some_rounds_says_how_many(render):
    """The value shown is of all of them."""
    missed = ["frames_s", "0 new pictures a second, the scene makes 1"]
    text = render([header(), sample("driftwm", frames_s=1.0), sample("gnome", frames_s=0.0, marks=[missed]), END],
                  [header(round=2), sample("driftwm", frames_s=1.0), sample("gnome", frames_s=1.0), END])
    (cell,) = row(text, "gnome")
    assert cell.startswith("0.5 (-0.5)")
    assert note(text, cell).strip().endswith("the scene makes 1, in 1 of 2 rounds")


def test_a_sample_that_is_still_disturbed_is_marked(render):
    text = render([header(), sample("driftwm", battery_w=4.0, disturbed=["the charger changed"]),
                   sample("sway", battery_w=4.4, disturbed=["a"]),
                   sample("sway", attempt=2, battery_w=7.9, disturbed=["other programs used 60.0 % of a core"]), END])
    assert "disturbed both times: other programs used 60.0 % of a core" in note(text, rows(text, "sway")[0][0])
    assert "disturbed: the charger changed" in note(text, rows(text, "driftwm")[0][0])


def test_the_console_is_the_mean_of_both_ends(render):
    text = render([header(), sample("console", battery_w=3.0), sample("driftwm", battery_w=4.0),
                   sample("console", battery_w=3.2), END])
    assert row(text, "console") == ["3.10 (-0.90)"]


def test_gpu_time_from_a_copy_is_marked(render):
    hidden = "leaves out what the kernel hides: fusermount3, which runs as another user or group"
    text = render([header(), sample("driftwm", gpu_pct=0.5), sample("sway", cpu_pct=1.0),
                   sample("sway", purpose="gpu", gpu_pct=0.4, marks=[["gpu_pct", hidden], [None, "other"]]), END])
    cell = row(text, "sway")[1]
    assert cell.startswith("0.400 (-0.100) [")
    said = [note(text, number) for number in re.findall(r"\[\d+\]", cell)]
    assert len(said) == 2
    assert "with a copy of the program" in said[0] and hidden in said[1]


def test_differences_are_taken_within_a_round(render):
    """The machine drew 2 W more in the second round, for everybody."""
    rounds = [[header(round=number), sample("driftwm", battery_w=4.0 + extra),
               sample("sway", battery_w=4.5 + extra + shift), END]
              for number, (extra, shift) in enumerate([(0, 0), (2, 0.1), (1, -0.1)], 1)]
    text = render(*rounds)
    assert row(text, "driftwm") == ["5.00: 4.00 / 6.00 / 5.00"]
    assert row(text, "sway") == ["5.50 (+0.50): 4.50 / 6.60 / 5.40"]
    assert "3 rounds" in text and "One round" not in text


def test_an_entry_that_missed_rounds_does_not_profit_from_it(render):
    """It ran in the one round where everybody drew little."""
    rounds = [[header(round=1, order=["driftwm", "sway"]), sample("driftwm", battery_w=4.0),
               sample("sway", battery_w=4.2), END],
              *([header(round=number, order=["driftwm", "sway"]), sample("driftwm", battery_w=watts),
                 failure("sway"), END] for number, watts in ((2, 6.0), (3, 6.2)))]
    text = render(*rounds)
    assert row(text, "driftwm") == ["6.00: 4.00 / 6.00 / 6.20"]
    assert row(text, "sway") == ["(+0.20), 1 of 3 rounds: 4.20 / - / -"]


def test_no_value_is_made_up_for_rounds_an_entry_missed(render):
    """driftwm's middle round and this difference would give less than
    nothing."""
    order = ["driftwm", "sway"]
    rounds = [[header(round=1, order=order), sample("driftwm", cpu_pct=0.10), sample("sway", cpu_pct=0.03), END],
              *([header(round=number, order=order), sample("driftwm", cpu_pct=0.02), failure("sway"), END]
                for number in (2, 3))]
    assert row(render(*rounds), "sway") == ["(-0.070), 1 of 3 rounds"]


def test_an_entry_never_measured_beside_driftwm_has_no_value(render):
    order = ["driftwm", "sway"]
    text = render([header(round=1, order=order), failure("driftwm"), sample("sway", battery_w=4.2), END],
                  [header(round=2, order=order), sample("driftwm", battery_w=6.0), failure("sway"), END])
    cell, = row(text, "sway")
    assert cell.startswith("n/a") and "never measured in the same round as driftwm" in note(text, cell)
    assert row(text, "driftwm") == ["6.00, 1 of 2 rounds: - / 6.00"]


def test_a_battery_that_wears_is_still_the_same_machine(render):
    def rounds(**changed):
        return [[header(round=number, machine={**MACHINE, **more}), sample("driftwm", battery_w=4.0), END]
                for number, more in ((1, {}), (2, changed))]
    assert "The machine was not the same" not in render(*rounds(battery_cycles=13, battery_health_pct=91.2))
    assert "The machine was not the same" in render(*rounds(kernel="7.4"))


def profiled(part, profile, number=1):
    return [header(part=part, round=number, machine={**MACHINE, "power_profile": profile}),
            sample("driftwm", battery_w=4.0), END]


def test_the_power_profile_is_told_per_part_where_the_parts_differ(render):
    text = render(profiled("battery", "power-saver"), profiled("controls", "balanced"), profiled("rest", "balanced"))
    assert "| Power profile | balanced (controls, rest), power-saver (battery) |" in text
    assert "The machine was not the same" not in text
    assert "| Power profile | balanced |" in render(profiled("rest", "balanced"), profiled("battery", "balanced"))


def test_two_power_profiles_within_a_part_are_not_the_same_setting(render):
    text = render(profiled("battery", "balanced"), profiled("battery", "power-saver", number=2))
    assert "| Power profile | balanced (battery), power-saver (battery) |" in text
    assert "The machine was not the same, or not set the same" in text


def paused(stopped, part="battery"):
    more = {} if stopped is None else {"background_stopped": stopped}
    return [header(part=part, **more), sample("driftwm", battery_w=4.0), END]


@pytest.mark.parametrize("rounds, told, warned", [
    ([paused(True)], "stopped by the run", False),
    ([paused(False)], "not stopped by the run", False),
    ([paused(None)], None, False),
    ([paused(True), paused(False, "rest")], "not stopped by the run (rest), stopped by the run (battery)", False),
    ([paused(True), paused(False)], "stopped by the run (battery), not stopped by the run (battery)", True),
    ([paused(True), paused(None)], "stopped by the run (battery), not known (battery)", False)])
def test_whether_the_run_stopped_the_background_work_is_told(render, rounds, told, warned):
    text = render(*rounds)
    assert re.findall(r"\| The system's background work \| (.*) \|", text) == ([told] if told else [])
    assert ("The machine was not the same, or not set the same" in text) == warned


def test_an_entry_left_out_after_the_rehearsal_is_named_with_one_line_of_its_reason(render):
    text = render([header(skipped={"niri": "failed in the rehearsal: no output\nmore"}),
                   sample("driftwm", battery_w=4.0), END])
    assert "- **niri**: left out, failed in the rehearsal: no output\n" in text and "more\n" not in text


def test_an_entry_left_out_of_one_file_is_told_beside_another_that_has_it(render, tmp_path):
    without = [header(skipped={"sway": "failed in the rehearsal: no output\nmore"}),
               sample("driftwm", battery_w=4.0), END]
    del without[0]["entries"]["sway"]
    line = f"  - left out of {tmp_path.name}/round-{{}}.jsonl (battery): failed in the rehearsal: no output\n"
    having = [header(part="rest"), sample("sway", cpu_pct=1.0), END]
    for number, rounds in ((1, (without, having)), (2, (having, without))):
        text = render(*rounds)
        assert "- **sway**: sway 1.0\n" + line.format(number) in text and text.count("left out of") == 1


def test_a_notes_evidence_stays_in_the_file(render):
    note = {"kind": "note", "entry": "sway", "text": "the GPU was busy, it started at try 2",
            "busy": [{"try": 1, "reason": "it ended", "log": "os error 16"}]}
    text = render([header(), sample("driftwm", battery_w=4.0), note, END])
    assert "sway: the GPU was busy, it started at try 2\n" in text and "os error" not in text


def panel(dimming=0, light=32000):
    return [{"panel_power_savings": dimming, "actual_brightness": light}] * 2


@pytest.mark.parametrize("levels, told", [((0, 0, 0), "off"), ((3, 3, 3), "level 3"),
                                          ((0, 3, 3), "level 3 in 2 of 3 windows"),
                                          ((0, 0, None), "off, unknown in 1 of 3 windows"),
                                          ((3, 3, None), "level 3 in 2 of 3 windows, unknown in 1 of 3 windows"),
                                          ((None, None, None), None)])
def test_the_drivers_dimming_is_told(render, levels, told):
    text = render([header(), *(sample(entry, battery_w=4.0, ticks=panel(level))
                               for entry, level in zip(("driftwm", "sway", "gnome"), levels)), END])
    assert re.findall(r"\| Panel dimming by the driver \| (.*) \|", text) == ([told] if told else [])
    assert (table.DIMMED_LINE in text) == bool(told and "level" in told)


@pytest.mark.parametrize("levels, told", [
    ((3, 0), "in {0}, not in {1}. The"),
    ((0, 1, 3), "in {1}, {2}, not in {0}. The"),
    ((3, None), "in {0}; whether it did in {1} is not known. The"),
    ((3, 0, None), "in {0}, not in {1}; whether it did in {2} is not known. The"),
    ((3, 3), None), ((0, 0), None), ((0, None), None)])
def test_battery_files_of_which_some_were_dimmed_must_not_be_merged(render, tmp_path, levels, told):
    text = render(*([header(round=number), sample("driftwm", battery_w=4.0, ticks=panel(level)), END]
                    for number, level in enumerate(levels, 1)))
    names = [f"{tmp_path.name}/round-{number}.jsonl (battery)" for number in range(1, len(levels) + 1)]
    warnings = [line for line in text.splitlines() if "must not be merged" in line]
    assert warnings == ([f"The driver dimmed the screen's light {told.format(*names)} watts of these files must not "
                         "be merged."] if told else [])
    if told:
        assert text.index(warnings[0]) < text.index("## Power, on battery")


def test_a_dimmed_window_that_was_repeated_or_has_no_watts_does_not_count(render):
    def one(number, *more):
        return [header(round=number), *more, END]
    clean = sample("driftwm", battery_w=4.0, ticks=panel(0))
    again = sample("driftwm", attempt=2, battery_w=4.0, ticks=panel(0))
    text = render(one(1, sample("driftwm", battery_w=4.0, disturbed=["x"], ticks=panel(3)), again,
                      sample("driftwm", purpose="gpu", gpu_pct=1, ticks=panel(3))), one(2, clean))
    assert "| Panel dimming by the driver | off |" in text
    assert "must not be merged" not in text and table.DIMMED_LINE not in text
    kept = sample("driftwm", attempt=2, battery_w=4.0, disturbed=["x"], ticks=panel(3))
    text = render(one(1, sample("driftwm", battery_w=4.0, disturbed=["x"], ticks=panel(0)), kept), one(2, clean))
    assert "| Panel dimming by the driver | level 3 in 1 of 2 windows |" in text and "must not be merged" in text


def test_the_dimming_is_the_battery_parts(render):
    assert "Panel dimming" not in render([header(part="rest"), sample("driftwm", cpu_pct=1, ticks=panel(3)), END])


def test_several_versions_of_one_entry_stand_at_the_top(render):
    def one(number, version):
        entries = {**header()["entries"], "sway": {"version": version, "changes": [], "note": None}}
        return [header(round=number, entries=entries), sample("driftwm", battery_w=4.0), END]
    text = render(one(1, "sway 1.11"), one(2, "sway 1.12"), one(3, "sway 1.12"))
    warning = next(line for line in text.splitlines() if line.startswith("**"))
    assert "sway 1.11; sway 1.12" in warning
    assert text.index(warning) < text.index("| Model |")
    assert "**sway**: sway 1.11; sway 1.12" in text
    assert "**More" not in render(one(1, "sway 1.12"), one(2, "sway 1.12"))


def test_a_broken_round_is_left_out_and_named(render):
    good = [header(), sample("driftwm", battery_w=4.0), END]
    text = render(good, [header(), sample("driftwm", battery_w=9.0),
                         {"kind": "end", "ok": False, "reason": "the charger came back"}],
                  [header(), sample("driftwm", battery_w=9.0), '{"kind": "samp'], [])
    assert row(text, "driftwm") == ["4.00"]
    assert "round-2.jsonl, broken off (the charger came back)" in text
    assert "round-3.jsonl, broken off (it has no end)" in text
    assert "round-4.jsonl" in text
    assert "No complete round." in render([])


def test_a_shortened_run_says_so_in_the_title(render):
    assert "not comparable" in render([header(short=True), sample("driftwm", battery_w=4.0), END]).splitlines()[0]


def test_a_failure_is_shown_with_its_reason(render):
    text = render([header(), sample("driftwm", battery_w=4.0), failure("sway"), END])
    assert "sway: it ended by itself, with 1" in text


def test_an_entry_that_failed_has_a_row_in_every_table(render):
    text = render([header(order=["console", "driftwm", "sway", "console"], scenes=["empty", "video", "terminals"]),
                   *(sample("driftwm", scene, battery_w=4.0) for scene in ("empty", "video", "terminals")),
                   sample("sway", battery_w=4.1), failure("sway", "video"), failure("console", "empty"), END])
    empty, video, terminals = rows(text, "sway")
    assert empty[1] == "4.10 (+0.10)"
    assert video[1].startswith("failed") and "it ended by itself, with 1" in note(text, video[1])
    assert terminals[1].startswith("failed") and "its visit had ended, in video" in note(text, terminals[1])
    assert len(rows(text, "console")) == 1


def test_a_scene_that_everybody_failed_says_so(render):
    text = render([header(order=["driftwm", "sway"], scenes=["video"]), failure("driftwm", "video", "x"),
                   failure("sway", "video", "y"), END])
    for name in ("driftwm", "sway"):
        cell, = row(text, name)
        assert cell.startswith("failed")


def test_a_second_try_that_failed_is_noted_at_the_first(render):
    text = render([header(order=["driftwm", "sway"]), sample("driftwm", battery_w=4.0),
                   sample("sway", battery_w=4.4, disturbed=["other programs used 9.0 % of a core"]),
                   failure("sway", "empty", "the display was off"), END])
    (marks, value), = rows(text, "sway")
    assert value == "4.40 (+0.40)"
    assert "another try failed: the display was off" in note(text, marks)


def test_a_metric_nobody_has_is_named_with_its_reason(render):
    text = render([header(no_display="/dev/dri/card1: Permission denied"), sample("driftwm", cpu_pct=0.1),
                   sample("sway", cpu_pct=0.1), END])
    assert "- new pictures a second: nobody has it, no frames_s here" in text
    assert "could not read the display: /dev/dri/card1: Permission denied" in text


def test_a_console_that_goes_dark_is_told_in_the_header(render):
    body = [sample("driftwm", cpu_pct=0.1), END]
    assert "console dark after 600 s" in render([header(console_blank_s=600), *body])
    assert "console dark" not in render([header(console_blank_s=0), *body])


def test_marks_stand_where_they_belong(render):
    text = render([header(), sample("driftwm", frames_s=30.0, gpu_interrupts_s=60, cpu_pct=1, kernel_pct=0.25,
                                    watcher_pct=0.13),
                   sample("sway", frames_s=0.0, gpu_interrupts_s=75, cpu_pct=1, kernel_pct=0.5, watcher_pct=0.13,
                          unseen_pct=0.35, marks=[
                       [None, "the video was decoded by the CPU"],
                       ["frames_s", "0 new pictures a second, the scene makes 30"]]), END])
    (marks, _, frames, interrupts, kernel), = rows(text, "sway")
    assert "display interrupts/s" in text and interrupts == "75.0 (+15.0)"
    assert "decoded by the CPU" in note(text, marks)
    assert "used 0.35 % of a core more" in text
    assert "the scene makes 30" in note(text, frames)
    assert kernel == "0.500 (+0.250)"
    assert "watcher used 0.130 % of a core beside all this." in text
    assert rows(text, "driftwm")[0][0] == ""


def test_a_window_where_the_watcher_woke_often_is_told(render):
    text = render([header(), *(sample(entry, cpu_pct=1, watcher_pct=pct) for entry, pct in
                               (("driftwm", 0.12), ("sway", 0.13), ("gnome", 12.6))), END])
    assert "watcher used 0.130 % of a core beside all this, and 12.600 % beside gnome." in text


def test_an_entry_with_a_note_carries_it_on_its_rows(render):
    text = render([header(), sample("driftwm", battery_w=4.0), sample("gnome", battery_w=4.0), END])
    assert "runs as gnome-shell alone, which flatters it" in note(text, rows(text, "gnome")[0][0])


def mains_controls(fast_frames=60, fast_cpu=2.0, last_cpu=0.11, fast_marks=()):
    def at(scene, cpu, wakeups, chip, gpu, frames, marks=()):
        return sample("driftwm", scene, purpose="controls", cpu_pct=cpu, wakeups_s=wakeups, chip_w=chip, gpu_pct=gpu,
                      frames_s=frames, marks=marks)
    return [header(part="controls"), at("square-still", 0.10, 1, 1.0, 0, 0), at("square-1", 0.15, 4, 1.0, 0.01, 1),
            at("square-60", fast_cpu, 180, 1.5, 1.2, fast_frames, fast_marks),
            at("square-still", last_cpu, 1.2, 1.1, 0, 0), END]


def test_controls_that_show_the_waste_pass(render):
    text = render(mains_controls())
    assert text.count("- pass") == 7 and "FAIL" not in text and "not measured" not in text
    assert "60 times a second, CPU, % of a core: 2 against 0.1 and 0.11 at rest" in text
    assert "pass: a square redrawn 60 times a second, GPU" in text
    assert "pass: a square redrawn once a second, CPU" in text


def test_controls_fail_when_the_waste_drowns_or_frames_go_missing(render):
    assert "FAIL: a square redrawn 60 times a second, new pictures a second: 44, wanted 60" in render(
        mains_controls(fast_frames=44, fast_marks=[["frames_s", "44 new pictures a second, the scene makes 60"]]))
    assert "FAIL: a square redrawn 60 times a second, CPU" in render(mains_controls(fast_cpu=0.2, last_cpu=0.18))
    assert "not measured: a square redrawn 60 times a second, new pictures a second: no frames_s here" in render(
        mains_controls(fast_frames=None))


def battery_controls(white, fast=5.0, last=4.1, size=(1920, 1080), **more):
    values = [("square-still", 4.0), ("square-60", fast), ("square-still", last), ("white", white), ("black", 4.1)]
    return [header(), *(sample("driftwm", scene, purpose="controls", clients={"bench-square": {"size": list(size)}},
                               **{"battery_w": watts, "chip_w": watts / 2, "gpu_pct": watts / 10, **more})
                        for scene, watts in values), sample("driftwm", battery_w=4.0), END]


def test_a_rise_too_small_to_mean_anything_fails_a_control(render):
    """The two quiet windows are equal by chance."""
    assert "FAIL: a square redrawn 60 times a second, CPU" in render(mains_controls(fast_cpu=0.115, last_cpu=0.1))
    assert "FAIL: a square redrawn 60 times a second, battery, W" in render(battery_controls(4.1, fast=4.15, last=4.0))


def test_white_and_black_have_to_draw_the_same(render):
    assert "pass: a white screen" in render(battery_controls(4.2))
    assert "FAIL: a white screen" in render(battery_controls(5.2))
    assert "pass: a square redrawn 60 times a second, battery, W" in render(battery_controls(4.2))


def test_white_and_black_under_another_light_say_whose_doing_it_is(render):
    def judged(white, black):
        lines = battery_controls(5.2)
        for line in lines:
            line["ticks"] = {"white": white, "black": black}.get(line.get("scene"), [])
        return next(line for line in render(lines).splitlines() if "a white screen" in line)

    assert judged(panel(3, 32231), panel(3, 10542)).endswith(
        "The light was 32231 on white and 10542 on black: that is the driver's dimming, not the compositor")
    assert judged(panel(0, 32231), panel(0, 10542)).endswith("The light was 32231 on white and 10542 on black")
    assert "light" not in judged(panel(3, 32231), panel(3, 32200))


def test_white_against_black_needs_the_whole_screen_and_two_quiet_windows(render):
    assert "not measured: a white screen against a black one: the white window was 640x360" in render(
        battery_controls(4.2, size=(640, 360)))
    assert "not measured: a white screen against a black one: the two quiet windows" in render(
        battery_controls(4.2, last=4.3))


def test_a_dead_gauge_is_named_in_the_controls(render):
    text = render(battery_controls(4.2, battery_w=None))
    assert "not measured: a square redrawn 60 times a second, battery, W: no battery_w here" in text
    assert "not measured: a white screen against a black one: no battery_w here" in text


def test_a_control_that_failed_says_why(render):
    without = [line for line in battery_controls(4.2) if line.get("scene") != "square-60"]
    text = render([*without[:-1], failure("driftwm", "square-60", "bench-square is 1x1", purpose="controls"), END])
    assert "not measured: a square redrawn 60 times a second, battery, W: bench-square is 1x1" in text


def test_the_chips_own_watts_stay_in_the_files_and_the_table_says_why(render):
    text = render([header(), sample("driftwm", battery_w=4.0, chip_w=2.0), END])
    assert row(text, "driftwm") == ["4.00"]
    assert [line for line in text.splitlines() if "chip" in line and ".jsonl" not in line] == [table.CHIP_LINE]
    assert table.CHIP_LINE not in render([header(), sample("driftwm", battery_w=4.0), END])


def test_the_size_of_the_noise_is_told_where_watts_are(render):
    assert "0.03 W apart at rest and 0.1 W with video" in render([header(), sample("driftwm", battery_w=4.0), END])
    assert table.NOISE_LINE not in render([header(part="rest"), sample("driftwm", cpu_pct=1.0), END])


@pytest.mark.parametrize("new_first", [True, False])
def test_a_scene_that_older_files_lack_is_judged_by_the_files_that_have_it(render, new_first):
    """And stands where the newest list of scenes has it."""
    scenes = ["empty", "video", "video-beside", "video-fullscreen"]

    def one(scenes):
        return [header(scenes=scenes), *(sample(entry, scene, battery_w=watts) for scene in scenes
                                         for entry, watts in (("driftwm", 4.0), ("sway", 4.5))), END]

    old, new = one([scene for scene in scenes if scene != "video-beside"]), one(scenes)
    text = render(*([new, old] if new_first else [old, new]))
    titles = [line.removeprefix("### ") for line in text.splitlines() if line.startswith("### ")]
    assert titles == ["empty", "video", "video beside a terminal", "video fullscreen"]
    assert [cells[1] for cells in rows(text, "sway")] == [
        "4.50 (+0.50): 4.50 / 4.50", "4.50 (+0.50): 4.50 / 4.50", "4.50 (+0.50)", "4.50 (+0.50): 4.50 / 4.50"]
    (told,) = [line for line in text.splitlines() if line.startswith("- This scene is only in ")]
    assert told.endswith(f"round-{1 if new_first else 2}.jsonl (battery).")


def test_swaybg_is_told_as_running_even_for_files_that_deny_it(render):
    entries = header()["entries"]
    (wrong, right), = table.CORRECTED.items()
    entries["sway"]["changes"] = [{"what": wrong, "why": "its reason"}]
    text = render([header(entries=entries), sample("driftwm", battery_w=4.0), END])
    assert "without swaybg" not in text and f"  - {right}: its reason\n" in text
    assert right in [change["what"] for change in compositor.describe("sway")["changes"]]


DRIFTWM = {"driftwm": 55.0, "Xwayland": 41.5, "xwayland-satell": 4.0, "dbus-daemon": 0.8, "dbus-run-sessio": 0.2}


def parts(text, name):
    """The row of an entry in the table of who holds the memory."""
    return row(text[text.index("### memory in parts"):], name)


def test_memory_is_told_in_three_parts_for_everybody(render):
    """sway's from the start with a copy of it."""
    text = render([header(), sample("driftwm", memory_mib=101.5, processes=DRIFTWM),
                   sample("driftwm-again", memory_mib=50.0, processes={"driftwm-again": 48.0, "bus": 2.0}),
                   sample("sway"), sample("sway", purpose="gpu", memory_mib=52.0, processes={"sway": 50.0, "swaybg": 2.0}),
                   sample("hyprland", memory_mib=163.0, processes={"Hyprland": 121.3, "Xwayland": 41.9}),
                   sample("gnome", memory_mib=270.0, processes={"gnome-shell": 150.0, "gjs": 100.0, "goa": 20.0}),
                   sample("console"), END])
    assert parts(text, "driftwm") == ["55.0", "45.5", "1.0"]
    assert parts(text, "driftwm-again") == ["48.0", "none", "2.0"]
    assert parts(text, "sway") == ["50.0", "none", "2.0"]
    assert parts(text, "hyprland") == ["121.3", "41.9", "none"]
    assert parts(text, "gnome") == ["150.0", "none", "120.0"]
    assert not rows(text[text.index("### memory in parts"):], "console")


def test_the_parts_of_memory_are_the_middle_ones_of_the_rounds(render):
    text = render(*([header(round=number), sample("driftwm", memory_mib=1.0, processes={**DRIFTWM, "driftwm": own}), END]
                    for number, own in ((1, 50.0), (2, 60.0), (3, 52.0))))
    assert parts(text, "driftwm") == ["52.0", "45.5", "1.0"]


def test_memory_whose_owner_is_not_known_has_no_parts(render):
    text = render([header(), sample("driftwm", memory_mib=100.0, processes={"renamed": 99.0}), END])
    assert "memory in parts" not in text


def test_driftwm_without_x11_is_a_line_and_no_row(render):
    usual = sample("driftwm", memory_mib=101.5, processes=DRIFTWM)
    without = sample("driftwm", purpose="no-x11", memory_mib=54.0, processes={"driftwm": 53.0, "bus": 1.0})
    text = render([header(order=["driftwm", "driftwm"]), usual, without, END])
    assert "- driftwm started with X11 off (`[xwayland] enabled = false`): 53.0 itself, 1.0 helpers, 54.0 in all. " in text
    assert len(rows(text, "driftwm")) == 2 and memory_cell(text, "driftwm") == "101.5"
    assert "X11 off" not in render([header(), usual, END])
    failed = failure("driftwm", "empty", "Xwayland ran", purpose="no-x11")
    assert "driftwm with X11 off, empty: Xwayland ran" in render([header(), usual, failed, END])


def before_memory(line):
    """A sample as it was written before memory was measured."""
    return {**line, **{part: {key: value for key, value in line[part].items() if key not in table.MEMORY}
                       for part in ("values", "reasons")}}


def old_round():
    return [header(), *(before_memory(sample(name, cpu_pct=1.0)) for name in ("driftwm", "sway", "gnome", "console")),
            before_memory(sample("sway", purpose="gpu", gpu_pct=0.4)), END]


def new_round():
    entries = header()["entries"]
    entries["gnome"]["memory_note"] = "holds a whole desktop"
    console = sample("console", cpu_pct=1.0)
    console["reasons"]["memory_mib"] = "no compositor"
    return [header(round=2, entries=entries), sample("driftwm", cpu_pct=1.0, memory_mib=100.0),
            sample("sway", cpu_pct=1.0, memory_mib=150.0), sample("gnome", cpu_pct=1.0, memory_mib=400.0),
            console, END]


BOTH_ORDERS = pytest.mark.parametrize("rounds", [(old_round, new_round), (new_round, old_round)],
                                      ids=["old-first", "new-first"])


def memory_cell(text, name):
    heads = next(line for line in text.splitlines() if line.startswith("|  |")).split("|")[2:-1]
    return row(text, name)[[head.strip() for head in heads].index(table.LABELS["memory_mib"])]


def notes(text, cell):
    return [note(text, mark) for mark in re.findall(r"\[\d+\]", cell)]


def test_a_file_from_before_memory_says_why_it_has_none(render):
    text = render(old_round())
    assert "- memory, MiB: nobody has it, the file is from before this was measured" in text
    assert "- graphics memory, MiB: nobody has it, the file is from before this was measured" in text
    assert table.MEMORY_LINE not in text


@BOTH_ORDERS
def test_old_and_new_rounds_give_memory_of_the_new_ones_and_say_why(render, rounds):
    text = render(*(one() for one in rounds))
    cell = memory_cell(text, "sway")
    assert cell.startswith("(+50.0), 1 of 2 rounds")
    assert "missing in some rounds: the file is from before this was measured" in note(text, cell)


@BOTH_ORDERS
def test_an_old_round_does_not_hide_the_consoles_own_reason(render, rounds):
    text = render(*(one() for one in rounds))
    said = note(text, memory_cell(text, "console"))
    assert "no compositor" in said and "from before this was measured" in said


@BOTH_ORDERS
def test_gnomes_memory_says_that_it_holds_a_desktop(render, rounds):
    text = render(*(one() for one in rounds))
    assert any("gnome holds a whole desktop" in said for said in notes(text, memory_cell(text, "gnome")))


def test_only_gnomes_memory_numbers_carry_its_memory_note(render):
    text = render(new_round())
    marked = [cell for name in ("driftwm", "sway", "gnome", "console") for cell in rows(text, name)[0]
              if any("holds a whole desktop" in said for said in notes(text, cell))]
    assert marked == [memory_cell(text, "gnome")]


def test_what_memory_counts_is_said_once_below_the_tables(render):
    text = render([header(scenes=["empty", "video"]), sample("driftwm", memory_mib=100.0),
                   sample("driftwm", "video", memory_mib=120.0), END])
    assert text.count(table.MEMORY_LINE) == 1
    assert text.index(table.MEMORY_LINE) > text.index("### video")


def test_memory_of_a_program_that_hides_it_is_from_the_second_start(render):
    left_out = "leaves out keeper, which is marked undumpable"
    text = render([header(), sample("driftwm", memory_mib=100.0, graphics_mib=40.0), sample("sway"),
                   sample("sway", purpose="gpu", memory_mib=130.0, graphics_mib=50.0,
                          marks=[["memory_mib", left_out]]), END])
    memory, graphics = row(text, "sway")
    assert memory.startswith("130.0 (+30.0)") and graphics.startswith("50.0 (+10.0)")
    said = notes(text, memory)
    assert "with a copy of the program" in said[0] and left_out in said[1]


def test_a_difference_that_lacks_driftwms_number_gives_driftwms_reason(render):
    text = render([header(), sample("driftwm", cpu_pct=1.0), sample("sway", memory_mib=150.0), END],
                  [header(round=2), sample("driftwm", memory_mib=100.0), sample("sway", memory_mib=150.0), END])
    cell = memory_cell(text, "sway")
    assert "1 of 2 rounds" in cell
    assert "driftwm's: no memory_mib here" in note(text, cell)


def test_a_round_an_entry_did_not_run_adds_no_reason_to_its_numbers(render):
    order = ["driftwm", "sway"]
    text = render([header(order=order), sample("driftwm", memory_mib=100.0), sample("sway", memory_mib=150.0), END],
                  [header(round=2, order=order), sample("driftwm", memory_mib=100.0), failure("sway"), END])
    assert memory_cell(text, "sway") == "(+50.0), 1 of 2 rounds"
