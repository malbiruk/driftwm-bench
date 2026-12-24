"""Readers of /proc and sysfs, and the difference between two readings.

Each takes the root of the tree it reads, so a saved one works too. A source
that is missing or makes no sense gives None, never 0."""

import json
import os
import re
import subprocess
from pathlib import Path

PF_KTHREAD = 0x00200000
NS_PER_TICK = 10**9 // os.sysconf("SC_CLK_TCK")
CGROUPS = "sys/fs/cgroup"
BUS_LIMIT = 2


def text(path):
    try:
        return Path(path).read_text(errors="replace").strip()
    except OSError:
        return None


def number(path):
    try:
        return int(text(path))
    except (TypeError, ValueError):
        return None


def supplies(root):
    """(battery, chargers): the machine's own; a wireless mouse's battery says
    scope Device."""
    battery, chargers = None, []
    for supply in sorted(Path(root, "sys/class/power_supply").glob("*")):
        if text(supply / "scope") == "Device":
            continue
        if text(supply / "type") == "Battery":
            battery = battery or supply
        elif (supply / "online").exists():
            chargers.append(supply)
    return battery, chargers


def battery(root=Path("/")):
    supply, chargers = supplies(root)
    online = [number(charger / "online") for charger in chargers]
    online = [value for value in online if value is not None]
    reading = {"present": supply is not None, "status": None,
               "online": any(online) if online else None, "current_ua": None, "voltage_uv": None,
               "charge_now_uah": None, "charge_full_uah": None, "charge_full_design_uah": None,
               "cycles": None}
    if supply is None:
        return reading
    volts = number(supply / "voltage_now")

    def charge(name):
        # Some gauges count energy and power instead of charge and current.
        value = number(supply / f"charge_{name}")
        energy = number(supply / f"energy_{name}")
        if value is None and energy is not None and volts:
            value = energy * 1_000_000 // volts
        return value

    current = number(supply / "current_now")
    power = number(supply / "power_now")
    if current is None and power is not None and volts:
        current = power * 1_000_000 // volts
    reading.update(status=text(supply / "status"), voltage_uv=volts,
                   current_ua=None if current is None else abs(current),
                   charge_now_uah=charge("now"), charge_full_uah=charge("full"),
                   charge_full_design_uah=charge("full_design"), cycles=number(supply / "cycle_count"))
    return reading


def connector_id(card, connector, root=Path("/")):
    """The kernel's number for a connector, as the display's ioctls want it."""
    return number(Path(root, "sys/class/drm", f"{card}-{connector}", "connector_id"))


def display_card(root=Path("/")):
    """(card, connector) of the connected display, the built-in one first."""
    found = []
    for connector in sorted(Path(root, "sys/class/drm").glob("card*-*")):
        if text(connector / "status") == "connected":
            card, _, name = connector.name.partition("-")
            found.append((not name.startswith(("eDP", "LVDS", "DSI")), card, name))
    return min(found)[1:] if found else (None, None)


def card_driver(card, root=Path("/")):
    try:
        return os.path.basename(os.readlink(Path(root, "sys/class/drm", card or "none", "device/driver")))
    except OSError:
        return None


def machine(root=Path("/")):
    """What the results header says of the machine: never a serial, a host or
    a user name."""
    root = Path(root)
    card, connector = display_card(root)
    device = root / "sys/class/drm" / (card or "none") / "device"
    pci = [(text(device / name) or "").removeprefix("0x") for name in ("vendor", "device")]
    cpu = re.search(r"^model name\s*:\s*(.+)$", text(root / "proc/cpuinfo") or "", re.M)
    mesa = [path.name[len("libgallium-"):-len(".so")] for path in root.glob("usr/lib*/libgallium-*.so")]
    modes = (text(root / f"sys/class/drm/{card}-{connector}/modes") or "").split()
    power = battery(root)
    full, design = power["charge_full_uah"], power["charge_full_design_uah"]
    light = panel(root)
    dmi = [text(root / "sys/class/dmi/id" / name) for name in ("sys_vendor", "product_version", "product_name")]
    return {
        "model": " ".join(filter(None, dmi)) or (text(root / "proc/device-tree/model") or "").strip("\0") or None,
        "cpu": cpu.group(1) if cpu else None,
        "gpu": " ".join(filter(None, (card_driver(card, root), ":".join(pci) if all(pci) else None))) or None,
        "screen": " ".join([connector, *modes[:1]]) if connector else None,
        "kernel": text(root / "proc/sys/kernel/osrelease"),
        "mesa": sorted(mesa)[-1] if mesa else None,
        # Another tree than / is a copy, without a bus.
        "power_profile": text(root / "sys/firmware/acpi/platform_profile")
        or (active_profile() if root == Path("/") else None),
        "brightness_pct": percent(light["brightness"], light["max_brightness"]),
        "battery_health_pct": percent(full, design),
        "battery_cycles": power["cycles"],
    }


