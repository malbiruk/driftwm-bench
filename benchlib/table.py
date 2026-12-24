"""Results files to Markdown."""

import json
import statistics
from pathlib import Path

from . import compositor
from .clients import SCREEN

ORDER = ("driftwm", "driftwm-again", "driftwm-tip", "sway", "niri", "hyprland", "gnome", "umbriel", "console")
METRICS = (("battery_w", "battery, W", 2), ("cpu_pct", "CPU, % of a core", 3),
           ("wakeups_s", "wakeups a second", 1), ("gpu_pct", "GPU, % of the time", 3),
           ("memory_mib", "memory, MiB", 1), ("graphics_mib", "graphics memory, MiB", 1),
           ("frames_s", "new pictures a second", 1), ("gpu_interrupts_s", "display interrupts/s", 1),
           ("deep_idle_pct", "deepest CPU sleep, %", 1), ("kernel_pct", "kernel threads, % of a core", 3))
LABELS = {metric: label for metric, label, _ in METRICS}
MEMORY = ("memory_mib", "graphics_mib")
# What the kernel hides of a program with a file capability.
HIDDEN = ("gpu_pct", *MEMORY)
# All that counts of a visit made for a few numbers alone.
ONLY = {"gpu": HIDDEN, "no-x11": MEMORY}
MEMORY_LINE = (
    "Memory is what the compositor, its bus and its helpers hold in RAM and swap. What they share with other programs, "
    "such as libraries and the pictures of windows drawn by the CPU, counts by their part only. Graphics memory is "
    "what they hold through the GPU driver, with the pictures of windows drawn by the GPU in full; a buffer that two "
    "of a compositor's own GPU clients hold counts twice. The two must not be added: graphics memory can be RAM too.")
TITLES = {"controls": "Controls: does deliberate waste show?", "rest": "Cost at rest, on mains",
          "battery": "Power, on battery"}
SCENES = {"video-beside": "video beside a terminal"}  # where the name alone does not say it
CHIP_LINE = "The chip's own watts are in the raw files only: its sensor gives whole watts, too coarse to compare."
# By the rounds of the night of 2026-12-23.
NOISE_LINE = (
    "The size of the noise: two rounds of the same compositor lie about 0.03 W apart at rest and 0.1 W with video, "
    "whatever driftwm-again shows. A smaller difference means nothing. One window of sway's that drew 0.66 W more than "
    "in the other round is not in this.")
# Written into files by a bench that did not know better.
CORRECTED = {
    "no background set: its default is a plain black background, drawn without swaybg, its wallpaper program":
        "no background set: its default is a plain black background; swaybg, its wallpaper program, runs too, but is idle"}
DIMMED_LINE = (
    "The driver dimmed the screen's light on dark pictures in this part, so the watts follow the picture too. "
    "Compare only rows with the same light.")
# Per part: the scene, how often its square is redrawn, where that must show.
CONTROLS = {"controls": (("square-1", 1, ("cpu_pct", "wakeups_s", "frames_s")),
                         ("square-60", 60, ("cpu_pct", "wakeups_s", "gpu_pct", "frames_s"))),
            "battery": (("square-60", 60, ("battery_w", "gpu_pct")),)}
# What a waste has to add at least, beside standing clear of the noise.
LEAST = {"battery_w": 0.2, "cpu_pct": 0.02, "gpu_pct": 0.02}
UNSEEN_LIMIT = 0.1


def load(path):
    """A results file as {"header", "samples", "troubles", "broken"}. A last
    line cut short by a power loss is left out."""
    found = {"header": None, "samples": [], "troubles": [], "broken": "it has no end", "repeats": 0,
             "name": f"{Path(path).parent.name}/{Path(path).name}"}
    for line in Path(path).read_text().splitlines():
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if entry["kind"] == "header":
            found["header"] = entry
        elif entry["kind"] == "sample":
            found["samples"].append(entry)
        elif entry["kind"] in ("failure", "note"):
            found["troubles"].append(entry)
        elif entry["kind"] == "end":
            found["broken"] = None if entry["ok"] else entry.get("reason", "no reason given")
            found["repeats"] = entry.get("repeats", 0)
    return found


