"""One `bench run` or `bench night`, from the checks to the machine put back;
and `doctor`."""

import contextlib
import json
import os
import random
import signal
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path

from benchlib import checks, counters, helper, rig, undo
from benchlib.undo import Failed, call, say

RESULTS = Path.home() / ".local/share/driftwm-bench"
VIDEO = Path.home() / ".cache/driftwm-bench/video.webm"
OTHERS = ("sway", "niri", "hyprland", "gnome", "umbriel")
MAINS_ONLY = ("umbriel",)
SPARE = 20 * 60  # what a round may take beyond its estimate
NIGHT_LOG = RESULTS / "night.log"

LOOK = 1.0  # between two looks at the charger and the dimming
STEADY = 20.0  # without dimming, until it is taken to stay off
DIMMED = 90.0  # until a round starts all the same

POWER_OFF = ("/usr/bin/systemctl", "--no-ask-password", "poweroff")
OFF_AFTER = 120.0
OFF_AGAIN = 10.0
OFF_TRIES = 300.0
JOBS = 30 * 60.0  # what the jobs that start again may take before the machine goes
AT_WORK = "condition,start-pre,start,start-post"  # activating, but not a service that waits for its next try
PUT_BACK = 120.0  # what putting the settings back may take before the machine goes
CHARGER_IN = "the charger is in"

signalled = None  # the name of the signal that somebody stopped this with


@dataclass
class Done:
    """What became of a round. `reason` says why it does not count, and
    `lasting` that the next one would end the same way."""
    what: str
    reason: str = None
    lasting: bool = False
    failures: dict = field(default_factory=dict)  # by entry


@dataclass
class Report:
    ended: str = None  # why the run did not get to its end
    rounds: list = field(default_factory=list)
    unplugging: bool = False  # a night has asked for the charger to come out
    root: helper.Helper = None
    timers: list = field(default_factory=list)  # the user's, that it stops
    all_back: bool = False

    def well(self):
        return not self.ended and self.all_back and not any(done.reason for done in self.rounds)

    def why(self):
        """Why the run did not get to its end, even if its last round counts;
        else why that round does not count, if it does not."""
        last = self.rounds[-1] if self.rounds else None
        return self.ended or (f"{last.what} does not count: {last.reason}" if last and last.reason else None)


def clock(when):
    return time.strftime("%H:%M", time.localtime(when))


def ask(question):
    try:
        return input(question)
    except EOFError:
        return ""


def make_video():
    """The same 60 s for everybody: made once, then kept."""
    if VIDEO.exists():
        return
    say("making the test video, once; this takes a few minutes")
    VIDEO.parent.mkdir(parents=True, exist_ok=True)
    part = VIDEO.with_suffix(".part")
    source = "testsrc2=size=1920x1080:rate=30:duration=60"
    try:
        subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-f", "lavfi", "-i", source,
                        "-c:v", "libvpx-vp9", "-b:v", "4M", "-deadline", "realtime", "-cpu-used", "5", "-row-mt", "1",
                        "-pix_fmt", "yuv420p", "-f", "webm", str(part)], check=True)
    except (OSError, subprocess.CalledProcessError) as error:
        raise Failed(f"the test video: {error}") from None
    part.replace(VIDEO)


def available(names):
    """What the test user can start, as (name, yes or no, version or reason)."""
    from benchlib import compositor

    path = os.environ.get("PATH", "")
    os.environ["PATH"] = checks.RIG_PATH
    try:
        return [(name, *compositor.available(name)) for name in names]
    finally:
        os.environ["PATH"] = path


def choose(part, binary, tip, night=False):
    """The entries of a round, and the driftwm build of those that have one."""
    binaries = {"driftwm": binary}
    if part == "controls":
        return ["driftwm"], binaries
    binaries["driftwm-again"] = binary
    if tip:
        binaries["driftwm-tip"] = tip
    elif not night:
        say("left out: driftwm-tip, no --tip given")
    entries = list(binaries)
    for name, usable, reason in available(name for name in OTHERS if part == "rest" or name not in MAINS_ONLY):
        if usable:
            entries.append(name)
        else:
            say(f"left out: {name}, {reason}")
    return entries + ["console"] * (part == "battery"), binaries


