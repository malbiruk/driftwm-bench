"""One round on the test screen: the visits in random order, each scene
measured, every number on disk at once."""

import fcntl
import json
import os
import random
import re
import signal
import sys
import time
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path

from . import clients, compositor, counters, drm, table

TERMINALS = [partial(clients.Terminal, name=f"bench-term-{number}") for number in (1, 2, 3)]
CLOCK = partial(clients.Terminal, name="bench-clock",
                # A wait in bash itself, not sleep: a program started every
                # second is work too. It waits on a pipe that never has data:
                # the terminal is for the size check's question.
                command=("bash", "-c", "exec {tick}<> <(:); while printf '\\r%(%T)T' -1; do read -rt 1 -u $tick; done"))
VIDEO = partial(clients.Video, name="bench-video", fullscreen=False)
# In the free strip beside it. Alone on the screen, the video may go to the
# display as it is, and a compositor that does so has nothing to draw.
BESIDE = partial(clients.Terminal, name="bench-beside", size=(300, 450))
SCENES = {
    "empty": [],
    "terminals": TERMINALS,
    "terminals-clock": [*TERMINALS, CLOCK],
    "video": [VIDEO],
    "video-beside": [VIDEO, BESIDE],
    "video-fullscreen": [partial(clients.Video, name="bench-video", fullscreen=True)],
}


def probe(*options):
    return [lambda running: clients.Probe(running, "bench-square", *options)]


SCENES.update({"square-still": probe(), "square-1": probe("--toggle", "1"), "square-60": probe("--toggle", "60"),
               "white": probe("--fullscreen", "--colour", "ffffff"),
               "black": probe("--fullscreen", "--colour", "000000")})
# New pictures a second, where a scene makes any.
RATES = {"terminals-clock": 1, "video": clients.Video.RATE, "video-beside": clients.Video.RATE,
         "video-fullscreen": clients.Video.RATE, "square-1": 1, "square-60": 60}


@dataclass(frozen=True)
class Step:
    """Seconds to let a scene settle, to count, and to watch its frames."""
    scene: str
    settle: float
    window: float
    frames: float = 0


@dataclass(frozen=True)
class Visit:
    entry: str
    steps: tuple
    purpose: str = "measure"


REST = (Step("empty", 45, 60, 15), Step("terminals-clock", 20, 60, 15))
# 150 s of counting, 45 s from one window to the next: the battery gauge
# lags by up to 25 s.
BATTERY = (Step("empty", 75, 150, 15), Step("terminals", 30, 150, 15), Step("video", 30, 150, 15),
           Step("video-beside", 30, 150, 15), Step("video-fullscreen", 30, 150, 15))
# In the rehearsal alone, so that a player or a place that is wrong shows
# before the owner goes.
REHEARSED = Step("video-beside", 20, 60, 15)
WITHOUT_X11 = (Step("empty", 45, 30),)
CONTROLS = (Step("square-still", 45, 60, 15), Step("square-1", 20, 60, 15), Step("square-60", 20, 60, 15),
            Step("square-still", 20, 60, 15))
BATTERY_CONTROLS = (Step("square-still", 45, 75), Step("square-60", 30, 75), Step("square-still", 30, 75),
                    Step("white", 30, 75), Step("black", 30, 75))
CONSOLE = (Step("empty", 60, 150),)
WARM_UP = (Step("video", 60, 150),)
# Starting, stopping and cooling down, beside what the steps take.
OVERHEAD = 20
TICK = 5
REFRESH = 60
OUTSIDE_LIMIT = 1.0
MIB = 2**20
# Each costs minutes of battery.
MOST_REPEATS = 4
MODE_LIMIT = 5
ANSWER_LIMIT = 5
# The kernel can still hold the display for the compositor before.
BUSY = r"Device or resource busy|os error 16|EBUSY"
BUSY_WAIT = 3
BUSY_TRIES = 4