def is_x11(process):
    """Xwayland or xwayland-satellite, whose name the kernel cuts short."""
    return process.lower().startswith("xwayland")


def label(one):
    """A file's name, with its folder and part: every file of a run is round 1."""
    return f"{one['name']} ({one['header']['part']})"


def number(value, digits, sign=False):
    return f"{value:{'+' if sign else ''}.{digits}f}"


def first_line(text):
    return text.splitlines()[0] if text else "no reason given"


def kept(one, purpose):
    """{(scene, entry): its samples}; a repeated one takes the place of the
    first try. None is kept of a scene that failed in a way that holds for
    every try."""
    void = {(trouble["scene"], trouble["entry"]) for trouble in one["troubles"]
            if trouble.get("every_attempt") and trouble["purpose"] == purpose}
    found = {}
    for sample in one["samples"]:
        if sample["purpose"] == purpose and (sample["scene"], sample["entry"]) not in void:
            here = found.setdefault((sample["scene"], sample["entry"]), [])
            if sample["attempt"] > 1 and here:
                here.pop()
            here.append(sample)
    return found


def readings(one):
    """{(scene, entry): its values} of one round, with the GPU time of a start
    made for it alone. The console, at both ends of a round, is averaged."""
    gpu, chosen = kept(one, "gpu"), {}
    for key, samples in kept(one, "measure").items():
        values = {}
        reasons = dict(samples[-1]["reasons"])
        for metric in LABELS:
            if metric not in samples[0]["values"]:
                reasons[metric] = "the file is from before this was measured"
        for metric in dict.fromkeys([*samples[0]["values"], *LABELS]):
            numbers = [sample["values"].get(metric) for sample in samples]
            values[metric] = None if None in numbers else statistics.mean(numbers)
        marks = [tuple(mark) for sample in samples for mark in sample["marks"]]
        marks += [(None, f"another try failed: {first_line(failure['reason'])}")
                  for failure in failed_tries(one, key[1]) if failure["scene"] == key[0]]
        marks += [(None, f"disturbed{' both times' if sample['attempt'] > 1 else ''}: {', '.join(sample['disturbed'])}")
                  for sample in samples if sample["disturbed"]]
        if (values["unseen_pct"] or 0) > UNSEEN_LIMIT:
            marks.append((None, f"programs that came and went between two looks used {values['unseen_pct']:.2f} % of a "
                                "core more"))
        for metric in HIDDEN:
            if values[metric] is None and key in gpu and gpu[key][-1]["values"].get(metric) is not None:
                values[metric] = gpu[key][-1]["values"][metric]
                marks.append((metric, "from a second start, with a copy of the program: the kernel hides this of one "
                                      "with a file capability"))
                marks += [tuple(mark) for mark in gpu[key][-1]["marks"] if mark[0] == metric]
        chosen[key] = {"values": values, "reasons": reasons, "marks": marks,
                       "memory": memory_parts(key[1], samples[-1]) or memory_parts(key[1], gpu.get(key, [{}])[-1])}
    return chosen


def memory_parts(entry, sample):
    """(the compositor itself, X11, its helpers) in MiB, or None where the
    sample does not tell them."""
    processes = sample.get("detail", {}).get("memory", {}).get("processes")
    if not processes:
        return None
    # driftwm's builds are started by the names of their entries. The kernel
    # cuts a name after 15 characters.
    own = (entry if entry.startswith("driftwm") else compositor.describe(entry)["binary"])[:15]
    if own not in processes:
        return None
    others = {name: amount for name, amount in processes.items() if name != own}
    x11 = [others.pop(name) for name in list(others) if is_x11(name)]
    return processes[own], sum(x11), sum(others.values())


def failed_tries(one, entry):
    return [trouble for trouble in one["troubles"] if trouble["kind"] == "failure"
            and trouble["entry"] == entry and trouble["purpose"] == "measure"]