HERE = (("login", checks.login), ("other logins", checks.other_logins))


def basics(part):
    return [
        *HERE,
        ("charger", lambda: checks.charger(part)),
        ("display", checks.screens),
        ("programs", checks.programs),
        ("disk", checks.disk),
    ]


def refused(pairs):
    """All the reasons in one text, empty when there is none."""
    reasons = [f"refused, {what}: {reason}" for what, reason in checks.failures(pairs) if reason]
    for reason in reasons:
        say(reason)
    return "; ".join(reasons)


def still_here():
    """Goes on only while the owner is here and nowhere else. The screen may
    take a moment to come back after a round."""
    end = time.monotonic() + undo.ARRIVE
    while reasons := [f"{what}: {reason}" for what, reason in checks.failures(HERE) if reason]:
        if time.monotonic() > end:
            raise Failed(reasons[0])
        time.sleep(0.2)


def unplugged():
    """The charger has to be out, and the battery has to have noticed."""
    def out():
        power = counters.battery(undo.ROOT)
        return not power["online"] and power["status"] == "Discharging"

    if not out():
        say("pull the charger out now; the round starts by itself")
        while not out():
            still_here()
            time.sleep(LOOK)
        say("the charger is out")


def undimmed():
    """Waits until the driver's dimming stays off, and says what holds now."""
    panel = counters.panel(undo.ROOT)
    if panel["panel_power_savings"] is None:
        return
    say(f"waiting for the panel dimming to stay off, {DIMMED:g} s at most")
    end, since = time.monotonic() + DIMMED, None
    while (now := time.monotonic()) < end:
        panel = counters.panel(undo.ROOT)
        since = (since or now) if panel["panel_power_savings"] == 0 else None
        if since and now - since >= STEADY:
            break
        time.sleep(LOOK)
    level = panel["panel_power_savings"]
    say(f"power profile {counters.active_profile() or 'unknown'}, "
        f"panel dimming {f'level {level}' if level else 'off'}, "
        f"light {panel['actual_brightness']} of {panel['brightness']}")
    if level:
        say("the panel dimming stays on; the round starts all the same, and the table says so")


def asleep():
    """How long this machine has slept since it booted, in seconds."""
    return time.clock_gettime(time.CLOCK_BOOTTIME) - time.clock_gettime(time.CLOCK_MONOTONIC)


def slept(before):
    return "the machine slept" if asleep() > before + 1 else None


def spoiled(part, asleep_before):
    """The reason to break a round off, if there is one."""
    if reason := slept(asleep_before):
        return reason
    power = counters.battery(undo.ROOT)
    if part == "battery" and power["online"]:
        return "the charger came back"
    if part == "battery" and checks.low(power):
        return f"the battery is below {checks.LOWEST:.0%}"
    if part != "battery" and power["online"] is False:
        return "the charger went out"
    return None


def root_ended():
    """Why a round may have run with the system's background work and the
    panel dimming back; None while the part with root's rights is up."""
    for last in (False, True):
        try:
            return None if undo.helper_state() == "active" else "the part with root's rights ended"
        except Failed as error:
            # One answer that did not come must not cost the night.
            if last:
                return f"whether the part with root's rights still runs is not known: {error}"
            time.sleep(LOOK)


def brief(text, most=200):
    """For a reason that can hold all a program wrote. The results keep it."""
    line = next(iter(str(text).strip().splitlines()), "")
    return line if len(line) <= most else f"{line[:most].rstrip()}..."


