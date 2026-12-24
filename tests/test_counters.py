import ctypes
import errno
import os
import struct
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from benchlib import counters, drm  # noqa: E402

SCOPE = "user.slice/user-991.slice/session-c3.scope"


class Tree:
    """A root with just the files a test writes."""

    def __init__(self, root):
        self.root = root

    def put(self, path, content):
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(f"{content}\n")

    def task(self, pid, tid=None, cpu=0, switches=0, start=100, name="a", ppid=1, flags=0, schedstat=None,
             ticks=(0, 0), state="S"):
        base = f"proc/{pid}" if tid is None else f"proc/{pid}/task/{tid}"
        fields = [state, ppid, pid, pid, 0, 0, flags, 0, 0, 0, 0, *ticks, *[0] * 6, start, 0]
        self.put(f"{base}/stat", f"{tid or pid} ({name}) " + " ".join(map(str, fields)))
        self.put(f"{base}/status", f"Name:\t{name}\nvoluntary_ctxt_switches:\t{switches}\n"
                                   f"nonvoluntary_ctxt_switches:\t9")
        self.put(f"{base}/schedstat", f"{cpu} 5 7" if schedstat is None else schedstat)

    def descriptor(self, pid, fd, target="/dev/dri/renderD128", info=""):
        (self.root / f"proc/{pid}/fd").mkdir(parents=True, exist_ok=True)
        (self.root / f"proc/{pid}/fd/{fd}").symlink_to(target)
        self.put(f"proc/{pid}/fdinfo/{fd}", info)

    def battery(self, **files):
        for name, value in {"type": "Battery", "status": "Discharging", **files}.items():
            self.put(f"sys/class/power_supply/BAT0/{name}", value)

    def hwmon(self, number, name, **files):
        for file, value in {"name": name, **files}.items():
            self.put(f"sys/class/hwmon/hwmon{number}/{file}", value)

    def group(self, path, usage):
        self.put(f"sys/fs/cgroup/{path}/cpu.stat", f"usage_usec {usage}\nuser_usec 1")


@pytest.fixture
def tree(tmp_path):
    return Tree(tmp_path)


def test_battery_reads_current_and_charge(tree):
    tree.battery(current_now=-1200000, voltage_now=11500000, charge_now=3000000, charge_full=4000000,
                 charge_full_design=5000000, cycle_count=321)
    tree.put("sys/class/power_supply/AC/type", "Mains")
    tree.put("sys/class/power_supply/AC/online", "0")
    assert counters.battery(tree.root) == {
        "present": True, "status": "Discharging", "online": False, "current_ua": 1200000, "voltage_uv": 11500000,
        "charge_now_uah": 3000000, "charge_full_uah": 4000000, "charge_full_design_uah": 5000000, "cycles": 321}


def test_battery_that_counts_energy_gives_the_same_watts(tree):
    tree.battery(power_now=13800000, voltage_now=11500000, energy_now=34500000, energy_full=46000000)
    reading = counters.battery(tree.root)
    assert reading["current_ua"] * reading["voltage_uv"] / 1e12 == pytest.approx(13.8)
    assert reading["charge_now_uah"] * reading["voltage_uv"] / 1e12 == pytest.approx(34.5)


def test_missing_and_nonsense_give_none_never_zero(tree):
    assert set(counters.battery(tree.root).values()) == {False, None}
    tree.battery(current_now="garbage", voltage_now="")
    reading = counters.battery(tree.root)
    assert reading["present"] and reading["current_ua"] is None and reading["voltage_uv"] is None
    assert reading["online"] is None
    machine = counters.machine(tree.root)
    assert set(machine.values()) == {None}
    assert set(counters.Sensors(tree.root).tick().values()) == {"Discharging", None}


def test_a_wireless_mouse_is_not_the_battery(tree):
    tree.put("sys/class/power_supply/AAA/type", "Battery")
    tree.put("sys/class/power_supply/AAA/scope", "Device")
    assert counters.battery(tree.root)["present"] is False