def why_missing(one, scene, entry):
    """Why a round has nothing of an entry in a scene."""
    found = failed_tries(one, entry)
    for failure in found:
        if failure["scene"] == scene:
            return first_line(failure["reason"])
    if found:
        return f"its visit had ended, in {found[-1]['scene'] or 'its start'}: {first_line(found[-1]['reason'])}"
    return first_line(one["header"]["skipped"].get(entry))


class Notes:
    """Numbered notes below a table; the same one keeps its number."""

    def __init__(self):
        self.lines = []

    def mark(self, line):
        if line not in self.lines:
            self.lines.append(line)
        return f" [{self.lines.index(line) + 1}]"


def memory_table(rounds, chosen, scene="empty"):
    """Who holds the memory of a scene, for every compositor; empty when no
    file tells it."""
    def row(parts):
        middle = [statistics.median(numbers) for numbers in zip(*parts)]
        return [number(part, 1) if part else "none" for part in middle]

    lines = []
    for entry in ORDER:
        parts = [one[scene, entry]["memory"] for one in chosen if (scene, entry) in one and one[scene, entry]["memory"]]
        if parts:
            lines.append("| " + " | ".join([entry, *row(parts)]) + " |")
    if not lines:
        return []
    without = [parts for one in rounds for samples in kept(one, "no-x11").values()
               if (parts := memory_parts("driftwm", samples[-1]))]
    if without:
        own, _, helpers = row(without)
        whole = number(statistics.median(map(sum, without)), 1)
        lines += ["", f"- driftwm started with X11 off (`[xwayland] enabled = false`): {own} itself, {helpers} helpers, "
                      f"{whole} in all. Compare that with the sum of its row, not part by part: what driftwm shares "
                      "with Xwayland counts for driftwm in full once Xwayland is gone."]
    return [f"### memory in parts, {scene}, MiB", "",
            "| | the compositor itself | X11 (Xwayland, xwayland-satellite) | helpers (all its other processes) |",
            "| --- | --- | --- | --- |", *lines, ""]