def failures(results):
    """The first reason of each entry that has one in a round's results. A
    build that the test user cannot start is in the header alone."""
    found = {}
    for line in results.splitlines():
        try:
            row = json.loads(line)
            if row["kind"] == "header":
                found.update(row.get("skipped", {}))
            if row["kind"] == "failure":
                found.setdefault(row["entry"], row["reason"])
        except (ValueError, KeyError, TypeError):
            continue
    return found


def one_round(plan, binaries, video, folder, sudo=False, rehearsal=False):
    """Runs a round and fetches its results."""
    from benchlib import inner

    what = "the rehearsal" if rehearsal else f"round {plan['round']}"
    if plan["part"] == "battery":
        unplugged()
    if sudo:
        if ended := root_ended():
            raise Failed(ended)
        if plan["part"] == "battery":
            undimmed()
    still_here()
    plan["ends_at"] = time.time() + inner.estimate(plan)
    rig.stage(binaries, video, plan)
    say(f"{what}: leave the machine alone until {clock(plan['ends_at'])}")
    undo.note_rig(undo.STARTING)
    asleep_before = asleep()
    pid, invocation = rig.start()
    reason = "it was interrupted"
    try:
        undo.note_rig(invocation)
        # A round can end between waking up and the next look.
        reason = rig.wait(pid, lambda: spoiled(plan["part"], asleep_before)) or slept(asleep_before)
    finally:
        try:
            if reason:
                rig.stop()
            rig.wait_until_down()
            results = rig.run("results", 90)
        except (Failed, OSError) as error:
            raise Failed(f"{reason}; {error}" if reason else str(error)) from None
        # Not while it ran: that would be in the measurement.
        ended = root_ended() if sudo else None
        reason = ended or reason or rig.verdict(results)
        name = "rehearsal" if rehearsal else f"{'broken' if reason else 'round'}-{plan['round']}"
        path = folder / f"{name}.jsonl"
        try:
            undo.write_durably(path, results)
        except OSError as error:
            lost = (f"the results of {what} cannot be saved here ({error.strerror}); "
                    f"until the next run, {rig.HERE / 'rig-run'} results prints them")
            raise Failed(f"{reason}; {lost}" if reason else lost) from None
        say(f"{what} does not count: {reason}" if reason else f"{what} is done")
        say(f"results: {path}")
    # One left out on purpose is in the header too, but did not fail here.
    failed = {entry: why for entry, why in failures(results).items() if entry not in plan.get("left_out", {})}
    # A sleep that is over does not spoil the next one.
    return Done(what, reason, bool(ended or reason and spoiled(plan["part"], asleep())), failed)


def rehearse(plan, binaries, folder):
    """A short round while the owner is still here, for what would fail all
    night. Returns the entries to leave out, with the reasons."""
    say("first a rehearsal, with the charger still in")
    done = one_round(plan, binaries, VIDEO, folder, sudo=True, rehearsal=True)
    if done.reason:
        raise Failed(f"the rehearsal broke off: {done.reason}")
    if not done.failures:
        return {}
    left_out = {entry: f"failed in the rehearsal: {reason}" for entry, reason in done.failures.items()}
    told = "; ".join(f"{entry} {brief(reason)}" for entry, reason in left_out.items())
    if not any(entry.startswith("driftwm") for entry in done.failures):
        say(told)
        if ask(f"Go on without {', '.join(done.failures)}? Type yes: ").strip() == "yes":
            return left_out
    raise Failed(told)


def run(part, binary, tip, short, rounds, round_wh, sudo):
    report = Report()
    carry_out(report, part, binary, tip, short, rounds, round_wh, sudo)
    return report.well()