def schedule(plan):
    """The round's visits. `short` is for the VM: a tenth of every time."""
    part, entries = plan["part"], [entry for entry in plan["entries"] if entry != "console"]
    if part == "controls":
        visits = [Visit("driftwm", CONTROLS, "controls")]
    else:
        random.Random(f"{plan['seed']}-{plan['round']}").shuffle(entries)
        steps = BATTERY if part == "battery" else (*REST, REHEARSED) if plan.get("rehearsal") else REST
        visits = []
        for entry in entries:
            visits.append(Visit(entry, steps))
            path = compositor.binary(entry)
            if path and compositor.has_capability(path):
                visits.append(Visit(entry, tuple(Step(step.scene, 15, 30) for step in steps), "gpu"))
            if part == "battery" and entry == "driftwm":
                visits.append(Visit(entry, WITHOUT_X11, "no-x11"))
        if "console" in plan["entries"]:
            visits = [Visit("console", CONSOLE), *visits, Visit("console", CONSOLE)]
        if part == "battery":
            first = "driftwm" if "driftwm" in entries or not entries else entries[0]
            visits.insert(0, Visit("driftwm", BATTERY_CONTROLS, "controls") if plan.get("battery_controls")
                          else Visit(first, WARM_UP, "warm-up"))
    if plan.get("short"):
        visits = [replace(visit, steps=tuple(
            Step(step.scene, max(3, step.settle / 10), max(5, step.window / 10), step.frames and 3)
            for step in visit.steps)) for visit in visits]
    return visits


def seconds_of(visits):
    return sum(OVERHEAD + sum(step.settle + step.window + step.frames for step in visit.steps) for visit in visits)


def estimate(plan):
    """Seconds the round takes."""
    return seconds_of(schedule(plan))


class Broken(Exception):
    """The round is worth nothing any more."""


class Stopped(BaseException):
    """Somebody stopped the unit. Not an Exception: no visit may take it for
    a failure of its own and go on."""


class Console:
    """The text console, through the descriptor systemd opened: the device
    can belong to somebody else once a compositor has had it."""
    KDSETMODE, KD_TEXT = 0x4B3A, 0

    def __init__(self):
        self.fd = 0 if os.isatty(0) else None

    def say(self, *lines):
        print(*lines, sep="\n", flush=True)
        if self.fd is None:
            return
        try:
            # A compositor that died can leave the console in graphics mode.
            fcntl.ioctl(self.fd, self.KDSETMODE, self.KD_TEXT)
        except OSError:
            pass
        try:
            # No cursor: its blinking is drawn too.
            os.write(self.fd, ("\033[?25l\033[2J\033[H" + "\r\n".join(lines)).encode())
        except OSError:
            self.fd = None


def open_display(card):
    """(the display, None) or (None, why not). The user's right to the node
    comes with the session, a moment after its first process."""
    if card is None:
        return None, "no connected display"
    deadline = time.monotonic() + 10
    while True:
        try:
            return drm.Display(f"/dev/dri/{card}"), None
        except OSError as error:
            if time.monotonic() > deadline:
                return None, f"/dev/dri/{card}: {error}"
            time.sleep(0.2)


def describe(mode):
    return f"{mode['width']}x{mode['height']} at {mode['refresh']:g} Hz"


def is_wanted(mode, slack=1):
    return (mode["width"], mode["height"]) == clients.SCREEN and abs(mode["refresh"] - REFRESH) <= slack


def exact_refresh(modes):
    """The display's own rate for the wanted mode, or None when its modes are
    not known. One of the compositors counts 59.5 as 60 and makes up a mode
    when there is none."""
    fitting = [mode["refresh"] for mode in modes if is_wanted(mode, slack=0.49)]
    if modes and not fitting:
        raise Broken(f"the display has no {'x'.join(map(str, clients.SCREEN))} at {REFRESH} Hz, only "
                     + ", ".join(dict.fromkeys(map(describe, modes))))
    return min(fitting, key=lambda rate: abs(rate - REFRESH), default=None)


def misfit(scene, rate, seconds):
    """The mark for a count of pictures that does not fit the scene."""
    wanted = RATES.get(scene)
    # A count can miss the first picture or the last.
    if wanted is None or rate is None or abs(rate - wanted) <= 0.1 * wanted + 1.5 / seconds:
        return []
    return [("frames_s", f"{rate:g} new pictures a second, the scene makes {wanted}")]