def scene_table(scene, rounds, chosen, notes):
    here = {entry: [one.get((scene, entry)) for one in chosen] for entry in ORDER}
    # The console shows one scene only, the others all of them.
    planned = {entry for one in rounds for entry in one["header"]["order"] if entry != "console"}
    planned |= {trouble["entry"] for one in rounds for trouble in one["troubles"] if trouble.get("scene") == scene}
    entries = [entry for entry in ORDER if any(here[entry]) or entry in planned]

    def known(entry, metric):
        return [one["values"][metric] if one else None for one in here[entry]]

    metrics = [metric for metric in METRICS
               if any(value is not None for entry in entries for value in known(entry, metric[0]))] or METRICS[:1]
    lines = [f"### {SCENES.get(scene, scene.replace('-', ' '))}", "",
             "| " + " | ".join(["", *(label for _, label, _ in metrics)]) + " |",
             "| --- |" + " --- |" * len(metrics)]
    for entry in entries:
        measured = [one for one in here[entry] if one]

        def told(mark):
            """A mark of some of the rounds says so: the value shown is of all."""
            count = sum(mark in one["marks"] for one in measured)
            return mark[1] if count == len(measured) else f"{mark[1]}, in {count} of {len(measured)} rounds"

        marks = list(dict.fromkeys(mark for one in measured for mark in one["marks"]))
        about = next((one["header"]["entries"][entry] for one in rounds if entry in one["header"]["entries"]), {})
        name = entry + (notes.mark(f"{entry} {about['note']}") if about.get("note") else "")
        name += "".join(notes.mark(told(mark)) for mark in marks if mark[0] is None)
        if not any(here[entry]):
            failed = "failed" + "".join(dict.fromkeys(notes.mark(f"{entry}: {why_missing(one, scene, entry)}")
                                                      for one in rounds))
            lines.append("| " + " | ".join([name, *[failed] * len(metrics)]) + " |")
            continue
        memory_note = next(filter(None, (one["header"]["entries"].get(entry, {}).get("memory_note")
                                         for one in rounds)), None)

        def unknown(metric):
            """Why the entry's rounds that ran lack a number: its own reason,
            or driftwm's where only the difference can't be taken."""
            reasons = [one["reasons"].get(metric, "no reason given") for one in measured
                       if one["values"][metric] is None]
            reasons += [f"driftwm's: {base['reasons'].get(metric, 'no reason given')}"
                        for one, base in zip(here[entry], here["driftwm"])
                        if one and base and one["values"][metric] is not None and base["values"][metric] is None]
            return "; ".join(dict.fromkeys(reasons))

        cells = []
        for metric, _, digits in metrics:
            values = [value for value in known(entry, metric) if value is not None]
            if not values:
                cells.append("n/a" + notes.mark(unknown(metric)))
                continue
            cell = number(statistics.median(values), digits)
            if entry != "driftwm":
                # Charge and temperature drift from round to round: only what
                # was measured in the same one is compared.
                base = known("driftwm", metric)
                values = [value - other for value, other in zip(known(entry, metric), base)
                          if None not in (value, other)]
                if not values:
                    cells.append("n/a" + notes.mark("never measured in the same round as driftwm"))
                    continue
                gap = statistics.median(values)
                cell = f"({number(gap, digits, sign=True)})"
                if len(values) == len(rounds):
                    cell = f"{number(statistics.median(base) + gap, digits)} {cell}"
            missed = len(values) < len(rounds)
            if missed:
                cell += f", {len(values)} of {len(rounds)} rounds"
            if metric == "battery_w" and len(rounds) > 1:
                cell += ": " + " / ".join("-" if value is None else number(value, digits)
                                          for value in known(entry, metric))
            if missed and (why := unknown(metric)):
                cell += notes.mark(f"missing in some rounds: {why}")
            if metric in MEMORY and memory_note:
                cell += notes.mark(f"{entry} {memory_note}")
            cells.append(cell + "".join(notes.mark(told(mark)) for mark in marks if mark[0] == metric))
        lines.append("| " + " | ".join([name, *cells]) + " |")
    lines.append("")
    found = [one for entry in entries for one in here[entry] if one]
    for metric in METRICS:
        if metric not in metrics and found:
            reasons = dict.fromkeys(one["reasons"].get(metric[0], "no reason given") for one in found)
            lines.append(f"- {metric[1]}: nobody has it, {'; '.join(reasons)}")
    watcher = [(one["values"]["watcher_pct"], entry) for entry in entries for one in here[entry]
               if one and one["values"]["watcher_pct"] is not None]
    if watcher:
        middle, (most, whose) = statistics.median(value for value, _ in watcher), max(watcher)
        # One window where it woke often would vanish in the middle number.
        beside = f", and {most:.3f} % beside {whose}" if most > 2 * middle else ""
        lines.append(f"- The rig's own watcher used {middle:.3f} % of a core beside all this{beside}.")
    return [*lines, ""]


def judge(name, metric, value, stills, least):
    """A waste shows when it lies further above both quiet windows than they
    lie apart, and by `least` or more."""
    rise = value - max(stills)
    good = rise > max(stills) - min(stills) and rise >= least
    return (f"- {'pass' if good else 'FAIL'}: {name}, {LABELS[metric]}: {value:g} against "
            f"{' and '.join(format(still, 'g') for still in stills)} at rest")