def carry_out(report, part, binary, tip, short, rounds, round_wh, sudo, night=False):
    """Writes into `report` what became of it, for a caller that has to know
    even when this raises."""
    for path in filter(None, (binary, tip)):
        if not os.access(path, os.X_OK) or not path.is_file():
            report.ended = f"refused: {path} is not a program"
            say(report.ended)
            return
    pairs = basics(part)
    if part == "battery":
        needed = checks.ROUND_WH if round_wh is None else round_wh
        pairs.append(("charge", lambda: checks.charge(rounds, needed)))
    if night:
        pairs.append(("other users", checks.other_users))
    if sudo:
        pairs.append(("checkout", helper.checkout))
    # The question about USB comes last, when the answer is still worth it.
    if reasons := refused(pairs) or refused([("USB", lambda: checks.usb(ask=ask))]):
        report.ended = reasons
        return

    from benchlib import inner

    entries, binaries = choose(part, binary, tip, night)
    plans = [{"part": part, "round": number, "seed": random.SystemRandom().randrange(2**32), "short": short,
              "entries": entries, "battery_controls": part == "battery" and number == 1, "ends_at": None,
              "background_stopped": sudo}
             for number in range(1, rounds + 1)]
    rehearsal = {**plans[0], "part": "rest", "round": 0, "short": True, "battery_controls": False, "rehearsal": True,
                 "entries": [entry for entry in entries if entry != "console"]}
    longest = max(inner.estimate(plan) for plan in plans) + SPARE
    limit = rig.time_limit()
    if longest > limit:
        report.ended = (f"refused, rig: a round can take {longest / 60:.0f} min and the rig stops a run after "
                        f"{limit / 60:.0f}: driftwm-rig-setup install --max-run 3h")
        say(report.ended)
        return

    total = sum(inner.estimate(plan) for plan in [*plans, *[rehearsal] * night])
    end = time.time() + total
    say(f"{part}, {', '.join(entries)}; ends at about {clock(end)}, "
        f"in {total / 60:.0f} min")
    if night:
        say("save your work: when the rounds are over, this turns the laptop off, also with --short")
    if not sudo:
        for when, unit in checks.timers_due(end):
            say(f"{unit} will fire at {clock(when)} (`bench doctor` says how to pause it)")

    held, begun = [], False
    folder = RESULTS / f"{time.strftime('%Y%m%d-%H%M%S')}-{part}"
    try:
        held.append(rig.lock())
        held.append(rig.stay_awake())
        if sudo:
            report.root = helper.Helper()
        video = None
        if part == "battery":
            make_video()
            video = VIDEO
        # The password and the video take their time, and without the charger
        # the profile to go back to would be another one.
        if reasons := refused([("charger", lambda: checks.charger(part))]):
            report.ended = reasons
            return
        changes = undo.wanted(part)
        report.timers = [entry["name"] for entry in changes if entry["setting"] == "timer"]
        begun = True
        undo.begin(changes, rig.HERE)
        undo.apply(changes)
        for name, value in counters.machine(undo.ROOT).items():
            print(f"    {name}: {value}")
        if night:
            left_out = rehearse(rehearsal, binaries, folder)
            for plan in plans:
                plan["entries"] = [entry for entry in entries if entry not in left_out]
                plan["left_out"] = left_out
            report.unplugging = True
        for plan in plans:
            done = one_round(plan, binaries, video, folder, sudo)
            report.rounds.append(done)
            if done.reason and (done.lasting or not night):
                report.ended = f"stopped: {done.reason}"
                break
    except (Failed, OSError) as error:
        report.ended = f"stopped: {error}"
        say(report.ended)
    except KeyboardInterrupt as signal_name:
        report.ended = f"stopped: {signal_name or 'SIGINT'}"
        say(report.ended)
    finally:
        # The rest can take until the next login, and a laptop has to sleep
        # when its lid closes before that.
        for hold in held:
            hold.release()
        # First, as restore() can wait for a login on screen.
        try:
            if report.root:
                report.root.release()
        except KeyboardInterrupt:
            # The guard does the rest, as for a signal during restore().
            begun = False
            raise
        finally:
            if begun:
                # On battery nobody may come before it is empty.
                report.all_back = undo.restore(PUT_BACK if report.unplugging and not signalled else None)
                if part == "battery" and not night:
                    say("the charger can go back in")