def test_machine_says_no_serial(tree):
    for name, value in {"sys_vendor": "LENOVO", "product_version": "ThinkPad T14", "product_name": "21AH",
                        "product_serial": "SECRET", "board_serial": "SECRET"}.items():
        tree.put(f"sys/class/dmi/id/{name}", value)
    tree.put("proc/cpuinfo", "processor\t: 0\nmodel name\t: Some CPU\nSerial\t\t: SECRET")
    tree.put("sys/class/drm/card1-eDP-1/status", "connected")
    tree.put("sys/class/drm/card1-eDP-1/modes", "1920x1080\n1280x720")
    tree.put("sys/class/drm/card1/device/vendor", "0x1002")
    tree.put("sys/class/drm/card1/device/device", "0x1638")
    (tree.root / "sys/class/drm/card1/device/driver").symlink_to("../../bus/pci/drivers/amdgpu")
    tree.put("usr/lib64/libgallium-26.3.1.so", "")
    machine = counters.machine(tree.root)
    assert "SECRET" not in str(machine)
    assert (machine["model"], machine["cpu"], machine["gpu"], machine["screen"], machine["mesa"]) == (
        "LENOVO ThinkPad T14 21AH", "Some CPU", "amdgpu 1002:1638", "eDP-1 1920x1080", "26.3.1")


def test_the_built_in_display_comes_first(tree):
    for connector, status in {"card1-DP-1": "connected", "card1-eDP-1": "connected",
                              "card0-HDMI-A-1": "disconnected"}.items():
        tree.put(f"sys/class/drm/{connector}/status", status)
    assert counters.display_card(tree.root) == ("card1", "eDP-1")


def test_chip_power_falls_back_to_the_older_name(tree):
    tree.hwmon(0, "k10temp", temp1_input=41250)
    tree.hwmon(1, "amdgpu", power1_input=5500000, temp1_input=39000)
    tree.hwmon(2, "thinkpad", fan1_input=0)
    tick = counters.Sensors(tree.root).tick()
    assert (tick["chip_w"], tick["chip_c"], tick["fan_rpm"]) == (5.5, 41.25, 0)
    tree.hwmon(1, "amdgpu", power1_average=6000000)
    assert counters.Sensors(tree.root).tick()["chip_w"] == 6.0


def test_a_new_thread_counts_from_its_birth(tree):
    tree.task(10, 10, cpu=1000, switches=5)
    tree.task(10, 11, cpu=500, switches=2)
    before = counters.work([10, 99], tree.root)
    tree.task(10, 10, cpu=4000, switches=9)
    tree.task(10, 12, cpu=70, switches=1)
    # Thread 11 ended, and its number went to a new thread.
    tree.task(10, 11, cpu=30, switches=1, start=900)
    assert counters.work_between(before, counters.work([10], tree.root)) == {
        "ns": 3100, "by": {10: 3100}, "switches": 6, "stayed": 1, "from": "threads"}


def test_work_of_threads_that_are_gone_is_in_the_process_total(tree):
    """Two ticks, 20 ms, are what the kernel's rounding can make up."""
    def look(ticks, cpu):
        tree.task(10, ticks=ticks)
        tree.task(10, 10, cpu=cpu)
        return counters.work([10], tree.root)

    before = look((100, 50), 0)
    near = counters.work_between(before, look((101, 51), 1_000_000))
    assert (near["ns"], near["from"]) == (1_000_000, "threads")
    far = counters.work_between(before, look((170, 80), 1_000_000))
    assert (far["ns"], far["from"]) == (1_000_000_000, "processes")


def test_a_process_that_got_its_number_anew_starts_from_nothing(tree):
    tree.task(10, ticks=(500, 0))
    before = counters.work([10], tree.root)
    tree.task(10, ticks=(9, 1), start=700)
    assert counters.work_between(before, counters.work([10, 99], tree.root))["ns"] == 100_000_000