def controls(one):
    """One line per control, with the numbers it was judged by."""
    samples = {scene: here for (scene, _), here in kept(one, "controls").items()}
    failures = [trouble for trouble in one["troubles"] if trouble.get("purpose") == "controls"]
    if not samples and not failures:
        return []

    def lacking(scene, metric, count=1):
        """Why there are no `count` numbers of it, or None."""
        here = samples.get(scene, [])
        for sample in here:
            if sample["values"][metric] is None:
                return sample["reasons"].get(metric, "no reason given")
        if len(here) < count:
            return first_line(next((trouble["reason"] for trouble in failures if trouble["scene"] in (scene, None)),
                                   failures[-1]["reason"] if failures else None))
        return None

    part, lines = one["header"]["part"], []
    for scene, rate, metrics in CONTROLS[part]:
        name = f"a square redrawn {'once' if rate == 1 else f'{rate} times'} a second"
        for metric in metrics:
            why = lacking(scene, metric) or metric != "frames_s" and lacking("square-still", metric, 2)
            if why:
                lines.append(f"- not measured: {name}, {LABELS[metric]}: {why}")
                continue
            sample = samples[scene][0]
            value = sample["values"][metric]
            if metric == "frames_s":
                good = all(about != metric for about, _ in sample["marks"])
                lines.append(f"- {'pass' if good else 'FAIL'}: {name}, {LABELS[metric]}: {value:g}, wanted {rate}")
            else:
                # Whoever draws has to wake up for it.
                lines.append(judge(name, metric, value, [still["values"][metric] for still in samples["square-still"]],
                                   LEAST.get(metric, rate / 2)))
    if part == "battery":
        lines.append(white_and_black(samples, lacking))
    return lines


def white_and_black(samples, lacking):
    name, limit = "a white screen against a black one", LEAST["battery_w"]
    why = lacking("white", "battery_w") or lacking("black", "battery_w") or lacking("square-still", "battery_w", 2)
    if why:
        return f"- not measured: {name}: {why}"
    for scene in ("white", "black"):
        size = samples[scene][0]["clients"]["bench-square"]["size"]
        if tuple(size) != SCREEN:
            return f"- not measured: {name}: the {scene} window was {size[0]}x{size[1]}, not the whole screen"
    stills = [sample["values"]["battery_w"] for sample in samples["square-still"]]
    if max(stills) - min(stills) > limit:
        return (f"- not measured: {name}: the two quiet windows drew {stills[0]:.2f} W and {stills[1]:.2f} W, "
                f"more than {limit} W apart")
    white, black = (samples[scene][0]["values"]["battery_w"] for scene in ("white", "black"))
    return (f"- {'pass' if abs(white - black) <= limit else 'FAIL'}: {name} should draw the same, within {limit} W: "
            f"{white:.2f} W and {black:.2f} W{light_of(samples['white'][0], samples['black'][0])}")


def light_of(white, black):
    """What is to be said when the screen was not equally bright under both."""
    lights = [ticked(sample, "actual_brightness") for sample in (white, black)]
    if not all(lights):
        return ""
    bright, dark = map(statistics.median, lights)
    # The panel's own steps are finer than a percent.
    if abs(bright - dark) <= 0.01 * max(bright, dark):
        return ""
    told = f". The light was {bright:g} on white and {dark:g} on black"
    if any(ticked(white, "panel_power_savings") + ticked(black, "panel_power_savings")):
        told += ": that is the driver's dimming, not the compositor"
    return told


def ticked(sample, name):
    """What the panel's setting was at the ticks of a window that know it."""
    return [tick[name] for tick in sample["ticks"] if tick.get(name) is not None]


def dimming(rounds):
    """The strongest dimming by the driver in each battery window whose watts
    count, None where it is not known."""
    return [max(ticked(sample, "panel_power_savings"), default=None)
            for one in rounds if one["header"]["part"] == "battery"
            for purpose in ("controls", "measure") for samples in kept(one, purpose).values() for sample in samples]


def tell_dimming(levels):
    if len(set(levels)) == 1:
        return f"level {levels[0]}" if levels[0] else "off"
    told = [f"{f'level {level}' if level else 'unknown'} in {levels.count(level)} of {len(levels)} windows"
            for level in [*sorted(set(filter(None, levels))), None] if level in levels]
    return ", ".join(told if any(levels) else ["off", *told])