def described(error):
    """An exception that nobody foresaw needs its type to make sense."""
    known = isinstance(error, (Failed, undo.Broken, OSError))
    return str(error) if known else f"{type(error).__name__}: {error}"


def name_left(report):
    """Says in one place what is not put back, or may not be. A failure to
    find out must not keep the laptop on."""
    left = []
    try:
        left += undo.still_changed()
    except undo.Broken as error:
        say(error)
    except Exception as error:
        left.append(f"perhaps Wi-Fi, Bluetooth, power profile, brightness and your timers ({described(error)})")
    try:
        if report.root:
            left += report.root.left()
    except Exception as error:
        left.append(f"perhaps the system's services and the panel dimming ({described(error)})")
    if left:
        report.all_back = False
        say(f"not put back: {', '.join(left)}. The next login, `bench restore` or a reboot brings it back.")


def elsewhere():
    """Unsaved work may be in another login. Not being able to ask is no
    reason to let the battery run empty."""
    for check in (checks.other_logins, checks.other_users):
        with contextlib.suppress(Exception):
            if reason := check():
                return reason
    return None


def show(manager, units, *names):
    """These properties of each unit."""
    asked = [part for name in ("Id", "ActiveState", *names) for part in ("-p", name)]
    # Without a unit it would show the manager itself.
    told = call("systemctl", *manager, "show", *asked, *units).strip() if units else ""
    return [dict(line.partition("=")[::2] for line in unit.splitlines()) for unit in told.split("\n\n") if unit]


def triggered(manager, timers):
    """The services that these timers have started since they came back, and
    that still run. A job of type `simple` has the state of a daemon, but a
    daemon from before the run has started earlier."""
    back = [timer for timer in show(manager, timers, "Triggers", "ActiveEnterTimestampMonotonic")
            if timer["ActiveState"] == "active"]
    since = min((int(timer["ActiveEnterTimestampMonotonic"]) for timer in back), default=0)
    services = {unit for timer in back for unit in timer["Triggers"].split() if unit.endswith(".service")}
    return [service["Id"] for service in show(manager, sorted(services), "SubState", "InactiveExitTimestampMonotonic")
            if service["ActiveState"] == "active" and service["SubState"] != "exited"
            and int(service["InactiveExitTimestampMonotonic"]) >= since]


def jobs(report):
    """The services at work, by name: a timer that comes back starts at once
    what it missed. A failure to ask keeps nobody waiting."""
    found = []
    stopped = [unit for unit in report.root.units if unit.endswith(".timer")] if report.root else []
    for manager, timers in (((), stopped), (("--user",), report.timers)):
        with contextlib.suppress(Exception):
            found += undo.list_units(*manager, "list-units", "--type=service", f"--state={AT_WORK}")
        with contextlib.suppress(Exception):
            found += triggered(manager, timers)
    return ", ".join(dict.fromkeys(found))


def spare():
    """Whether the battery can bear a job. One that cannot be read must not
    run empty over it."""
    with contextlib.suppress(Exception):
        power = counters.battery(undo.ROOT)
        return power["charge_now_uah"] >= checks.LOWEST * power["charge_full_uah"]
    return False


def kept_on():
    """What somebody here did to keep the laptop on."""
    # Asked too, as an exception raised inside a __del__ goes nowhere.
    if signalled:
        return f"stopped: {signalled}"
    with contextlib.suppress(Exception):
        if counters.battery(undo.ROOT)["online"]:
            return CHARGER_IN
    return None