def test_a_thread_with_nonsense_in_it_is_left_out(tree):
    tree.task(10, 10, cpu=1000)
    tree.task(10, 11, schedstat="what")
    tree.task(10, 12, schedstat="")
    tree.put("proc/10/task/13/stat", "no brackets")
    assert [key[1] for key in counters.threads([10], tree.root)] == [10]


def test_a_process_name_may_hold_brackets_and_spaces(tree):
    tree.task(10, name="a) S 99 (b", ppid=7)
    tree.put("proc/uptime", "1 1")
    assert counters.processes(tree.root)[10]["ppid"] == 7


def test_gpu_counts_a_client_once_behind_several_descriptors(tree):
    info = ("pos:\t0\ndrm-driver:\tamdgpu\ndrm-client-id:\t{}\ndrm-pdev:\t0000:04:00.0\n"
            "drm-engine-gfx:\t{} ns\ndrm-engine-dec:\t0 ns\ndrm-engine-capacity-gfx:\t2\ndrm-memory-vram:\t5 KiB")
    tree.descriptor(10, 5, info=info.format(7, 1000))
    tree.descriptor(10, 6, target="/dev/dri/card1", info=info.format(7, 1000))
    tree.descriptor(11, 3, info=info.format(7, 1000))
    tree.descriptor(11, 4, info=info.format(8, 50))
    tree.descriptor(11, 9, target="/dev/null", info=info.format(9, 10**9))
    before = counters.gpu([10, 11, 404], root=tree.root)
    for path in ("10/fdinfo/5", "10/fdinfo/6", "11/fdinfo/3"):
        tree.put(f"proc/{path}", info.format(7, 5000))
    tree.put("proc/11/fdinfo/4", info.format(8, 60))
    spent, reason = counters.gpu_between(before, counters.gpu([10, 11], root=tree.root))
    assert reason is None
    assert spent == {"gfx": 4010, "dec": 0}


def test_a_gpu_counter_going_backwards_adds_nothing(tree):
    info = "drm-client-id:\t{}\ndrm-engine-gfx:\t{} ns"
    tree.descriptor(10, 5, info=info.format(1, 1000))
    tree.descriptor(10, 6, info=info.format(2, 1000))
    before = counters.gpu([10], root=tree.root)
    tree.put("proc/10/fdinfo/5", info.format(1, 400))
    tree.put("proc/10/fdinfo/6", info.format(2, 1700))
    assert counters.gpu_between(before, counters.gpu([10], root=tree.root)) == ({"gfx": 700}, None)


def test_gpu_time_that_cannot_be_known_says_why(tree):
    def why(pid):
        reading = counters.gpu([pid], root=tree.root)
        return counters.gpu_between(reading, reading)

    tree.descriptor(10, 5, info="drm-client-id:\t1\ndrm-driver:\tamdgpu")
    tree.descriptor(11, 5, info="pos:\t0\nflags:\t02100002")
    assert why(10) == (None, "the GPU driver reports no time per engine")
    assert why(11) == (None, "the GPU driver writes no usage to fdinfo")
    assert why(12) == (None, "no GPU device open")