def unequal_dimming(rounds):
    """What to say when the driver dimmed the panel in some battery files only."""
    dimmed, lit, unknown = [], [], []
    for one in rounds:
        if one["header"]["part"] == "battery":
            levels = dimming([one])
            (dimmed if any(levels) else unknown if None in levels or not levels else lit).append(label(one))
    if not dimmed or not lit + unknown:
        return None
    told = f"The driver dimmed the screen's light in {', '.join(dimmed)}"
    if lit:
        told += f", not in {', '.join(lit)}"
    if unknown:
        told += f"; whether it did in {', '.join(unknown)} is not known"
    return f"{told}. The watts of these files must not be merged."


def per_part(rounds, tell):
    """What `tell` says of all parts, or each answer with its parts."""
    found = {}
    for part in TITLES:
        for one in rounds:
            if one["header"]["part"] == part:
                found.setdefault(tell(one["header"]) or "not known", {})[part] = None
    if len(found) == 1:
        return next(iter(found))
    return ", ".join(f"{said} ({', '.join(parts)})" for said, parts in found.items())


def power_profile(header):
    return header["machine"].get("power_profile")


def background_work(header):
    """None for a file from before this was written down."""
    stopped = header.get("background_stopped")
    return None if stopped is None else "stopped by the run" if stopped else "not stopped by the run"


def differ_within_a_part(rounds):
    for part in TITLES:
        here = [one["header"] for one in rounds if one["header"]["part"] == part]
        if len(set(map(power_profile, here))) > 1 or len(set(filter(None, map(background_work, here)))) > 1:
            return True
    return False


def header(rounds):
    """The machine, the versions and the changes."""
    first = rounds[0]["header"]
    facts = {"model": "Model", "cpu": "CPU", "gpu": "GPU", "screen": "Screen", "kernel": "Kernel", "mesa": "Mesa",
             "power_profile": "Power profile", "brightness_pct": "Brightness, %",
             "battery_health_pct": "Battery health, %", "battery_cycles": "Battery cycles"}
    entries, skipped, versions = {}, {}, {}
    for one in rounds:
        entries.update(one["header"]["entries"])
        skipped.update(one["header"]["skipped"])
        for entry, about in one["header"]["entries"].items():
            versions.setdefault(entry, {})[about["version"]] = None
    lines = []
    for entry, seen in versions.items():
        if len(seen) > 1:
            lines += [f"**More than one version of {entry} in these files: {'; '.join(seen)}.**", ""]
    lines += ["| | |", "| --- | --- |"]
    shown = {**first["machine"], "power_profile": per_part(rounds, power_profile)}
    levels = dimming(rounds)
    for key, name in facts.items():
        lines.append(f"| {name} | {shown[key] if shown.get(key) is not None else 'not known'} |")
        if key == "power_profile" and any(level is not None for level in levels):
            lines.append(f"| Panel dimming by the driver | {tell_dimming(levels)} |")
    if any(background_work(one["header"]) for one in rounds):
        lines.append(f"| The system's background work | {per_part(rounds, background_work)} |")
    lines += ["", "## Who, and what was changed", ""]
    for entry in ORDER:
        if entry in entries:
            about = entries[entry]
            lines.append(f"- **{entry}**: {'; '.join(versions[entry])}"
                         + (f". It {about['note']}." if about.get("note") else ""))
            lines += [f"  - left out of {label(one)}: {first_line(one['header']['skipped'][entry])}"
                      for one in rounds if entry in one["header"]["skipped"]]
            if entry not in ("driftwm-again", "driftwm-tip"):
                lines += [f"  - {CORRECTED.get(change['what'], change['what'])}: {change['why']}"
                          for change in about["changes"]]
        elif entry in skipped:
            lines.append(f"- **{entry}**: left out, {first_line(skipped[entry])}")
    lines += ["", "Windows counted a second time because something disturbed them: "
              + ", ".join(f"{one['repeats']} in {label(one)}" for one in rounds) + "."]
    blank = next((one["header"]["console_blank_s"] for one in rounds if one["header"].get("console_blank_s")), None)
    if blank:
        lines += ["", f"The kernel turns the console dark after {blank} s without a key."]
    # A battery wears: no other machine for that. The profile may differ
    # between two parts.
    may_differ = ("battery_health_pct", "battery_cycles", "power_profile")
    if len({json.dumps([one["header"]["machine"].get(key) for key in facts if key not in may_differ])
            for one in rounds}) > 1 or differ_within_a_part(rounds):
        lines += ["", "The machine was not the same, or not set the same, in every round; the first is shown."]
    if told := unequal_dimming(rounds):
        lines += ["", told]
    return [*lines, ""]