def active_profile():
    """What the power profile daemon has chosen, or None."""
    try:
        done = subprocess.run(
            ["busctl", "--system", "--json=short", "--auto-start=no", f"--timeout={BUS_LIMIT}", "get-property",
             "org.freedesktop.UPower.PowerProfiles", "/org/freedesktop/UPower/PowerProfiles",
             "org.freedesktop.UPower.PowerProfiles", "ActiveProfile"],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=BUS_LIMIT)
        return json.loads(done.stdout)["data"]
    except (OSError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError):
        return None


def percent(part, whole):
    return round(100 * part / whole, 1) if part is not None and whole else None


def panel(root=Path("/")):
    """Brightness as set, as lit, and the AMD driver's own dimming."""
    light = next(iter(sorted(Path(root, "sys/class/backlight").glob("*"))), Path(root, "nothing"))
    savings = next(iter(Path(root, "sys/class/drm").glob("card*-eDP-*/amdgpu/panel_power_savings")), None)
    return {"brightness": number(light / "brightness"), "actual_brightness": number(light / "actual_brightness"),
            "max_brightness": number(light / "max_brightness"),
            "panel_power_savings": number(savings) if savings else None}


class Sensors:
    """What the sampler reads at each tick. The files are looked for once: a
    tick should read a dozen files, not search sysfs."""

    def __init__(self, root=Path("/")):
        self.root = Path(root)
        chips = {}
        for chip in sorted(self.root.glob("sys/class/hwmon/hwmon*")):
            chips.setdefault(text(chip / "name"), chip)
        self.power = self.first([(chips.get("amdgpu"), "power1_average"), (chips.get("amdgpu"), "power1_input")])
        self.temperature = self.first([(chips.get(name), "temp1_input")
                                       for name in ("k10temp", "zenpower", "coretemp", "amdgpu")])
        self.fan = self.first([(chip, "fan1_input") for chip in chips.values()])

    @staticmethod
    def first(candidates):
        return next((chip / name for chip, name in candidates if chip and number(chip / name) is not None), None)

    def chip_temperature(self):
        """Degrees, or None."""
        value = number(self.temperature) if self.temperature else None
        return None if value is None else value / 1000

    def tick(self):
        reading = battery(self.root)
        light = panel(self.root)
        watts = number(self.power) if self.power else None
        return {**{key: reading[key] for key in ("status", "online", "current_ua", "voltage_uv", "charge_now_uah")},
                "chip_w": None if watts is None else watts / 1e6,
                "chip_c": self.chip_temperature(), "fan_rpm": number(self.fan) if self.fan else None,
                **{key: light[key] for key in ("brightness", "actual_brightness", "panel_power_savings")}}


def processes(root=Path("/")):
    """pid -> what stat_fields() finds. A process can be gone between the
    listing and the read."""
    found = {}
    for entry in os.listdir(Path(root, "proc")):
        if not entry.isdigit():
            continue
        fields = stat_fields(Path(root, "proc", entry, "stat"))
        if fields:
            found[int(entry)] = fields
    return found


def stat_fields(path):
    stat = text(path)
    if stat is None or ")" not in stat:
        return None
    # The name is in brackets and can hold any character, brackets too.
    fields = stat.rpartition(")")[2].split()
    try:
        return {"state": fields[0], "ppid": int(fields[1]), "sid": int(fields[3]),
                "kernel": bool(int(fields[6]) & PF_KTHREAD), "start": int(fields[19]),
                "ticks": int(fields[11]) + int(fields[12])}
    except (IndexError, ValueError):
        return None