def test_a_hidden_helper_is_left_out_and_the_hidden_compositor_leaves_nothing(tree, monkeypatch):
    """The kernel hides the descriptors of a process with other rights than
    its user's, or one marked undumpable; status still shows which."""
    me, group = os.getuid(), os.getgid()

    def status(pid, name, uid=me, caps=0):
        tree.put(f"proc/{pid}/status", f"Name:\t{name}\nUid:\t{me}\t{uid}\t{uid}\t{uid}\n"
                                       f"Gid:\t{group}\t{group}\t{group}\t{group}\nCapPrm:\t{caps:016x}")

    info = "drm-client-id:\t1\ndrm-engine-gfx:\t{} ns"
    tree.descriptor(10, 5, info=info.format(100))
    status(11, "fusermount3", uid=0)
    status(12, "sway", caps=1 << 23)
    status(13, "keeper")
    listdir = os.listdir

    def refuse(path):
        if Path(path).parent.name in ("11", "12", "13", "14"):
            raise PermissionError(path)
        return listdir(path)

    monkeypatch.setattr(os, "listdir", refuse)
    before = counters.gpu([10, 11], own=10, root=tree.root)
    tree.put("proc/10/fdinfo/5", info.format(300))
    assert counters.gpu_between(before, counters.gpu([10, 11], own=10, root=tree.root)) == ({"gfx": 200}, None)
    assert before["hidden"] == {11: "fusermount3, which runs as another user or group"}
    for pid, who in ((12, "sway, which holds capabilities its user does not"),
                     (13, "keeper, which is marked undumpable")):
        hidden = counters.gpu([10, pid], own=pid, root=tree.root)
        assert counters.gpu_between(before, hidden) == (None, f"the kernel hides the GPU descriptors of {who}")
    # One that ended after it was listed.
    assert counters.gpu([10, 14], root=tree.root)["hidden"] == {}


def rollup(pss, swap):
    return ("55d0c0a00000-7ffd1c3f9000 ---p 00000000 00:00 0    [rollup]\n"
            f"Rss:\t9000 kB\nPss:\t{pss} kB\nPss_Dirty:\t70 kB\nPss_Anon:\t60 kB\nPss_File:\t40 kB\n"
            f"Shared_Clean:\t800 kB\nSwap:\t900 kB\nSwapPss:\t{swap} kB\nLocked:\t0 kB")


def test_memory_is_the_share_in_ram_plus_the_share_in_swap(tree):
    tree.put("proc/10/smaps_rollup", rollup(100, 5))
    tree.put("proc/11/smaps_rollup", rollup(30, 0))
    reading = counters.memory([10, 11], own=10, root=tree.root)
    assert counters.memory_held(reading) == ({10: 105 * 1024, 11: 30 * 1024}, None)
    # Swap says 900 kB of each.
    assert reading["swap_untold"] == (895 + 900) * 1024


@pytest.fixture
def closed(tree, monkeypatch):
    """Processes 11 and 12 refuse their memory to their user."""
    read_text = Path.read_text

    def refuse(path, *args, **kwargs):
        if path.name == "smaps_rollup" and path.parent.name in ("11", "12"):
            raise PermissionError(path)
        return read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", refuse)
    me, group = os.getuid(), os.getgid()
    for pid, name, uid in ((11, "fusermount3", 0), (12, "keeper", me)):
        tree.task(pid, name=name)
        tree.put(f"proc/{pid}/status", f"Name:\t{name}\nUid:\t{me}\t{uid}\t{uid}\t{uid}\n"
                                       f"Gid:\t{group}\t{group}\t{group}\t{group}\nCapPrm:\t{0:016x}")
    tree.put("proc/10/smaps_rollup", rollup(100, 0))
    return tree


def test_a_helper_that_hides_its_memory_is_named(closed):
    reading = counters.memory([10, 11, 12], own=10, root=closed.root)
    assert (reading["hidden"], reading["gone"]) == (
        {11: "fusermount3, which runs as another user or group", 12: "keeper, which is marked undumpable"}, [])
    assert counters.memory_held(reading) == ({10: 100 * 1024}, None)


def test_a_hidden_compositor_has_no_memory_number(closed):
    reading = counters.memory([10, 12], own=12, root=closed.root)
    assert counters.memory_held(reading) == (None, "the kernel hides the memory of keeper, which is marked undumpable")


def test_a_process_that_had_ended_is_gone_not_hidden(tree):
    tree.task(10, state="Z")
    (tree.root / "proc/10/fd").mkdir()
    for read in (counters.memory, counters.gpu):
        reading = read([10, 404], root=tree.root)
        assert (reading["gone"], reading["hidden"]) == ([10, 404], {}), read.__name__