def went_wrong(rounds):
    def who(line):
        return line["entry"] + (" with X11 off" if line.get("purpose") == "no-x11" else "")

    lines = []
    for one in rounds:
        where = f"- {label(one)}"
        for trouble in one["troubles"]:
            scene = f", {trouble['scene']}" if trouble.get("scene") else ""
            said = first_line(trouble.get("reason") or trouble.get("text"))
            lines.append(f"{where}, {who(trouble)}{scene}: {said}")
        lines += [f"{where}, {who(sample)}, {sample['scene']}, attempt {sample['attempt']}: "
                  f"{', '.join(sample['disturbed'])}" for sample in one["samples"] if sample["disturbed"]]
    return ["What went wrong:", "", *lines, ""] if lines else []


def render(paths):
    """Markdown for the results files of one or more rounds."""
    rounds = [load(path) for path in paths]
    useful = [one for one in rounds if one["header"] and not one["broken"]]
    short = any(one["header"]["short"] for one in useful)
    lines = ["# Wayland compositors compared" + (" (shortened run, not comparable)" if short else ""), ""]
    for one in rounds:
        if one not in useful:
            lines += [f"Left out: {one['name']}, broken off ({one['broken']}).", ""]
    if not useful:
        return "\n".join([*lines, "No complete round."]) + "\n"
    lines += header(useful)
    for part, title in TITLES.items():
        here = [one for one in useful if one["header"]["part"] == part]
        if not here:
            continue
        lines += [f"## {title}", ""]
        if any(dimming(here)):
            lines += [DIMMED_LINE, ""]
        for one in here:
            if one["header"]["no_display"]:
                lines += [f"{label(one)} could not read the display: {one['header']['no_display']}. "
                          "Its mode was checked at the start of each visit only.", ""]
        for one in here:
            judged = controls(one)
            if judged:
                lines += [f"Controls in {label(one)}:", "", *judged, ""]
        if part != "controls":
            lines += ["One round, no spread: shows big waste only." if len(here) == 1 else
                      f"{len(here)} rounds. driftwm's number is the middle one of its rounds; everybody else's is that "
                      "plus the middle one of the differences within each round, or that difference alone where it "
                      "missed a round. No test yet of what counts as equal.",
                      "In brackets: the difference to driftwm. driftwm-again is the same program a second time, so its "
                      "difference is the size of nothing.", ""]
            if part == "battery":
                if len(here) > 1:
                    lines += ["Behind the colon: the battery watts of each round, in the order of the files.", ""]
                lines += [NOISE_LINE, ""]
            chosen, notes = [readings(one) for one in here], Notes()
            # The file with the most scenes gives their order.
            for scene in dict.fromkeys(scene for one in sorted(here, key=lambda one: -len(one["header"]["scenes"]))
                                       for scene in one["header"]["scenes"]):
                having = [(one, found) for one, found in zip(here, chosen) if scene in one["header"]["scenes"]]
                lines += scene_table(scene, *zip(*having), notes)
                if len(having) < len(here):
                    lines[-1:] = [f"- This scene is only in {', '.join(label(one) for one, _ in having)}.", ""]
            lines += memory_table(here, chosen)
            if any(one["values"][metric] is not None for found in chosen for one in found.values() for metric in MEMORY):
                lines += [MEMORY_LINE, ""]
            if any(one["values"].get("chip_w") is not None for found in chosen for one in found.values()):
                lines += [CHIP_LINE, ""]
            lines += [f"[{index}] {line}  " for index, line in enumerate(notes.lines, 1)]
            lines.append("")
        lines += went_wrong(here)
    return "\n".join(lines)