def derive(before, after, ticks, scope, driver):
    """(values, reasons, detail) of one window. A value is None exactly when
    it has a reason."""
    seconds = after["time"] - before["time"]
    values, reasons, detail = {}, {}, {}

    def give(name, value, reason=None, digits=3):
        values[name] = None if value is None else round(value, digits)
        if value is None:
            reasons[name] = reason

    def share(nanoseconds):
        return nanoseconds / (seconds * 1e7)

    amps = [(tick["current_ua"], tick["voltage_uv"]) for tick in ticks]
    if not ticks or any(tick["status"] != "Discharging" for tick in ticks):
        give("battery_w", None, "not running on battery")
    elif not all(current and volts for current, volts in amps):
        give("battery_w", None, "the battery gauge gives no current or voltage")
    else:
        give("battery_w", sum(current * volts for current, volts in amps) / len(amps) / 1e12)
    chip = [tick["chip_w"] for tick in ticks]
    known = bool(chip) and None not in chip
    give("chip_w", sum(chip) / len(chip) if known else None, "no power sensor on the chip")

    if after["compositor"] is None:
        for name in ("cpu_pct", "wakeups_s", "gpu_pct", "memory_mib", "graphics_mib"):
            give(name, None, "no compositor")
    else:
        spent = counters.work_between(before["compositor"], after["compositor"])
        nobody = "no thread was there at both ends"
        give("cpu_pct", share(spent["ns"]) if spent["stayed"] else None, nobody, 4)
        give("wakeups_s", spent["switches"] / seconds if spent["stayed"] else None, nobody, 2)
        detail["cpu_from"] = spent["from"]
        names = after["compositor"]["names"]

        def by_name(amounts, digits):
            found = {}
            for pid, amount in amounts.items():
                name = names.get(pid) or str(pid)
                found[name] = found.get(name, 0) + amount
            return {name: round(amount, digits) for name, amount in sorted(found.items(), key=lambda item: -item[1])}

        detail["processes"] = by_name({pid: share(used) for pid, used in spent["by"].items()}, 4)
        engines, reason = counters.gpu_between(before["gpu"], after["gpu"])
        drawing = next((name for name in ("gfx", "render") if name in (engines or {})), None)
        give("gpu_pct", share(engines[drawing]) if drawing else None, reason or "no engine called gfx or render", 4)
        hidden = {**before["gpu"]["hidden"], **after["gpu"]["hidden"]}
        if hidden:
            detail["gpu_hidden"] = sorted(set(hidden.values()))
        for name, reading, (held, reason) in (
                ("memory", after["memory"], counters.memory_held(after["memory"])),
                ("graphics", after["gpu"], counters.graphics_held(after["gpu"]))):
            give(f"{name}_mib", None if held is None else sum(held.values()) / MIB, reason, 1)
            detail[name] = {"processes": by_name({pid: amount / MIB for pid, amount in (held or {}).items()}, 1),
                            "left_out": sorted(set(counters.left_out(reading, names).values()))}
        detail["memory"]["swap_untold"] = round(after["memory"]["swap_untold"] / MIB, 1)
        drawn = after["gpu"]["memory"].values()
        if values["graphics_mib"] is not None and after["gpu"]["own"] not in [client["pid"] for client in drawn]:
            detail["graphics"]["left_out"].append("the compositor's own process, of which the GPU driver reports none")
        regions = {}
        for client in drawn:
            for region, amount in client["regions"].items():
                regions[region] = regions.get(region, 0) + amount / MIB
        detail["graphics"].update({"from": sorted({f"drm-{client['from']}" for client in drawn}), "clients": len(drawn),
                                   "regions": {region: round(amount, 1) for region, amount in regions.items() if amount}})
    kernel, shown, tool = (share(counters.work_between(before[name], after[name])["ns"])
                           for name in ("kernel", "clients", "tool"))
    give("kernel_pct", kernel)
    give("deep_idle_pct", counters.deep_idle_between(before["idle"], after["idle"], seconds), "no cpuidle counters", 2)
    known = None not in (before["interrupts"], after["interrupts"])
    give("gpu_interrupts_s", (after["interrupts"] - before["interrupts"]) / seconds if known else None,
         f"no interrupt named {driver} in /proc/interrupts" if driver else "no display driver known", 2)
    others = counters.outside(before["cgroups"], after["cgroups"], scope, seconds)
    no_scope = "no session scope in the control groups"
    give("outside_pct", others["pct"] if others else None, no_scope)
    give("watcher_pct", others["watcher_pct"] if others else None, no_scope)
    if others:
        detail["outside"] = others["top"]
    # What the session used and no list of threads showed: processes that came
    # and went inside the window.
    known = None not in (before["scope"], after["scope"])
    seen = (values["cpu_pct"] or 0) + shown + tool
    give("unseen_pct", (after["scope"] - before["scope"]) / (seconds * 1e4) - seen if known else None, no_scope)
    return values, reasons, detail