@pytest.mark.parametrize("held, graphics", [(counters.memory_held, False), (counters.graphics_held, True)])
def test_a_compositor_that_had_ended_has_no_number(tree, held, graphics):
    read = counters.gpu if graphics else counters.memory
    assert held(read([404], own=404, root=tree.root)) == (None, "the compositor had ended")


def test_a_living_process_without_both_numbers_is_named_never_zero(tree):
    tree.task(10, name="odd")
    tree.put("proc/10/comm", "odd")
    tree.put("proc/10/smaps_rollup", "Pss:\t100 kB")
    reading = counters.memory([10], root=tree.root)
    assert (reading["bytes"], reading["hidden"]) == ({}, {10: "odd, whose smaps_rollup cannot be read"})


@pytest.mark.parametrize("lines, regions, spelling", [
    ({"drm-total-vram": "9 MiB", "drm-memory-vram": "7 MiB", "drm-resident-vram": "5 MiB"},
     {"vram": 5 << 20}, "resident"),
    ({"drm-total-gtt": "9 KiB", "drm-memory-gtt": "7 KiB"}, {"gtt": 7 << 10}, "memory"),
    ({"drm-total-system0": "4096", "drm-total-stolen": "2 KiB", "drm-total-cycles-rcs": "123456"},
     {"system0": 4096, "stolen": 2048}, "total"),
    ({"drm-resident-memory": "1 MiB", "drm-shared-memory": "1 MiB"}, {"memory": 1 << 20}, "resident"),
    ({"drm-total-cycles-rcs": "123456", "drm-engine-gfx": "5 ns"}, {}, None),
])
def test_graphics_memory_is_read_under_one_spelling(lines, regions, spelling):
    assert counters.drm_memory(lines) == (regions, spelling)


def client(number, device="0000:04:00.0", kib=100):
    return (f"drm-driver:\tamdgpu\ndrm-client-id:\t{number}\ndrm-pdev:\t{device}\n"
            f"drm-resident-vram:\t{kib} KiB\ndrm-resident-gtt:\t1 KiB")


def test_a_clients_memory_counts_once_behind_descriptors_and_processes(tree):
    for pid, fd in ((10, 5), (10, 6), (11, 3)):
        tree.descriptor(pid, fd, info=client(7))
    tree.descriptor(11, 4, info=client(8, kib=10))
    reading = counters.gpu([10, 11], own=10, root=tree.root)
    assert counters.graphics_held(reading) == ({10: 101 * 1024, 11: 11 * 1024}, None)
    reading = counters.gpu([10, 11], own=11, root=tree.root)
    assert counters.graphics_held(reading) == ({11: 112 * 1024}, None)


def test_one_client_number_on_two_devices_is_two_clients(tree):
    tree.descriptor(10, 5, info=client(1))
    tree.descriptor(10, 6, info=client(1, device="0000:05:00.0"))
    assert counters.graphics_held(counters.gpu([10], root=tree.root)) == ({10: 202 * 1024}, None)


@pytest.mark.parametrize("info, reason", [
    (None, "no GPU device open"),
    ("pos:\t0", "the GPU driver writes no usage to fdinfo"),
    ("drm-client-id:\t1\ndrm-engine-gfx:\t5 ns", "the GPU driver reports no memory"),
])
def test_graphics_memory_that_cannot_be_known_says_why(tree, info, reason):
    tree.task(10)
    if info:
        tree.descriptor(10, 5, info=info)
    else:
        tree.descriptor(10, 5, target="/dev/null")
    assert counters.graphics_held(counters.gpu([10], root=tree.root)) == (None, reason)