def threads(pids, root=Path("/")):
    """(pid, tid, start time) -> (CPU nanoseconds, voluntary switches).
    schedstat counts nanoseconds; stat's clock ticks are too coarse for a
    compositor at rest. The start time tells a thread from a later one that
    was given its number."""
    found = {}
    for pid in pids:
        tasks = Path(root, "proc", str(pid), "task")
        try:
            tids = os.listdir(tasks)
        except OSError:
            continue
        for tid in tids:
            fields = stat_fields(tasks / tid / "stat")
            switches = re.search(r"^voluntary_ctxt_switches:\s*(\d+)$", text(tasks / tid / "status") or "", re.M)
            try:
                spent = int((text(tasks / tid / "schedstat") or "").split()[0])
            except (IndexError, ValueError):
                continue
            if fields and switches:
                found[pid, int(tid), fields["start"]] = (spent, int(switches.group(1)))
    return found


def work(pids, root=Path("/")):
    """{"threads", "processes": {(pid, start time): clock ticks}, "names"}. A
    process's total keeps what its ended threads used, which no list of
    threads shows."""
    pids = list(pids)
    stats = {pid: stat_fields(Path(root, "proc", str(pid), "stat")) for pid in pids}
    return {"threads": threads(pids, root),
            "processes": {(pid, stat["start"]): stat["ticks"] for pid, stat in stats.items() if stat},
            "names": {pid: text(Path(root, "proc", str(pid), "comm")) for pid in pids}}


def work_between(before, after):
    """{"ns", "by", "switches", "stayed", "from"} of the processes: what their
    threads used, new ones from their birth, that per pid, and how many
    threads were there at both ends. Where a process's own total knows of more
    than its threads, it counts instead, and "from" says so. A total is cut to
    whole ticks, user and system time apart: up to two ticks are no
    difference."""
    used, switches, stayed, source = {}, 0, 0, "threads"
    for key, (cpu, count) in after["threads"].items():
        cpu_before, count_before = before["threads"].get(key, (0, 0))
        used[key[0]] = used.get(key[0], 0) + cpu - cpu_before
        switches += count - count_before
        stayed += key in before["threads"]
    for key, ticks in after["processes"].items():
        own = (ticks - before["processes"].get(key, 0)) * NS_PER_TICK
        if own > used.get(key[0], 0) + 2 * NS_PER_TICK:
            used[key[0]], source = own, "processes"
    return {"ns": sum(used.values()), "by": used, "switches": switches, "stayed": stayed, "from": source}


def ended(process):
    stat = stat_fields(process / "stat")
    return stat is None or stat["state"] in "ZX"


def memory(pids, own=None, root=Path("/")):
    """{"bytes": {pid: RAM and swap}, "hidden": {pid: who}, "gone": [pid],
    "swap_untold": bytes, "own"}. A page that several processes have counts by
    the part of each. Of shared memory in swap the kernel tells no part, only
    that it is in Swap: "swap_untold", Swap beyond the parts told, is the most
    that can be missing."""
    reading = {"bytes": {}, "hidden": {}, "gone": [], "swap_untold": 0, "own": own}
    for pid in pids:
        process = Path(root, "proc", str(pid))
        try:
            rollup, who = (process / "smaps_rollup").read_text(), None
        except PermissionError:
            rollup, who = "", why_hidden(process)
        except OSError:
            rollup, who = "", None
        parts = {key: int(kib) * 1024 for key, kib in re.findall(r"^(Pss|SwapPss|Swap):\s*(\d+) kB$", rollup, re.M)}
        if len(parts) == 3:
            reading["bytes"][pid] = parts["Pss"] + parts["SwapPss"]
            reading["swap_untold"] += parts["Swap"] - parts["SwapPss"]
        elif ended(process):
            reading["gone"].append(pid)
        else:
            reading["hidden"][pid] = who or f"{text(process / 'comm')}, whose smaps_rollup cannot be read"
    return reading