def disturbances(values, ticks, light):
    """What else happened. `light` is the panel the round compares under,
    however still another one stands; None while that is not known."""
    found = []
    if (values["outside_pct"] or 0) > OUTSIDE_LIMIT:
        found.append(f"other programs used {values['outside_pct']:.1f} % of a core")
    step = (light["max_brightness"] or 0) / 100 if light else 0
    for name, what, slack in (("brightness", "the brightness", step), ("actual_brightness", "the light", step),
                              ("panel_power_savings", "the driver's own dimming", 0)):
        seen = [tick[name] for tick in ticks if tick[name] is not None]
        if light and light[name] is not None and seen:
            far = max(seen, key=lambda value: abs(value - light[name]))
            if abs(far - light[name]) > slack:
                found.append(f"{what} was {far}, not {light[name]} as under the first compositor")
    if len({tick["online"] for tick in ticks}) > 1:
        found.append("the charger changed")
    return found


class Round:
    def __init__(self, plan, folder, session, scope):
        self.plan, self.folder, self.session, self.scope = plan, Path(folder), session, scope
        self.results = open(self.folder / "results.jsonl", "w")
        self.sensors, self.console = counters.Sensors(), Console()
        self.tick = 1 if plan.get("short") else TICK
        self.card, self.connector = counters.display_card()
        self.driver = counters.card_driver(self.card)
        self.display, self.no_display, self.refresh = None, "not opened", None
        self.light = self.rest = self.scene = None
        self.repeats = 0
        self.blank = counters.number("/sys/module/kernel/parameters/consoleblank")
        self.ending = False
        # The compositor of the visit, while one runs.
        self.running = None

    def write(self, kind, durable=True, **fields):
        """A line of the results; flushed, which is enough against a kill,
        and made durable unless `durable` is false."""
        self.results.write(json.dumps({"kind": kind, "at": round(time.time(), 1), **fields}) + "\n")
        self.results.flush()
        if durable:
            os.fsync(self.results.fileno())

    def run(self):
        self.console.say("driftwm bench: looking at the machine")
        self.display, self.no_display = open_display(self.card)
        about, skipped = {}, dict(self.plan.get("left_out", {}))
        for entry in dict.fromkeys(self.plan["entries"]):
            found, version = compositor.available(entry)
            if not found:
                skipped[entry] = version
                continue
            description = {} if entry == "console" else compositor.describe(entry)
            about[entry] = {"version": version, "changes": description.get("changes", []),
                            "note": description.get("note"), "memory_note": description.get("memory_note")}
        visits = [visit for visit in schedule(self.plan) if visit.entry not in skipped]
        self.write("header", **{key: self.plan.get(key)
                                for key in ("part", "round", "seed", "short", "background_stopped")},
                   machine=counters.machine(), console_blank_s=self.blank, entries=about, skipped=skipped,
                   order=[visit.entry for visit in visits], no_display=self.no_display,
                   scenes=list(dict.fromkeys(
                       step.scene for visit in visits if visit.purpose == "measure" for step in visit.steps)))
        connector = counters.connector_id(self.card, self.connector)
        if self.display and connector is not None:
            self.refresh = exact_refresh(self.display.modes(connector))
        if all(visit.entry == "console" for visit in visits):
            raise Broken("nothing to measure: " + ", ".join(f"{entry}, {why}" for entry, why in skipped.items()))
        for number, visit in enumerate(visits):
            left = max(seconds_of(visits[number:]), (self.plan.get("ends_at") or 0) - time.time())
            words = {"measure": visit.entry}.get(visit.purpose, f"{visit.entry} ({visit.purpose})")
            self.console.say(
                f"driftwm bench: {self.plan['part']}, round {self.plan['round']}", "",
                f"next: {words}, {number + 1} of {len(visits)}",
                f"about {left / 60:.0f} minutes left, until "
                + time.strftime("%H:%M", time.localtime(time.time() + left)),
                "", "Do not touch the machine: no key, no lid, no charger.")
            self.visit(visit)

    def cool(self):
        """Until the chip is near the lowest temperature seen so far."""
        start, limit = time.monotonic(), 10 if self.plan.get("short") else 180
        while True:
            now = self.sensors.chip_temperature()
            if now is None:
                return
            self.rest = min(now, self.rest or now)
            if now <= self.rest + 3 or time.monotonic() - start > limit:
                return
            time.sleep(2)

    def visit(self, visit):
        self.cool()
        self.scene = None
        if visit.entry == "console":
            for step in visit.steps:
                self.step(visit, step, None)
            return
        try:
            self.start(visit)
            for step in visit.steps:
                self.step(visit, step, self.running)
        except Broken:
            raise
        except Exception as error:
            self.failed(visit, self.running, error)
        finally:
            # After a signal main() stops it, once the end line is written.
            if self.running and not self.ending:
                self.stop(visit)

    def start(self, visit):
        """The visit's compositor, up and in the wanted mode. One that finds
        the GPU busy gets another try."""
        busy = []
        for number in range(1, BUSY_TRIES + 1):
            running = self.running = compositor.Compositor(visit.entry, self.folder / "visit", self.session,
                                                           self.connector, self.refresh, copy=visit.purpose == "gpu",
                                                           without_x11=visit.purpose == "no-x11")
            try:
                running.start(clients.outputs)
                self.need_mode(running)
            except compositor.Failed as error:
                # Read before the stop, which can take the log with it.
                said = busy_line(running.log())
                if said:
                    busy.append({"try": number, "reason": str(error), "log": said})
                if number == BUSY_TRIES or not said:
                    if number > 1:
                        self.write("note", entry=visit.entry, text=f"the GPU was busy, and try {number} failed too",
                                   busy=busy)
                    raise
            else:
                if number > 1:
                    self.write("note", entry=visit.entry, text=f"the GPU was busy, it started at try {number}",
                               busy=busy)
                return
            self.stop(visit)
            time.sleep(BUSY_WAIT)

    def stop(self, visit):
        said, self.running = self.running.stop(), None
        if said:
            self.write("note", entry=visit.entry, text=said)

    def failed(self, visit, running, error):
        reason = str(error)
        if not isinstance(error, (compositor.Failed, clients.Failed)):
            reason = f"{type(error).__name__}: {reason}"
        print(f"{visit.entry}, {self.scene or 'its start'} failed: {reason}", flush=True)
        self.write("failure", entry=visit.entry, purpose=visit.purpose, scene=self.scene, reason=reason,
                   every_attempt=isinstance(error, clients.WrongSize), log=running.log_tail() if running else None)

    def need_mode(self, running):
        deadline = time.monotonic() + MODE_LIMIT
        while True:
            found = clients.outputs(running.env, 5) or []
            if len(found) == 1 and is_wanted(found[0]) and found[0]["scale"] == 1:
                return
            if time.monotonic() > deadline:
                raise compositor.Failed(f"wanted one output of {'x'.join(map(str, clients.SCREEN))} at {REFRESH} Hz "
                                        f"and scale 1, got {found}")
            time.sleep(0.5)

    def step(self, visit, step, running):
        self.scene, started = step.scene, []
        try:
            # One after the other: where windows can't be placed, a later one
            # can cover an earlier one, and which comes later must not depend
            # on how fast a program starts.
            for start in SCENES[step.scene]:
                started.append(start(running))
                started[-1].wait_shown()
            self.settle(step, running, started)
            # No earlier: a power profile for the battery dims a while after
            # the charger is out, and the text console is lit in its own way.
            if running and not self.light:
                self.light = counters.panel()
            for attempt in (1, 2):
                fields = self.window(running, started, step.window, again=attempt > 1)
                # Another try can't help while the panel stays as it is now.
                final = (attempt == 2 or not fields["disturbed"] or self.repeats == MOST_REPEATS
                         or visit.purpose in ("warm-up", "no-x11")
                         or bool(disturbances({"outside_pct": None}, fields["ticks"][-1:], self.light)))
                rate, reason = self.frames(step.frames)
                ask_each(started, lambda client: client.after_counts())
                fields["values"]["frames_s"] = rate
                if rate is None:
                    fields["reasons"]["frames_s"] = reason
                fields["marks"] += self.look_at_mode(running) + misfit(step.scene, rate, step.frames)
                if visit.purpose in table.ONLY:
                    fields.update({part: {key: fields[part][key] for key in table.ONLY[visit.purpose]
                                          if key in fields[part]} for part in ("values", "reasons")})
                if visit.purpose == "no-x11" and (
                        found := list(filter(table.is_x11, fields["detail"]["memory"]["processes"]))):
                    raise clients.Failed(f"X11 is off in its config, but {', '.join(found)} ran")
                if visit.purpose != "warm-up":
                    self.write("sample", entry=visit.entry, purpose=visit.purpose, scene=step.scene, attempt=attempt,
                               **fields)
                if final:
                    break
                self.settle(step, running, started)
        except clients.Failed as error:
            if running:
                time.sleep(0.5)
                running.need_alive()
            # One that ended is told as such, whatever it looked like then.
            # A wrong size comes from one that answered, and outweighs it.
            if not isinstance(error, clients.WrongSize):
                try:
                    self.need_alive(None, started)
                except clients.Failed as ended:
                    error = ended
            self.failed(visit, running, error)
        finally:
            # When the unit stops there is no time to wait for each.
            if not self.ending:
                for client in started:
                    client.ask_to_stop()
                for client in started:
                    client.stop()

    def settle(self, step, running, started):
        """From its start or its last attempt, whose size questions make the
        terminals draw."""
        settled = time.monotonic() + step.settle
        while (left := settled - time.monotonic()) > 0:
            time.sleep(min(1, left))
            self.need_alive(running, started)

    def need_alive(self, running, started):
        if running:
            running.need_alive()
        for client in started:
            client.need_alive()

    def frames(self, seconds):
        """(new pictures a second, None) or (None, why not)"""
        if not seconds:
            return None, "not counted in this scene"
        return self.display.frames(seconds) if self.display else (None, self.no_display)

    def look_at_mode(self, running):
        """Marks. A display that is off, or lit by a compositor in another
        mode, fails the scene."""
        if not self.display:
            return []
        _, mode = self.display.lit()
        if mode is None:
            raise clients.Failed("the display was off")
        if running and not is_wanted(mode):
            raise clients.Failed(f"the display was at {describe(mode)}")
        return [] if is_wanted(mode) else [(None, f"the console ran at {describe(mode)}")]

    def window(self, running, started, seconds, again=False):
        """Count for `seconds`. In between nothing runs but a tick now and
        then, whose own cost is not the compositor's. `again` for the second
        window of a scene, which is one more repeat."""
        ask_each(started, lambda client: client.begin())
        before = self.read(running)
        self.repeats += again
        start, ticks, count = time.monotonic(), [], max(1, round(seconds / self.tick))
        for number in range(1, count + 1):
            time.sleep(max(0, start + number * seconds / count - time.monotonic()))
            ticks.append({"t": round(time.monotonic() - start, 1), **self.sensors.tick()})
            if self.plan["part"] == "battery" and ticks[-1]["online"]:
                raise Broken("the charger came back")
            self.need_alive(running, started)
            for client in started:
                client.tick()
        after = self.read(running, last=True)
        # One that hangs uses nothing, which reads like the best of them all.
        if running and clients.outputs(running.env, ANSWER_LIMIT) is None:
            raise clients.Failed(f"it did not answer on its Wayland socket within {ANSWER_LIMIT} s")
        values, reasons, detail = derive(before, after, ticks, self.scope, self.driver)
        said = ask_each(started, lambda client: client.end())
        marks = [(None, text) for client in started for text in client.marks]
        if running and detail["cpu_from"] == "processes":
            marks.append(("wakeups_s", "those of threads that came and went are missing"))
        if values.get("gpu_pct") is not None and "gpu_hidden" in detail:
            marks.append(("gpu_pct", f"leaves out what the kernel hides: {'; '.join(detail['gpu_hidden'])}"))
        for name in ("memory", "graphics"):
            if values[f"{name}_mib"] is not None and detail[name]["left_out"]:
                marks.append((f"{name}_mib", f"leaves out {'; '.join(detail[name]['left_out'])}"))
        if values["memory_mib"] is not None and detail["memory"]["swap_untold"] >= 1:
            marks.append(("memory_mib", "shared memory in swap may be missing: the kernel does not tell its part"))
        if not running and self.blank:
            marks.append((None, f"the kernel turns the console dark after {self.blank} s without a key"))
        return {"values": values, "reasons": reasons, "detail": detail, "clients": said, "marks": marks,
                "ticks": ticks, "disturbed": disturbances(values, ticks, self.light)}

    def read(self, running, last=False):
        """Every counter, the second time in reverse. Each span lies within
        the one before: the session's total holds all of its processes', the
        tool's holds the reading of the others, and the compositor's comes
        nearest to the window. Memory is read once, after all that counts."""
        pids, client_pids = self.session.split()
        readers = {
            "memory": lambda: counters.memory(pids, running.pid) if running and last else None,
            "cgroups": counters.cgroups,
            "kernel": lambda: counters.work(
                pid for pid, process in counters.processes().items() if process["kernel"]),
            "idle": counters.idle_states,
            "interrupts": lambda: counters.interrupts(self.driver),
            "gpu": lambda: counters.gpu(pids, running.pid) if running else None,
            "scope": lambda: counters.usage(self.scope),
            "tool": lambda: counters.work([os.getpid()]),
            "clients": lambda: counters.work(client_pids),
            "compositor": lambda: counters.work(pids) if running else None,
            "time": time.monotonic,
        }
        order = reversed(readers) if last else readers
        return {name: readers[name]() for name in order}