def test_a_compositor_that_hides_its_descriptors_has_no_graphics_memory(tree, monkeypatch):
    tree.put("proc/10/status", "Name:\tsway\nCapPrm:\t0000000000800000")

    def refuse(path):
        raise PermissionError(path)

    monkeypatch.setattr(os, "listdir", refuse)
    assert counters.graphics_held(counters.gpu([10], own=10, root=tree.root)) == (
        None, "the kernel hides the GPU descriptors of sway, which holds capabilities its user does not")


def test_the_power_profile_comes_from_its_daemon(tmp_path, monkeypatch):
    """Where the firmware has none: a machine with a daemon of its own."""
    busctl = tmp_path / "busctl"
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")

    def says(script):
        busctl.write_text(f"#!/bin/sh\n{script}\n")
        busctl.chmod(0o755)
        return counters.active_profile()

    assert says("""echo '{"type":"s","data":"balanced"}'""") == "balanced"
    assert says("echo 'Failed to get property ActiveProfile'; exit 1") is None
    monkeypatch.setattr(counters, "BUS_LIMIT", 0.3)
    started = time.monotonic()
    assert says("exec sleep 5") is None
    assert time.monotonic() - started < 2


def test_deep_sleep_is_the_mean_of_the_cpus_there_at_both_ends(tree):
    def state(cpu, number, time):
        tree.put(f"sys/devices/system/cpu/cpu{cpu}/cpuidle/state{number}/time", time)

    for cpu in (0, 1, 2):
        for number in (0, 1, 10):
            state(cpu, number, 0)
    before = counters.idle_states(tree.root)
    state(0, 10, 9_000_000)
    state(1, 10, 8_000_000)
    state(1, 1, 1_000_000)
    state(2, 10, "nonsense")
    assert counters.deep_idle_between(before, counters.idle_states(tree.root), 10) == 85
    assert counters.deep_idle_between({}, {}, 10) is None


def test_outside_load_leaves_out_the_session_and_the_watcher(tree):
    watch = "system.slice/driftwm-rig-watch.service"
    for path in ("user.slice", "user.slice/user-991.slice", SCOPE, "system.slice", watch, "system.slice/dnf.service"):
        tree.group(path, 0)
    tree.put("sys/fs/cgroup/cpu.stat", "usage_usec 999999999")
    before = counters.cgroups(tree.root)
    for path, usage in {"user.slice": 800_000, "user.slice/user-991.slice": 800_000, SCOPE: 800_000,
                        "system.slice": 350_000, watch: 140_000, "system.slice/dnf.service": 200_000}.items():
        tree.group(path, usage)
    after = counters.cgroups(tree.root)
    others = counters.outside(before, after, SCOPE, 10)
    # 350 - 140 ms in 10 s; 10 ms of it by a service that is gone again.
    assert others["pct"] == pytest.approx(2.1)
    assert others["watcher_pct"] == pytest.approx(1.4)
    assert others["top"] == {"system.slice/dnf.service": 2.0}
    assert counters.outside(before, after, "", 10) is None


def test_interrupts_are_summed_over_cpus_under_the_drivers_name(tree):
    tree.put("proc/interrupts", "           CPU0       CPU1\n"
                                " 58:         10          5  IR-PCI-MSI-0000:04:00.0    0-edge      amdgpu\n"
                                " 60:          1          1  IR-PCI-MSI-0000:05:00.0    0-edge      snd, amdgpu\n"
                                " 61:          7          7  IR-PCI-MSI-0000:06:00.0    0-edge      amdgpu_other\n"
                                "ERR:          0")
    assert counters.interrupts("amdgpu", tree.root) == 17
    assert counters.interrupts("i915", tree.root) is None
    assert counters.interrupts(None, tree.root) is None
    assert counters.interrupts("amdgpu", tree.root / "nowhere") is None


class FakeDisplay(drm.Display):
    """A display whose main picture changes `rate` times a second and whose
    pointer plane never does."""

    def __init__(self, rate, stall=0):
        self.rate, self.stall = rate, stall

    def lit(self):
        return 1, {"width": 1, "height": 1, "refresh": 60.0}

    def framebuffers(self, crtc):
        time.sleep(self.stall)
        return {30: int(time.monotonic() * self.rate) % 2, 31: 9}