def drm_memory(info):
    """({region: bytes}, spelling) of one client's fdinfo. Drivers differ in
    what they tell, and amdgpu tells the same under two names: the first
    spelling that is there counts, alone."""
    for spelling in ("resident", "memory", "total"):
        regions = {}
        for key, value in info.items():
            region = key.removeprefix(f"drm-{spelling}-")
            amount = re.fullmatch(r"(\d+)(?: ([KM])iB)?", value)
            # drm-total-cycles-* is time, not memory.
            if region != key and not region.startswith("cycles-") and amount:
                regions[region] = int(amount.group(1)) * {None: 1, "K": 2**10, "M": 2**20}[amount.group(2)]
        if regions:
            return regions, spelling
    return {}, None


def gpu(pids, own=None, root=Path("/")):
    """{"engines": {(device, client id, engine): nanoseconds}, "memory":
    {(device, client id): {"pid", "regions", "from"}}, "clients", "open",
    "hidden": {pid: who}, "gone": [pid], "own"}. One client can stand behind
    several descriptors, in several processes: the device and the client id
    name it once. `own` is the compositor's own process."""
    reading = {"engines": {}, "memory": {}, "clients": set(), "open": 0, "hidden": {}, "gone": [], "own": own}
    for pid in pids:
        process = Path(root, "proc", str(pid))
        try:
            fds = os.listdir(process / "fd")
        except PermissionError:
            if who := why_hidden(process):
                reading["hidden"][pid] = who
            else:
                reading["gone"].append(pid)
            continue
        except OSError:
            reading["gone"].append(pid)
            continue
        # A zombie's list can be read, and is empty.
        if not fds and ended(process):
            reading["gone"].append(pid)
        for fd in fds:
            try:
                if not os.readlink(process / "fd" / fd).startswith("/dev/dri/"):
                    continue
            except OSError:
                continue
            reading["open"] += 1
            info = dict(re.findall(r"^(drm-\S+):\s*(.+?)\s*$", text(process / "fdinfo" / fd) or "", re.M))
            if "drm-client-id" not in info:
                continue
            client = (info.get("drm-pdev"), info["drm-client-id"])
            reading["clients"].add(client)
            regions, spelling = drm_memory(info)
            if regions and (client not in reading["memory"] or pid == own):
                reading["memory"][client] = {"pid": pid, "regions": regions, "from": spelling}
            for key, value in info.items():
                engine = key.removeprefix("drm-engine-")
                amount = re.fullmatch(r"(\d+) ns", value)
                if engine != key and not engine.startswith("capacity-") and amount:
                    slot = (*client, engine)
                    reading["engines"][slot] = max(reading["engines"].get(slot, 0), int(amount.group(1)))
    return reading


def why_hidden(process):
    """Who the kernel hides the descriptors of from their user, and why: the
    reasons of its ptrace check, which status still shows. None for a process
    that is gone."""
    status = text(process / "status")
    if status is None:
        return None
    name, uids, gids, caps = (re.search(rf"^{key}:\s*(.*)$", status, re.M) for key in ("Name", "Uid", "Gid", "CapPrm"))
    name = name.group(1) if name else process.name
    if (uids and set(uids.group(1).split()) != {str(os.getuid())}
            or gids and set(gids.group(1).split()) != {str(os.getgid())}):
        return f"{name}, which runs as another user or group"
    if caps and int(caps.group(1), 16):
        return f"{name}, which holds capabilities its user does not"
    return f"{name}, which is marked undumpable"


def left_out(reading, names):
    """{pid: who} of the processes a reading lacks; `names` were read before."""
    gone = {pid: f"{names.get(pid) or f'process {pid}'}, which had ended" for pid in reading["gone"]}
    return {**reading["hidden"], **gone}


def memory_held(reading):
    """({pid: bytes}, None) or (None, why not)."""
    own = reading["own"]
    if own in reading["hidden"]:
        return None, f"the kernel hides the memory of {reading['hidden'][own]}"
    return (None, "the compositor had ended") if own in reading["gone"] else (reading["bytes"], None)


def graphics_held(reading):
    """({pid: bytes}, None) or (None, why not). A client counts for one
    process, the compositor's own if it is there."""
    own = reading["own"]
    if own in reading["hidden"]:
        return None, f"the kernel hides the GPU descriptors of {reading['hidden'][own]}"
    if own in reading["gone"]:
        return None, "the compositor had ended"
    if not reading["memory"]:
        if reading["clients"]:
            return None, "the GPU driver reports no memory"
        return None, "the GPU driver writes no usage to fdinfo" if reading["open"] else "no GPU device open"
    held = {}
    for client in reading["memory"].values():
        held[client["pid"]] = held.get(client["pid"], 0) + sum(client["regions"].values())
    return held, None