def turn_off(report):
    """Turns the machine off after a while; returns why not."""
    global signalled
    stays = kept_on() or elsewhere()
    if (why := report.why()) and not stays:
        say(brief(why))
    name_left(report)
    if stays:
        return stays
    say(f"The laptop turns itself off in {OFF_AFTER / 60:g} minutes. Ctrl+C or the charger keeps it on.")
    off, last, told = time.monotonic() + OFF_AFTER, None, None
    jobs_end = off + JOBS
    while True:
        if stays := kept_on():
            return stays
        if time.monotonic() >= off:
            running = None if last else jobs(report)
            # Last, as each of the others can take a while.
            if stays := elsewhere() or kept_on():
                return stays
            if running:
                if time.monotonic() < jobs_end and spare():
                    if running != told:
                        say(f"waiting for {running} to finish, {JOBS / 60:g} minutes at most")
                        told = running
                    off = time.monotonic() + OFF_AGAIN
                    continue
                say(f"the laptop goes off although this still runs: {running}")
            last = last or time.monotonic() + OFF_TRIES
            # The shutdown sends its own, maybe before the call returns, and
            # they are nobody's wish. Without a shutdown they are somebody's.
            came = []
            handlers = {number: signal.signal(number, lambda got, _frame: came.append(signal.Signals(got).name))
                        for number in (signal.SIGTERM, signal.SIGHUP)}
            try:
                call(*POWER_OFF)
                say("turning off")
                return None
            except Exception as error:
                for number, handler in handlers.items():
                    signal.signal(number, handler)
                if came:
                    signalled = came[0]
                reason = described(error)
                if time.monotonic() >= last:
                    return f"it could not be turned off: {reason}"
                if reason != told:
                    say(f"turning off did not work, trying for {OFF_TRIES / 60:g} minutes: {reason}")
                    told = reason
                off = time.monotonic() + OFF_AGAIN
        time.sleep(LOOK)


def night(binary, short, rounds, round_wh):
    """Battery rounds while the owner sleeps. Once the charger was asked to
    come out, every end that nobody made by hand turns the laptop off: on
    battery, one left on runs empty. Else the last line says why it is on."""
    undo.log = NIGHT_LOG
    report, stays = Report(), None
    try:
        try:
            if undo.clear_leftover():
                carry_out(report, "battery", binary, None, short, rounds, round_wh, sudo=True, night=True)
            else:
                report.ended = "refused: an earlier run is not put back yet"
        except Exception as error:
            say(described(error))
            report.ended = report.ended or f"stopped: {described(error)}"
        for done in report.rounds:
            say(f"{done.what} {f'does not count: {brief(done.reason)}' if done.reason else 'counts'}")
            if not done.reason:
                for entry, reason in done.failures.items():
                    say(f"    but {entry} failed in it: {brief(reason)}")
        try:
            undo.name_paused()
        except Exception as error:
            say(f"whether what you paused by hand runs again is not known: {described(error)}")
        if report.unplugging and not signalled:
            stays = turn_off(report)
            if not stays:
                return report.well()
    except KeyboardInterrupt:
        if undo.UNDO.exists():
            say(f"{undo.UNIT} puts the rest back, or `bench restore`")
    if signalled:
        stays = f"stopped: {signalled}"
    reasons = [brief(reason).rstrip(".") for reason in (report.why(), stays) if reason]
    if len(reasons) == 2 and (reasons[1] in reasons[0] or stays == CHARGER_IN and "the charger" in reasons[0]):
        reasons.pop()
    say(f"{'; '.join(reasons)}. The laptop stays on.")
    return report.well()


def catch_signals():
    """All of them end a run the same way, so that the settings come back. A
    second one during that leaves the rest to the guard."""
    def stop(number, _frame):
        global signalled
        # Kept here too: a failure on the way out can take the exception's place.
        signalled = signal.Signals(number).name
        raise KeyboardInterrupt(signalled)

    for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(number, stop)


def doctor():
    well = True
    pairs = [("rig", lambda: rig.time_limit() and None), *basics("battery"),
             ("charge", lambda: checks.charge(1, checks.ROUND_WH)), ("USB", checks.usb)]
    for what, reason in checks.failures(pairs):
        say(f"{'NO  ' if reason else 'ok  '} {what}{f': {reason}' if reason else ''}")
        well = well and not reason
    for name, usable, about in available(OTHERS):
        say(f"{'ok  ' if usable else 'NO  '} {name}: {about}")
    checks.background()
    return well