@pytest.mark.parametrize("rate", [0, 10, 60])
def test_frames_are_counted_with_two_buffers_in_turn(rate):
    counted, _ = FakeDisplay(rate).frames(0.5)
    assert counted == pytest.approx(rate, abs=max(2, rate * 0.1))


def test_frames_of_a_display_that_is_off(monkeypatch):
    display = FakeDisplay(1)
    monkeypatch.setattr(display, "lit", lambda: (None, None))
    assert display.frames(0.1) == (None, "the display is off")


def test_frames_that_could_not_be_watched_are_no_number():
    counted, reason = FakeDisplay(60, stall=0.05).frames(0.3)
    assert counted is None and "not read often enough" in reason


class Card:
    """The kernel's side of a display node: one lit display with two modes."""
    MODES = [(148500, 1920, 2008, 2052, 2200, 0, 1080, 1084, 1089, 1125, 0, 60, 5, 0x40, b"1920x1080"),
             (148352, 1920, 2008, 2052, 2200, 0, 1080, 1084, 1089, 1125, 0, 60, 5, 0x40, b"1920x1080")]

    def __init__(self, drop=None):
        self.drop = drop

    def ioctl(self, fd, number, raw=b""):
        modes = [drm.MODE.pack(*mode) for mode in self.MODES]
        if number == drm.DROP_MASTER:
            if self.drop:
                raise OSError(self.drop, os.strerror(self.drop))
            return 0
        if number == drm.GET_RESOURCES:
            return self.fill(raw, "<4Q8I", 1, 5, [struct.pack("<I", 41)])
        if number == drm.GET_PLANE_RESOURCES:
            return self.fill(raw, "<QI4x", 0, 1, [struct.pack("<I", plane) for plane in (30, 31, 32)])
        if number == drm.GET_CONNECTOR:
            assert struct.unpack(drm.CONNECTOR, raw)[8] == 77
            return self.fill(raw, drm.CONNECTOR, 1, 4, modes)
        if number == drm.GET_CRTC:
            assert drm.CRTC.unpack_from(raw)[2] == 41
            return drm.CRTC.pack(0, 0, 41, 9, 0, 0, 0, 1) + modes[1]
        if number == drm.GET_PLANE:
            plane = drm.PLANE.unpack(raw)[0]
            return drm.PLANE.pack(plane, *{30: (41, 5), 31: (0, 0), 32: (99, 6)}[plane], 0, 0, 0, 0)
        return raw

    @staticmethod
    def fill(raw, layout, array, count, items):
        fields = list(struct.unpack(layout, raw))
        if fields[count] >= len(items):
            ctypes.memmove(fields[array], b"".join(items), len(b"".join(items)))
        fields[count] = len(items)
        return struct.pack(layout, *fields)


@pytest.fixture
def card(monkeypatch):
    def put(**about):
        monkeypatch.setattr(drm.fcntl, "ioctl", Card(**about).ioctl)
        return drm.Display(os.devnull)
    return put


@pytest.mark.parametrize("refusal", [None, errno.EACCES, errno.EINVAL])
def test_a_node_that_somebody_else_holds_can_be_read(card, refusal):
    """The kernel checks a user's right before it looks who is the master."""
    display = card(drop=refusal)
    assert display.lit() == (41, {"width": 1920, "height": 1080, "refresh": 59.94})
    assert display.framebuffers(41) == {30: 5}
    assert [mode["refresh"] for mode in display.modes(77)] == [60.0, 59.94]
    display.close()


def test_a_node_that_may_stay_ours_is_an_error(card):
    """Kept, it would keep every compositor from setting a mode."""
    with pytest.raises(OSError):
        card(drop=errno.EBUSY)