def gpu_between(before, after):
    """({engine: nanoseconds}, None) or (None, why not). A hidden helper is
    left out; the compositor's own process hidden leaves nothing."""
    own = after["hidden"].get(after["own"]) or before["hidden"].get(before["own"])
    if own:
        return None, f"the kernel hides the GPU descriptors of {own}"
    if not after["engines"]:
        if after["clients"]:
            return None, "the GPU driver reports no time per engine"
        return None, "the GPU driver writes no usage to fdinfo" if after["open"] else "no GPU device open"
    spent = {}
    for key, value in after["engines"].items():
        # The kernel lets a counter go backwards for a while.
        spent[key[2]] = spent.get(key[2], 0) + max(0, value - before["engines"].get(key, 0))
    return spent, None


def idle_states(root=Path("/")):
    """(cpu, number of the state) -> microseconds spent in it."""
    found = {}
    for state in Path(root, "sys/devices/system/cpu").glob("cpu[0-9]*/cpuidle/state[0-9]*"):
        spent = number(state / "time")
        if spent is not None:
            found[state.parts[-3], int(state.name[len("state"):])] = spent
    return found


def deep_idle_between(before, after, seconds):
    """Percent of the CPUs' time in the deepest state, or None."""
    both = before.keys() & after.keys()
    deepest = max((state for _, state in both), default=None)
    spent = [after[key] - before[key] for key in both if key[1] == deepest]
    return sum(spent) / (len(spent) * seconds * 1e4) if spent else None


def usage(path, root=Path("/")):
    """Microseconds of CPU a control group has used, or None."""
    found = re.search(r"^usage_usec (\d+)$", text(Path(root, CGROUPS, path, "cpu.stat")) or "", re.M)
    return int(found.group(1)) if found else None


def cgroups(root=Path("/")):
    """Path below the top -> microseconds of CPU, for every control group."""
    top = os.path.join(root, CGROUPS)
    found = {}
    for folder, _, _ in os.walk(top):
        spent = usage(folder)
        if folder != top and spent is not None:
            found[os.path.relpath(folder, top)] = spent
    return found


def own_cgroup(root=Path("/")):
    """The group this process is in, as a path below the top; "" at the top."""
    line = re.search(r"^0::/(.*)$", text(Path(root, "proc/self/cgroup")) or "", re.M)
    return line.group(1) if line else ""


def outside(before, after, scope, seconds, watcher="driftwm-rig-watch.service"):
    """What other programs used, in percent of a core: {"pct", "watcher_pct",
    "top": {group: pct}}, or None. A group's number holds its children's, and
    those of children that are gone."""
    if not scope or scope not in after:
        return None

    def share(path):
        return (after[path] - before.get(path, 0)) / (seconds * 1e4)

    watchers = [path for path in after if path.rsplit("/", 1)[-1] == watcher]
    total = sum(share(path) for path in after if "/" not in path)
    watched = sum(share(path) for path in watchers)
    parents = {path.rpartition("/")[0] for path in after}
    leaves = {path: round(share(path), 2) for path in after if path not in (*parents, *watchers, scope)}
    top = sorted((path for path in leaves if leaves[path] >= 0.05), key=leaves.get, reverse=True)[:5]
    return {"pct": round(total - share(scope) - watched, 3), "watcher_pct": round(watched, 3),
            "top": {path: leaves[path] for path in top}}


def interrupts(driver, root=Path("/")):
    """Interrupts of `driver` since boot on all CPUs, or None."""
    lines = (text(Path(root, "proc/interrupts")) or "").splitlines()
    if not driver or not lines:
        return None
    cpus, total = len(lines[0].split()), None
    for line in lines[1:]:
        words = line.replace(",", " ").split()
        if driver in words[cpus + 1:]:
            total = (total or 0) + sum(int(word) for word in words[1:cpus + 1] if word.isdigit())
    return total