def busy_line(log):
    """What a log says of a busy GPU, without colours and cut to a sane length,
    or None."""
    found = re.search(rf".{{0,200}}({BUSY}).{{0,100}}", re.sub(r"\x1b\[[0-9;]*m", "", log))
    return found and found.group(0).strip()


def ask_each(started, ask):
    """{name: ask(client)} of every client. Of their failures a known wrong
    size comes first, as it voids the scene."""
    said, failures = {}, []
    for client in started:
        try:
            said[client.name] = ask(client)
        except clients.Failed as failure:
            failures.append(failure)
    if failures:
        raise next((failure for failure in failures if isinstance(failure, clients.WrongSize)), failures[0])
    return said


def main(folder):
    plan = json.loads(Path(folder, "plan.json").read_text())
    scope = counters.own_cgroup()
    if not re.search(r"(^|/)session-[^/]+\.scope$", scope):
        sys.exit(f"not in a login session of its own but in {scope or 'the top control group'}")
    session = compositor.Session(partial(compositor.session_pids, scope))
    this = Round(plan, folder, session, scope)

    def stop(number, _):
        for name in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
            signal.signal(name, signal.SIG_IGN)
        this.ending = True
        raise Stopped(f"stopped by signal {number}")

    for name in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
        signal.signal(name, stop)
    try:
        try:
            this.run()
        finally:
            # A signal from here on would cut the ending short; one that
            # comes in this block still ends the round as any other.
            for name in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
                signal.signal(name, signal.SIG_IGN)
    except BaseException as error:
        known = isinstance(error, (Broken, Stopped))
        left = None
        try:
            # The unit kills what is left 5 s after its signal, and an fsync
            # on a busy disk can take longer: it comes last.
            this.write("end", durable=False, ok=False,
                       reason=str(error) if known else f"{type(error).__name__}: {error}")
        finally:
            try:
                try:
                    if this.running:
                        left = this.running.stop(grace=0.5, limit=1.5)
                finally:
                    # The signal can have cut a compositor's stop in two.
                    session.sweep(1)
                if left:
                    this.write("note", durable=False, entry=this.running.name, text=left)
            finally:
                os.fsync(this.results.fileno())
        if not known:
            raise
        # Why it ended is in the results. With an exit status the rig's unit
        # would be listed as failed until root resets it.
        return 0
    this.write("end", ok=True, repeats=this.repeats)
    this.console.say("driftwm bench: this round is done")
    return 0
