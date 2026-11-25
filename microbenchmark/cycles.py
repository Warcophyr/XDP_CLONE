"""Where the cycles go, function by function, while the device fans out.

The other three scripts here say how fast the device is. This one says what it
spends the time on: while the fan-out load runs it samples the CPUs that
actually serve the NIC's queues, and writes

  results/cycles_symbols.csv    self cycles per kernel symbol, as cycles per
                                packet in and per frame out
  results/cycles_phases.csv     the same, grouped into the stages of the path
  results/cycles_summary.csv    one row per point: the load, the fan-out really
                                observed, how busy the datapath CPUs were, and
                                whether the point lost anything
  results/flamegraphs/*.folded  collapsed stacks weighted by cycles, rendered to
                                .svg when FlameGraph is on the machine, plus one
                                differential graph per application between the
                                lowest and the highest copy count
  results/annotate/*.txt        perf annotate of the hottest symbols

The unit is the cycle and the normaliser is the packet, not the second. The load
is held at a constant *frame* rate (bench.CYCLES_LOAD_FPS), so the point at 8
copies and the point at 32 put the same number of frames on the wire out of four
times fewer packets in, and what separates their per-frame columns is the
fan-out and nothing else. The differential flame graph is the same comparison
drawn: it answers "at one million frames a second out, what does 32 copies spend
that 8 does not".

Two things this profile cannot resolve, both worth knowing before reading it:

  - **The clone loop is one symbol.** It is inlined into
    mlx5e_skb_from_cqe_linear(), which is about 10 KB of text in the loaded
    module, so every copy the driver builds is charged there and no function of
    its own appears. What the copies call -- the page pool, the memcpy, the WQE
    posting -- does come out separately, and results/annotate/ holds the
    instruction-level breakdown of that one symbol, which is the only way
    further in without a module built with debug info.
  - **The BPF program is one symbol too**, bpf_prog_<tag>_<name>, and only if
    net.core.bpf_jit_kallsyms is 1. The preflight says so when it is not.

Requires TRex running on the generator, like every other script here.
"""

from tqdm import tqdm
from time import monotonic, sleep
import collections
import csv
import os
import re
import shutil
import subprocess as sp
import sys
import tempfile

sys.path.append("/trex/v3.08/automation/trex_control_plane/interactive")
from trex.stl.api import STLClient, STLProfile

import bench_common as bench
from bench_common import launch_program, stop_program

PROFILE_FILE = bench.profile("cloneload.py")
SYMBOLS_CSV = bench.result("cycles_symbols.csv")
PHASES_CSV = bench.result("cycles_phases.csv")
SUMMARY_CSV = bench.result("cycles_summary.csv")
FOLDED_DIR = bench.result("flamegraphs")
ANNOTATE_DIR = bench.result("annotate")

PORTS = [0]
TREX_SERVER = "100.78.72.16"
PG_LOAD = 2  # must match profiles/cloneload.py

# Long enough that the sampling error on a symbol worth reading is small, short
# enough that nine points are a few minutes: at 4999 Hz on one busy core a
# 10 s window is ~50k samples, so a symbol holding 1% of the time still gets
# ~500 of them.
WARMUP_SECONDS = 3
PROFILE_SECONDS = 10

# One sample per this many cycles, rather than a frequency. Both were measured
# on the datapath under load, against a counter counting the same window:
#
#   -F 4999     sum of periods 6.8x under the counted cycles, 4.2k samples
#   -F 999      sum right, 249 samples in ten seconds -- unusable
#   -c 200000   4.5x under
#
# because the kernel throttles the sampling interrupt (191 PERF_RECORD_THROTTLE
# records in ten seconds at -F 4999, 2 at -F 999): it stops the PMU for the rest
# of the tick, and the cycles that pass while it is stopped are in no sample's
# period. Not multiplexing -- a counter beside it ran 100% of the time
# throughout.
#
# With the ceiling raised (SAMPLE_CEILING below) a fixed period behaves: -c
# 100000 gives 32k samples over ten seconds, no throttle record, and a sum
# within 0.3% of the counter. Shorter periods start throttling again and cost
# more: -c 50000 is 68k samples and still exact, -c 20000 throttles and adds 7%
# to the very cycles it is measuring.
SAMPLE_PERIOD = 100_000

# What the ceiling has to be raised to for that to hold, for the duration of the
# run and restored after it, the way the governor is. The kernel lowers
# perf_event_max_sample_rate on its own when a sampling interrupt takes too long
# -- it had already taken it from 100000 to 20000 on this machine -- and at
# 20000 with HZ=1000 that is 20 samples per tick, which a datapath that works in
# bursts goes through in one NAPI poll.
SAMPLE_CEILING = 5_000_000

# ---------------------------------------------------------------------------
# The rate each point is profiled at
# ---------------------------------------------------------------------------
# At a fixed rate well under capacity the three mechanisms cost the same per
# frame, and they should: the datapath CPU was 17-20% busy, so what
# inline-xdp-clone saves -- a page and a 320-byte copy per clone -- had nothing
# to be short of. The first run of this script measured exactly that and
# reported 353 cycles a frame for both XDP applications, which is true and says
# nothing. Their no-drop rates differ by 2.4x at 8 copies and 6.2x at 32
# (results/ndr_summary.csv), so the difference is entirely in what happens when
# the core is the thing that runs out.
#
# So each point is profiled at its own no-drop rate, found here the way
# no-drop-throughput.py finds the device's: raise the rate until the fan-out
# stops coming back whole, with the counters read after the traffic stops and a
# drain, and profile at the highest rate that did.
#
# It is not the same number as ndr_summary.csv's and cannot be. That one is
# measured with profiles/zipf-profile.py -- ten thousand flows, spread by RSS
# over every queue the NIC has, so the device's rate is several cores' worth.
# This one uses one flow, which is one queue and one core, because a cycle
# profile of several CPUs at once is an average over cores rather than the cost
# of the path. The rate found here is a core's; the composition it buys is what
# the figures are about.
SATURATE = True

# Set False to go back to a constant frame rate for every point
# (bench.CYCLES_LOAD_FPS), which is what makes the copy counts comparable at
# equal offered work rather than at equal pressure.
PROBE_WARMUP_SECONDS = 1.5
PROBE_SECONDS = 2.0
# Long enough for the SQ, the wire and TRex's receive path to empty after the
# generator stops; without it every frame still in flight counts as lost and the
# search stops far below the real rate.
DRAIN_SECONDS = 1.0
# What the generator can take back, as in the other scripts: the search never
# asks for more than this many frames a second in total.
RX_CAP_MPPS = 30.0
# The profile runs a little under the rate the search accepted. A two-second
# probe's rate is not a ten-second rate: the first saturated point measured here
# passed its probe at 99.94% of the fan-out and then lost 4.85% over the longer
# window, which turns the per-frame cycles into an upper bound for no good
# reason. Five percent of headroom keeps the core saturated -- it stayed at 97%
# busy -- and the arithmetic exact.
PROFILE_AT_FRACTION = 0.90
# Where the application's `while (1);` is parked for the whole run. Any CPU that
# is not the datapath's will do; the last one is as good as any, and if it turns
# out to be the datapath's sibling thread the point moves it.
APP_CPU = max(bench.cpu_list())
SEARCH_START_PPS = 100_000
SEARCH_BINARY_STEPS = 5
SEARCH_MIN_STEP_PPS = 5_000

# A point that dropped frames is not wrong, but its per-frame cycles are an
# upper bound: what the device spent on the frames it dropped is charged to the
# ones it delivered. The column says so rather than the run stopping.
MIN_DELIVERED_PCT = 99.0

# An IRQ that takes less than this share of the NIC's interrupts in the probe
# window is not part of the datapath; it is the async EQ, or a queue that got
# one stray packet.
IRQ_SHARE = 0.01

# perf annotate of the hottest symbols of each point. Three is enough to always
# cover mlx5e_skb_from_cqe_linear(), which is where the whole clone loop lives.
ANNOTATE_TOP = 3

# The perf.data files are tens of megabytes each and everything this script
# reports is derived from them, so they go to a temporary directory. Set this to
# keep them beside the CSVs instead, for a question the CSVs do not answer.
KEEP_PERF_DATA = False


# ---------------------------------------------------------------------------
# What the stages of the path are called
# ---------------------------------------------------------------------------
# First match wins, so the order is the meaning: mlx5e_page_* is driver RX and
# not page-pool, bpf_clone_redirect() is the clone and not the stack.
#
# These are patterns over symbol names, which is to say guesses about names that
# exist in this kernel and this driver. The raw symbol is kept in
# cycles_symbols.csv, nothing is lost by a wrong guess, and the script prints
# the largest symbols that landed in "other" at the end of every run -- when one
# of those is big, this table is what needs a line, not the reading of the
# numbers.
PHASES = (
    # The CPU was doing nothing. On Intel the cycle counter barely ticks in a
    # C-state, so this bucket is small by construction; it is excluded from
    # everything that is normalised per packet.
    (
        "idle",
        # acpi_processor_ffh_cstate_enter and menu_select are here because they
        # were 25% and 1.3% of what the first run called busy: entering and
        # leaving a C-state is real time on the core, but it is the cost of the
        # CPU having nothing to do, not of the packet.
        r"^(intel_idle|cpuidle_|poll_idle|mwait_idle|default_idle|arch_cpu_idle"
        r"|do_idle$|cpu_startup_entry|acpi_(idle|safe_halt|processor_ffh)"
        r"|native_safe_halt|menu_select|menu_reflect|tick_nohz|sched_idle)",
    ),
    # Getting into and out of the softirq that runs the whole datapath. Grows
    # per NAPI cycle, not per packet, so it is the part that shrinks when the
    # load goes up.
    (
        "irq+softirq",
        r"^(common_interrupt|asm_common_interrupt|__common_interrupt|handle_edge_irq"
        r"|handle_irq_event|irq_exit|__irq_exit_rcu|irqentry_|__irqentry|sysvec_|__sysvec_"
        r"|do_softirq|__do_softirq|__softirqentry|handle_softirqs|run_ksoftirqd|net_rx_action"
        r"|__napi_poll|napi_schedule|napi_complete|mlx5_irq|mlx5_eq|mlx5e_completion_event"
        r"|tasklet_|irq_entries_start|native_apic|sysvec_apic|asm_sysvec|smp_call)",
    ),
    # The XDP or TC program itself, JITed. One symbol; needs
    # net.core.bpf_jit_kallsyms=1 to have a name at all.
    ("bpf-prog", r"^(bpf_prog_|__bpf_prog_run|bpf_dispatcher)"),
    # The copy itself, where it is a helper rather than driver code: this is
    # where tc-clone's work is, and xdp-bpf-f-broadcast's -- the redirect, the
    # devmap's walk over its slots, xdpf_clone() per slot and the bulk queue
    # that hands the frames to ndo_xdp_xmit. Before "xdp-core", which would
    # otherwise take xdp_do_redirect and xdpf_clone as generic XDP plumbing; the
    # XDP_TX applications never reach any of these. The page and the memcpy
    # inside xdpf_clone() still come out as page-pool and memcpy.
    (
        "clone-helper",
        r"^(bpf_clone_redirect|bpf_xdp_clone|skb_clone|__skb_clone|pskb_|skb_copy"
        r"|skb_ensure_writable|skb_cow|__copy_skb_header"
        r"|dev_map_|__dev_map_|dev_hash_|bq_enqueue|bq_xmit_all|__dev_flush|dev_flush"
        r"|xdpf_clone|xdp_do_redirect|__xdp_do_redirect|xdp_do_flush|__bpf_xdp_redirect_map"
        r"|bpf_xdp_redirect_map|is_valid_dst|devmap_)",
    ),
    # mlx5 RX, and with it the clone loop: it is inlined into
    # mlx5e_skb_from_cqe_linear(), so the per-copy driver work is charged here.
    (
        "mlx5-rx",
        r"^mlx5e_(napi_poll|poll_rx_cq|poll_ico_cq|handle_rx|skb_from_cqe|post_rx_wqes"
        r"|consume_skb"
        r"|alloc_rx|get_rx_frag|put_rx_frag|free_rx|page_|rq_|build_rx_skb"
        r"|complete_rx|dealloc)",
    ),
    # Posting a WQE per frame on the XDP send queue, and reaping the
    # completions. This is the one that has to grow with the copy count.
    ("mlx5-xdp-tx", r"^mlx5e_(xmit_xdp|xdp_|poll_xdpsq|free_xdpsq|xdpsq_|xdpi_)"),
    # The skb TX path bpf_clone_redirect() ends in.
    ("mlx5-tx", r"^mlx5e_(xmit$|sq_xmit|txwqe|txqsq|poll_tx_cq|free_tx|tx_|dma_)"),
    # Where xdp-clone's page per copy comes from.
    (
        "page-pool",
        r"^(page_pool|__page_pool|page_frag|__alloc_pages|free_unref|__free_pages"
        r"|get_page|put_page|folio_)",
    ),
    # And what it costs to fill it.
    (
        "memcpy",
        r"^(memcpy|__memcpy|memmove|__memmove|memset|__memset|copy_page|clear_page|rep_movs)",
    ),
    (
        "skb+slab",
        r"^(__alloc_skb|build_skb|napi_build_skb|napi_skb_cache|kmem_cache_(alloc|free)"
        r"|kfree_skb|consume_skb|skb_release|__kfree_skb|slab_|kmalloc|kfree"
        r"|build_detached_freelist|__slab_|___slab_)",
    ),
    (
        "net-stack",
        r"^(__netif_receive_skb|netif_receive_skb|napi_gro|dev_gro|sch_"
        r"|tcf_classify|__dev_queue_xmit|__dev_xmit|dev_hard_start_xmit|netdev_|validate_xmit"
        r"|qdisc_|eth_type_trans|ip_rcv|udp_|__bpf_redirect|__get_xps|dev_queue_xmit_nit"
        r"|netdev_pick_tx|skb_network_protocol)",
    ),
    ("xdp-core", r"^(xdp_|bpf_xdp_|__xdp_)"),
    # Mapping the page for the device and back. Per packet on this path, and its
    # own line because on the shared-page clone it is paid once for n+1 frames.
    ("dma-sync", r"^(dma_sync|__dma_sync|dma_map|dma_unmap|dma_direct|swiotlb_)"),
    # The qdisc lock and friends: this was 9.9 Gcycles of "other" in the first
    # run, nearly all of it on the TC path.
    ("locks", r"^(_raw_spin|__raw_spin|queued_spin|native_queued_spin|_raw_read|_raw_write"
     r"|__rcu_read|rcu_read|rcu_all_qs)"),
)
PHASES = tuple((name, re.compile(pattern)) for name, pattern in PHASES)

KERNEL_DSOS = ("[kernel.kallsyms]", "[unknown]")


def _in_kernel(symbol, dso):
    if dso in KERNEL_DSOS or dso.startswith("["):
        return True
    # A JITed BPF program's "dso" is the program's own name, e.g.
    # bpf_prog_d86582a913f3f758_xdp_clone -- a file path it is not, and without
    # this the program under test was charged to user space.
    return dso.startswith("bpf_prog_") or dso.startswith("bpf_dispatcher")


def classify(symbol, dso):
    """The stage of the path @symbol belongs to."""
    if not _in_kernel(symbol, dso):
        # A real file on disk: this sample is in user space, which on this
        # machine means something that is not the experiment.
        return "user"
    for name, pattern in PHASES:
        if pattern.match(symbol):
            return name
    return "other"


# ---------------------------------------------------------------------------
# Preflight, on top of bench.check_nic()
# ---------------------------------------------------------------------------
def check_perf():
    if shutil.which("perf") is None:
        raise RuntimeError("perf is not installed; apt install linux-tools-$(uname -r)")

    jit = _read_sysctl("net.core.bpf_jit_kallsyms", None, sudo=True)
    if jit is not None and jit.strip() != "1":
        print(
            "[preflight] net.core.bpf_jit_kallsyms is 0: the BPF program will "
            "show up as a bare address instead of bpf_prog_<tag>_<name>. "
            "sudo sysctl -w net.core.bpf_jit_kallsyms=1 to name it."
        )
    print(f"[preflight] perf at one sample per {SAMPLE_PERIOD:,} cycles")


def _read_sysctl(name, default=None, sudo=False):
    path = "/proc/sys/" + name.replace(".", "/")
    command = (["sudo"] if sudo else []) + ["cat", path]
    out = sp.run(command, capture_output=True, text=True)
    if out.returncode != 0:
        return default
    return out.stdout.strip()


def _write_sysctl(name, value):
    sp.run(["sudo", "sysctl", "-q", "-w", f"{name}={value}"], check=False)


def raise_sampling_ceiling():
    """Let the sampling run unthrottled for the length of the run.

    Restored in main()'s finally, like the governor. The order is not a detail:
    the kernel returns -EINVAL on a write to perf_event_max_sample_rate while
    perf_cpu_time_max_percent is 0 or 100, so the rate is raised first here and
    restored last below.
    """
    saved = (
        _read_sysctl("kernel.perf_event_max_sample_rate", "20000"),
        _read_sysctl("kernel.perf_cpu_time_max_percent", "25"),
    )
    _write_sysctl("kernel.perf_event_max_sample_rate", SAMPLE_CEILING)
    _write_sysctl("kernel.perf_cpu_time_max_percent", 0)
    now = _read_sysctl("kernel.perf_event_max_sample_rate", "?")
    print(
        f"[preflight] sampling ceiling {saved[0]} -> {now} samples/s, "
        "dynamic throttling off (restored at the end)"
    )
    return saved


def restore_sampling_ceiling(saved):
    rate, percent = saved
    _write_sysctl("kernel.perf_cpu_time_max_percent", percent)
    _write_sysctl("kernel.perf_event_max_sample_rate", rate)


# ---------------------------------------------------------------------------
# Which CPUs are the datapath
# ---------------------------------------------------------------------------
# Sampling all 32 CPUs and reading the total would mix the datapath with
# whatever else the machine is doing, and picking a CPU by hand would silently
# survive an IRQ affinity change. So the CPUs are the ones that took the NIC's
# interrupts while the load was already running: measured, per point, and
# written out in the summary so that a run can be checked rather than believed.
def nic_pci_address(iface):
    return os.path.basename(os.path.realpath(f"/sys/class/net/{iface}/device"))


def _nic_irq_counts(pci):
    counts = collections.Counter()
    with open("/proc/interrupts") as handle:
        ncpu = len(handle.readline().split())
        for line in handle:
            if pci not in line:
                continue
            fields = line.split()[1 : 1 + ncpu]
            for cpu, value in enumerate(fields):
                try:
                    counts[cpu] += int(value)
                except ValueError:
                    break
    return counts


def busiest_cpus(seconds=1.0, exclude=(), share=0.25):
    """The CPUs doing the work right now, from a second of counted cycles.

    This replaced picking the CPU that takes the NIC's interrupts, which is the
    obvious instrument and the wrong one here: a queue whose core is saturated
    never goes idle, so NAPI never re-arms and the interrupt counters stop
    moving altogether. Profiling at the no-drop rate is exactly the regime that
    produces that, and it did -- tc-clone at 16 copies came back with no
    interrupts at all in the probe window, the profile widened to all 32 CPUs,
    and the point reported a datapath 3.4% busy while cpu3 sat at 100%.

    Cycles do not have that failure mode: the core doing the work is the core
    burning cycles, saturated or idle. The application's own CPU is excluded by
    the caller, because its spin loop would otherwise win every time.
    """
    path = os.path.join(tempfile.gettempdir(), f"cycles-busiest-{os.getpid()}.stat")
    perf_stat_start(seconds, path).wait()
    counters = perf_stat_read(path)
    # perf ran under sudo, so the file it wrote is root's and /tmp is sticky.
    sp.run(["sudo", "rm", "-f", path], check=False)

    cycles_by_cpu = {
        cpu: stat_sum(counters, [cpu], "cycles")[0]
        for cpu in counters
        if cpu not in set(exclude)
    }
    if not cycles_by_cpu:
        return [], {}
    busiest = max(cycles_by_cpu.values())
    chosen = sorted(
        cpu for cpu, value in cycles_by_cpu.items() if value >= share * busiest
    )
    return chosen, cycles_by_cpu


def thread_siblings(cpu):
    try:
        with open(
            f"/sys/devices/system/cpu/cpu{cpu}/topology/thread_siblings_list"
        ) as handle:
            return {int(part) for part in handle.read().strip().replace("-", ",").split(",")}
    except OSError:
        return {cpu}


def datapath_cpus(iface, seconds=1.0):
    """CPUs taking this NIC's interrupts, and how they split them."""
    pci = nic_pci_address(iface)
    before = _nic_irq_counts(pci)
    sleep(seconds)
    after = _nic_irq_counts(pci)

    delta = {cpu: after[cpu] - before[cpu] for cpu in after}
    delta = {cpu: count for cpu, count in delta.items() if count > 0}
    total = sum(delta.values())

    if total == 0:
        # Not impossible -- a queue polled hard enough never re-arms -- and
        # guessing here would quietly drop the one CPU that matters, so the
        # profile widens to the whole machine and says so.
        # Normal at saturation: a queue that never goes idle never re-arms.
        return [], "no-interrupts", delta

    cpus = sorted(cpu for cpu, count in delta.items() if count >= IRQ_SHARE * total)
    return cpus, "nic-irq", delta


def pin_to(process, cpu):
    """Put the application's spin loop on @cpu and leave it there.

    Pinned before the datapath is known rather than after, because the datapath
    is now found by looking for the busiest CPU and the spin loop would be it.
    """
    pids = [process.pid]
    children = sp.run(["pgrep", "-P", str(process.pid)], capture_output=True, text=True)
    pids += [int(pid) for pid in children.stdout.split() if pid.isdigit()]
    for pid in pids:
        sp.run(
            ["sudo", "taskset", "-a", "-pc", str(cpu), str(pid)],
            capture_output=True,
            check=False,
        )
    return pids


def pin_away(process, cpus):
    """Move the application off @cpus, and say where it went.

    The applications end in `while (1);` once they have attached
    (apps/xdp-clone/xdp_clone.c and its siblings), so each one holds a core busy
    for the whole measurement. Which core is the scheduler's to choose, and
    nothing stops it choosing the one the profile is being taken on -- where it
    would take cycles from the datapath it is measuring and land in its
    histogram as user time. This was visible in the first runs of this script as
    a core at 36.9 Gcycles per ten seconds, a full core at 3.7 GHz, moving
    between CPUs from point to point.
    """
    pids = [process.pid]
    children = sp.run(["pgrep", "-P", str(process.pid)], capture_output=True, text=True)
    pids += [int(pid) for pid in children.stdout.split() if pid.isdigit()]

    spare = [cpu for cpu in bench.cpu_list() if cpu not in set(cpus)]
    if spare:
        mask = ",".join(str(cpu) for cpu in spare)
        for pid in pids:
            sp.run(
                ["sudo", "taskset", "-a", "-pc", mask, str(pid)],
                capture_output=True,
                check=False,
            )
    return pids


def process_cpus(pids):
    """The CPUs @pids are on right now, for the summary to record.

    The spin loop still holds a whole core, it is only kept off the datapath;
    the profile has to say which core that was, or every point reports a CPU
    busier than the one being profiled and the check that would catch a real
    misplacement gets ignored.
    """
    cpus = set()
    for pid in pids:
        out = sp.run(
            ["ps", "-o", "psr=", "-p", str(pid)], capture_output=True, text=True
        )
        for line in out.stdout.split():
            if line.isdigit():
                cpus.add(int(line))
    return sorted(cpus)


# ---------------------------------------------------------------------------
# perf
# ---------------------------------------------------------------------------
def perf_stat_start(seconds, out_path):
    """Count cycles, reference cycles and instructions per CPU, machine-wide.

    Two jobs. The scale: the sum of the sample periods is an estimate of the
    cycles and only that -- when the kernel throttles the sampling interrupt it
    stops the PMU for the rest of the tick, and those cycles are in no sample's
    period -- so the shares come from the samples and the totals come from here,
    with sample_scale saying how far apart the two were. And the audit: counting
    every CPU costs nothing (no interrupt, one counter each) and is what says
    whether the CPUs this profile attributes are the CPUs the work was on.
    """
    command = [
        "sudo",
        "perf",
        "stat",
        "-x,",
        "-a",
        "-A",
        "-e",
        "cycles,ref-cycles,instructions",
        "-o",
        out_path,
        "--",
        "sleep",
        str(seconds),
    ]
    return sp.Popen(command, stdout=sp.DEVNULL, stderr=sp.DEVNULL)


def perf_stat_read(path):
    """{cpu: {event: (count, seconds counted)}} out of perf stat -x, -A."""
    counters = collections.defaultdict(dict)
    try:
        with open(path) as handle:
            for line in handle:
                if line.startswith("#") or not line.strip():
                    continue
                fields = line.split(",")
                if len(fields) < 5 or not fields[0].startswith("CPU"):
                    continue
                try:
                    cpu = int(fields[0][3:])
                    counters[cpu][fields[3].strip()] = (
                        float(fields[1]),
                        float(fields[4]) / 1e9,
                    )
                except ValueError:
                    continue  # "<not counted>", "<not supported>"
    except OSError:
        pass
    return counters


def stat_sum(counters, cpus, event):
    """(count, seconds counted) of @event over @cpus."""
    total = 0.0
    seconds = 0.0
    for cpu in cpus:
        value = counters.get(cpu, {}).get(event)
        if value is None:
            continue
        total += value[0]
        seconds += value[1]
    return total, seconds


def tsc_hz():
    """The rate the reference cycles tick at, from the kernel's own calibration.

    They tick whenever the core is not halted, which is what makes them the
    honest way to ask how busy it was: the cycle counter does not tick while
    halted at all, /proc/stat samples at the tick and undercounts a softirq that
    runs in short bursts (1.3% against the 13% the counters saw, in the first
    run of this script), and scaling_cur_freq reported 791 MHz on this machine
    while the core really ran at 3.56 GHz.
    """
    out = sp.run(["sudo", "dmesg"], capture_output=True, text=True)
    if out.returncode == 0:
        for pattern in (
            r"tsc: Detected ([0-9.]+) MHz TSC",
            r"tsc: Detected ([0-9.]+) MHz processor",
        ):
            found = re.search(pattern, out.stdout)
            if found:
                return float(found.group(1)) * 1e6
    return 0.0


TSC_HZ = 0.0  # filled in by main(), once


def perf_record(out_path, seconds, cpus):
    """Sample cycles with call graphs on @cpus for @seconds.

    On @cpus and not machine-wide, which is not a matter of taste: -a at this
    rate puts a sampling interrupt per sample on all 32 cores, and on a machine
    whose other 31 cores are idle that self-inflicted load came to 20-40 times
    the datapath's own cycles and pushed the kernel into throttling the sampling
    interrupt. That is what the first run of this script measured: off-datapath
    "busy" cycles of 1855-3901% and sample_scale at 2.3 and 3.0 instead of ~1.
    What happens outside these CPUs is counted by perf stat instead, which costs
    no interrupt at all.
    """
    command = [
        "sudo",
        "perf",
        "record",
        "-C",
        ",".join(str(cpu) for cpu in cpus),
        "-g",
        "-e",
        "cycles",
        "-c",
        str(SAMPLE_PERIOD),
        "-o",
        out_path,
        "--",
        "sleep",
        str(seconds),
    ]
    out = sp.run(command, capture_output=True, text=True)
    if out.returncode != 0:
        raise RuntimeError(f"perf record failed: {out.stderr.strip()}")


SAMPLE_HEADER = re.compile(r"^(?P<comm>\S.*?)\s+\[(?P<cpu>\d+)\]\s+(?P<period>\d+)\s*$")
SAMPLE_FRAME = re.compile(r"^\s+[0-9a-f]+\s+(?P<sym>.+?)\s+\((?P<dso>[^)]*)\)\s*$")


def perf_collect(perf_data, cpus):
    """Read the samples back, weighted by their period.

    In frequency mode a sample's period is the number of cycles since the
    previous one on that CPU, so summing the periods of the samples whose leaf
    is a symbol gives the cycles spent in that symbol, and summing them all
    gives the cycles the CPU was not halted for. That is the whole arithmetic
    here; sample counts are kept only to say how thin a row is.
    """
    wanted = set(cpus)
    self_cycles = collections.Counter()  # (dso, symbol) -> cycles
    cpu_cycles = collections.Counter()  # cpu -> cycles, every CPU
    cpu_idle = collections.Counter()  # cpu -> cycles in the idle loop
    folded = collections.Counter()  # "comm;root;...;leaf" -> cycles
    samples = 0

    command = [
        "sudo",
        "perf",
        "script",
        "-i",
        perf_data,
        # Without this every frame in the driver comes back as [unknown] in
        # [mlx5_core] -- 10418 of them in a ten-second window, which is most of
        # the datapath. perf resolves a module's symbols out of its ELF file,
        # and the one DKMS installed is a .ko.zst it will not read; /proc/kallsyms
        # has the same symbols and is what the kernel itself uses.
        "--kallsyms=/proc/kallsyms",
        "--no-demangle",
        "-F",
        "comm,cpu,period,ip,sym,dso",
    ]

    current = None
    stack = []

    def flush():
        nonlocal current, stack, samples
        if current is None:
            return
        comm, cpu, period = current
        cpu_cycles[cpu] += period
        if stack:
            leaf_sym, leaf_dso = stack[0]
            if classify(leaf_sym, leaf_dso) == "idle":
                cpu_idle[cpu] += period
            if cpu in wanted:
                samples += 1
                self_cycles[(leaf_dso, leaf_sym)] += period
                frames = [sym for sym, _ in reversed(stack)]
                folded[";".join([comm] + frames)] += period
        current, stack = None, []

    with tempfile.TemporaryFile(mode="w+") as errors:
        process = sp.Popen(command, stdout=sp.PIPE, stderr=errors, text=True)
        for line in process.stdout:
            line = line.rstrip("\n")
            if not line.strip():
                flush()
                continue
            header = SAMPLE_HEADER.match(line)
            if header:
                flush()
                current = (
                    header.group("comm"),
                    int(header.group("cpu")),
                    int(header.group("period")),
                )
                continue
            frame = SAMPLE_FRAME.match(line)
            if frame and current is not None:
                stack.append((frame.group("sym"), frame.group("dso")))
        flush()
        process.stdout.close()
        if process.wait() != 0:
            errors.seek(0)
            raise RuntimeError(f"perf script failed: {errors.read().strip()[:500]}")

    return {
        "self_cycles": self_cycles,
        "cpu_cycles": cpu_cycles,
        "cpu_idle": cpu_idle,
        "folded": folded,
        "samples": samples,
    }


def perf_throttles(perf_data):
    """How many times the kernel stopped the sampling during this window.

    Anything but zero means the point's shares are biased as well as its totals:
    what the PMU misses while it is stopped is whatever the datapath was doing
    at the densest moment of a NAPI poll.
    """
    dump = sp.Popen(
        ["sudo", "perf", "report", "-D", "-i", perf_data],
        stdout=sp.PIPE,
        stderr=sp.DEVNULL,
        text=True,
    )
    count = 0
    for line in dump.stdout:
        if "PERF_RECORD_THROTTLE" in line:
            count += 1
    dump.stdout.close()
    dump.wait()
    return count


def perf_annotate(perf_data, symbols, prefix):
    """Instruction-level breakdown of the hottest symbols.

    The clone loop is inlined into one ~10 KB symbol, so without this the
    profile stops at "mlx5e_skb_from_cqe_linear got bigger". The module carries
    no debug info, so what comes out is assembly against offsets rather than
    source lines; the vmlinux under /usr/lib/debug does have them.
    """
    os.makedirs(ANNOTATE_DIR, exist_ok=True)
    written = []
    for symbol in symbols:
        safe = re.sub(r"[^A-Za-z0-9_.-]", "_", symbol)
        path = os.path.join(ANNOTATE_DIR, f"{prefix}-{safe}.txt")
        command = [
            "sudo",
            "perf",
            "annotate",
            "-i",
            perf_data,
            "--kallsyms=/proc/kallsyms",
            "--stdio",
            "--percent-type",
            "global-period",
            "-s",
            symbol,
        ]
        with open(path, "w") as handle:
            sp.run(command, stdout=handle, stderr=sp.STDOUT, check=False)
        written.append(path)
    return written


# ---------------------------------------------------------------------------
# Flame graphs
# ---------------------------------------------------------------------------
def _find_tool(name):
    found = shutil.which(name)
    if found:
        return found
    for directory in ("/opt/FlameGraph", os.path.expanduser("~/FlameGraph")):
        candidate = os.path.join(directory, name)
        if os.path.exists(candidate):
            return candidate
    return None


FLAMEGRAPH_PL = _find_tool("flamegraph.pl")
DIFFFOLDED_PL = _find_tool("difffolded.pl")


def write_folded(folded, path):
    with open(path, "w") as handle:
        for stack, cycles in sorted(folded.items(), key=lambda item: -item[1]):
            handle.write(f"{stack} {cycles}\n")


def render_flamegraph(folded_path, svg_path, title, subtitle, negate=False):
    if FLAMEGRAPH_PL is None:
        return None
    command = [
        "perl",
        FLAMEGRAPH_PL,
        "--title",
        title,
        "--subtitle",
        subtitle,
        "--countname",
        "cycles",
        "--width",
        "1600",
    ]
    if negate:
        command.append("--negate")
    with open(folded_path) as source, open(svg_path, "w") as target:
        out = sp.run(command, stdin=source, stdout=target, stderr=sp.PIPE, text=True)
    if out.returncode != 0:
        tqdm.write(f"  flamegraph.pl failed: {out.stderr.strip()[:200]}")
        return None
    return svg_path


def render_diff(base_folded, new_folded, out_prefix, title, subtitle):
    """Differential flame graph: what the second point spends and the first does not.

    No normalisation (difffolded.pl -n is not passed) because the two points are
    already comparable by construction -- same window, same frames per second on
    the wire -- and normalising would hide exactly the growth being looked for.
    """
    if DIFFFOLDED_PL is None or FLAMEGRAPH_PL is None:
        return None
    folded_path = out_prefix + ".folded"
    out = sp.run(
        ["perl", DIFFFOLDED_PL, base_folded, new_folded],
        capture_output=True,
        text=True,
    )
    if out.returncode != 0:
        tqdm.write(f"  difffolded.pl failed: {out.stderr.strip()[:200]}")
        return None
    with open(folded_path, "w") as handle:
        handle.write(out.stdout)
    return render_flamegraph(folded_path, out_prefix + ".svg", title, subtitle)


# ---------------------------------------------------------------------------
# TRex
# ---------------------------------------------------------------------------
def setup_trex():
    client = STLClient(server=TREX_SERVER)
    client.connect()
    client.acquire(ports=PORTS, force=True)
    client.reset(ports=PORTS)
    return client


def start_load(client, publish_pps, copies=None, quiet=False):
    """Publish @publish_pps packets a second and let the device clone them.

    Traffic is started after the application is attached and stopped before it
    is detached, one point at a time. lat.py leaves TRex running across every
    attach and detach, so between two of its points the packets go up the stack;
    here there is nothing on the wire when no program is loaded.
    """
    publish_pps = int(publish_pps)
    os.environ["CLONELOAD_PPS"] = str(publish_pps)

    client.stop(ports=PORTS)
    client.reset(ports=PORTS)
    streams = STLProfile.load_py(PROFILE_FILE, direction=0, port_id=0).get_streams()
    client.add_streams(streams, ports=PORTS)
    client.start(ports=PORTS, force=True)
    if not quiet:
        tqdm.write(
            f"  load {publish_pps} publishes/s x {copies + 1} = "
            f"{publish_pps * (copies + 1)} frames/s"
        )
    return publish_pps


# ---------------------------------------------------------------------------
# Finding the rate
# ---------------------------------------------------------------------------
def probe_rate(client, copies, publish_pps, seconds=None):
    """Offer @publish_pps for a moment: did the whole fan-out come back?

    The counters are read after the traffic stops and the pipeline drains, so
    what this reports is the device's loss and not the depth of the queues
    between here and the generator -- the distinction that made the first
    version of the no-drop test report a rate a fifth of the real one.
    """
    start_load(client, publish_pps, copies, quiet=True)
    sleep(PROBE_WARMUP_SECONDS)
    tx_before, rx_before = bench.flow_counters(client, PG_LOAD)
    sleep(PROBE_SECONDS if seconds is None else seconds)
    client.stop(ports=PORTS)
    sleep(DRAIN_SECONDS)
    tx_after, rx_after = bench.flow_counters(client, PG_LOAD)

    sent = max(0.0, tx_after - tx_before)
    returned = max(0.0, rx_after - rx_before)
    expected = sent * (copies + 1)
    delivered_pct = 100.0 * returned / expected if expected else 0.0
    return {
        "publish_pps": int(publish_pps),
        "delivered_pct": delivered_pct,
        "fanout": (returned / sent) if sent else 0.0,
        "ok": delivered_pct >= MIN_DELIVERED_PCT,
    }


def find_no_drop_pps(client, copies, start_pps=SEARCH_START_PPS):
    """The highest publish rate whose whole fan-out still comes back.

    Doubling until it breaks, then a binary search in the interval that broke.
    The ceiling is the generator's receive capacity divided by the fan-out, so a
    point that reaches it is a lower bound rather than a measurement -- said so
    in the summary as rate_capped, as in the other scripts.
    """
    cap_pps = RX_CAP_MPPS * 1e6 / (copies + 1)
    rate = min(start_pps, cap_pps)
    probes = []

    best = None
    high = None
    while True:
        probe = probe_rate(client, copies, rate)
        probes.append(probe)
        tqdm.write(
            f"    {probe['publish_pps']:>9} pps x {copies + 1} -> "
            f"{probe['delivered_pct']:6.2f}% delivered, fan-out {probe['fanout']:.2f}"
            + ("" if probe["ok"] else "   <- loses frames")
        )
        if probe["ok"]:
            best = probe
            if rate >= cap_pps - 1:
                break
            rate = min(rate * 2.0, cap_pps)
        else:
            high = rate
            break

    if best is None:
        # Even the first rate lost frames: search downward from it instead.
        high = probes[0]["publish_pps"]
        low = 0.0
    else:
        low = best["publish_pps"]
        if high is None:
            return best, probes, True  # never broke: the cap held it

    for _ in range(SEARCH_BINARY_STEPS):
        if high - low < SEARCH_MIN_STEP_PPS:
            break
        middle = (low + high) / 2.0
        probe = probe_rate(client, copies, middle)
        probes.append(probe)
        tqdm.write(
            f"    {probe['publish_pps']:>9} pps x {copies + 1} -> "
            f"{probe['delivered_pct']:6.2f}% delivered, fan-out {probe['fanout']:.2f}"
            + ("" if probe["ok"] else "   <- loses frames")
        )
        if probe["ok"]:
            best = probe
            low = probe["publish_pps"]
        else:
            high = probe["publish_pps"]

    if best is None:
        raise RuntimeError(
            f"no rate at {copies} copies delivered {MIN_DELIVERED_PCT}% of its "
            "fan-out, not even the lowest probed"
        )
    return best, probes, False


CONFIRM_ATTEMPTS = 3
CONFIRM_BACKOFF = 0.9


def confirm_rate(client, copies, publish_pps):
    """Hold the chosen rate for as long as the profile will, and step down if it
    does not hold.

    A two-second probe accepts rates a ten-second window does not. tc-clone at
    16 copies passed its search and then lost 6.8% of its fan-out while being
    profiled, which turns that point's per-frame cycles into an upper bound for
    no reason other than the length of the probe that chose the rate. This is
    no-drop-throughput.py's confirmation phase, for the same reason and with the
    same criterion.
    """
    probe = None
    for attempt in range(CONFIRM_ATTEMPTS):
        probe = probe_rate(client, copies, publish_pps, seconds=PROFILE_SECONDS)
        tqdm.write(
            f"    confirm {publish_pps:>9} pps over {PROFILE_SECONDS}s -> "
            f"{probe['delivered_pct']:6.2f}% delivered"
            + ("" if probe["ok"] else "   <- stepping down")
        )
        if probe["ok"]:
            return publish_pps, attempt
        publish_pps = max(1, int(publish_pps * CONFIRM_BACKOFF))
    return publish_pps, CONFIRM_ATTEMPTS


# ---------------------------------------------------------------------------
# One point
# ---------------------------------------------------------------------------
def profile_point(client, iface, app_name, copies, load_fps, perf_dir, process):
    if SATURATE:
        tqdm.write("  looking for the rate at which the fan-out stops coming back whole")
        best, probes, rate_capped = find_no_drop_pps(client, copies)
        no_drop_pps = best["publish_pps"]
        publish_pps = max(1, int(no_drop_pps * PROFILE_AT_FRACTION))
        publish_pps, backoffs = confirm_rate(client, copies, publish_pps)
        search_probes = len(probes)
        tqdm.write(
            f"  no-drop rate {no_drop_pps} pps x {copies + 1} = "
            f"{no_drop_pps * (copies + 1) / 1e6:.2f} Mframes/s; profiling at "
            f"{PROFILE_AT_FRACTION:.0%} of it"
            + ("  (at the generator's ceiling: a lower bound)" if rate_capped else "")
        )
    else:
        publish_pps = bench.cycles_load_pps(copies, load_fps)
        no_drop_pps = 0
        search_probes = 0
        backoffs = 0
        rate_capped = False

    start_load(client, publish_pps, copies)
    sleep(WARMUP_SECONDS)

    # The application is already pinned to APP_CPU (main() does it as soon as it
    # starts), so the busiest CPU left is the datapath.
    cpus, cycles_by_cpu = busiest_cpus(exclude=[APP_CPU])
    if not cpus:
        raise RuntimeError("no CPU was doing anything during the probe")
    if APP_CPU in thread_siblings(cpus[0]):
        # The spin loop on the datapath's other hardware thread competes for the
        # core's execution resources, which is not a CPU the profile can ignore.
        spare = [
            cpu
            for cpu in bench.cpu_list()
            if cpu not in thread_siblings(cpus[0]) and cpu not in set(cpus)
        ]
        if spare:
            tqdm.write(
                f"  the application sat on cpu{APP_CPU}, the sibling thread of "
                f"cpu{cpus[0]}: moving it to cpu{spare[-1]} and looking again"
            )
            pin_to(process, spare[-1])
            sleep(1.0)
            cpus, cycles_by_cpu = busiest_cpus(exclude=[spare[-1]])

    # The interrupt counters are kept, as an audit column rather than the
    # selector: when they disagree with the cycles, the datapath is polling.
    _irq_cpus, cpu_source, irq_delta = datapath_cpus(iface, seconds=0.5)

    perf_data = os.path.join(perf_dir, f"{app_name}-{copies}copies.data")

    tqdm.write(
        "  datapath "
        + ", ".join(f"cpu{cpu}" for cpu in cpus)
        + f" ({cycles_by_cpu[cpus[0]] / 1e9:.1f} Gcycles/s), application on cpu{APP_CPU}"
    )

    stat_path = os.path.join(perf_dir, f"{app_name}-{copies}copies.stat")

    started = monotonic()
    tx_before, rx_before = bench.flow_counters(client, PG_LOAD)
    stat_process = perf_stat_start(PROFILE_SECONDS, stat_path)
    perf_record(perf_data, PROFILE_SECONDS, cpus)
    stat_process.wait()
    tx_after, rx_after = bench.flow_counters(client, PG_LOAD)
    elapsed = monotonic() - started

    counters = perf_stat_read(stat_path)
    stat_cycles, _ = stat_sum(counters, cpus, "cycles")
    stat_instructions, _ = stat_sum(counters, cpus, "instructions")
    ref_cycles, counted_seconds = stat_sum(counters, cpus, "ref-cycles")

    # Unhalted reference cycles against the reference cycles the CPUs could have
    # had: the duty cycle, straight out of the counters. The ratio of real
    # cycles to reference ones is the frequency the core actually held.
    capacity = counted_seconds * TSC_HZ
    utilisation = (ref_cycles / capacity) if capacity else float("nan")
    busy_mhz = (stat_cycles / ref_cycles * TSC_HZ / 1e6) if ref_cycles else 0.0

    app_cpus = [APP_CPU]
    others = [cpu for cpu in counters if cpu not in set(cpus)]
    off_datapath_cycles = stat_sum(counters, others, "cycles")[0]
    busiest = sorted(
        ((stat_sum(counters, [cpu], "cycles")[0], cpu) for cpu in counters),
        reverse=True,
    )[:4]

    # Rates rather than raw deltas: the counters are read around the perf window
    # and not inside it, so the packet count that matters is the offered rate
    # times the window perf actually sampled.
    tx_pps = max(0.0, tx_after - tx_before) / elapsed
    rx_pps = max(0.0, rx_after - rx_before) / elapsed
    packets_in = tx_pps * PROFILE_SECONDS
    frames_out = rx_pps * PROFILE_SECONDS
    fanout = (rx_pps / tx_pps) if tx_pps > 0 else 0.0
    delivered_pct = 100.0 * fanout / (copies + 1)

    throttles = perf_throttles(perf_data)
    collected = perf_collect(perf_data, cpus)
    cpu_cycles = collected["cpu_cycles"]
    cpu_idle = collected["cpu_idle"]

    sampled_total = sum(cpu_cycles[cpu] for cpu in cpus)
    sampled_idle = sum(cpu_idle[cpu] for cpu in cpus)

    # The samples say how the cycles were split, perf stat says how many there
    # were. Everything below this line is in counted cycles.
    scale = (stat_cycles / sampled_total) if sampled_total and stat_cycles else 1.0
    if not stat_cycles:
        tqdm.write("  ⚠️  perf stat counted nothing; cycles come from the samples alone")
    self_cycles = collections.Counter(
        {key: cycles * scale for key, cycles in collected["self_cycles"].items()}
    )
    busy = (sampled_total - sampled_idle) * scale

    phases = collections.Counter()
    for (dso, symbol), cycles in self_cycles.items():
        phases[classify(symbol, dso)] += cycles

    prefix = f"{app_name}-{copies}copies"
    os.makedirs(FOLDED_DIR, exist_ok=True)
    folded_path = os.path.join(FOLDED_DIR, prefix + ".folded")
    write_folded(
        collections.Counter(
            {stack: int(cycles * scale) for stack, cycles in collected["folded"].items()}
        ),
        folded_path,
    )
    render_flamegraph(
        folded_path,
        os.path.join(FOLDED_DIR, prefix + ".svg"),
        f"{app_name}, {copies} copies",
        f"{int(publish_pps * (copies + 1))} frames/s, cpu {','.join(str(c) for c in cpus)}",
    )

    hottest = []
    for (dso, symbol), _cycles in self_cycles.most_common():
        if classify(symbol, dso) == "idle" or symbol.startswith("["):
            continue
        hottest.append(symbol)
        if len(hottest) == ANNOTATE_TOP:
            break
    perf_annotate(perf_data, hottest, prefix)

    if not KEEP_PERF_DATA:
        sp.run(["sudo", "rm", "-f", perf_data], check=False)

    summary = {
        "application": app_name,
        "configured_copies": copies,
        "load_fps": int(publish_pps * (copies + 1)),
        "publish_pps": publish_pps,
        "saturated": SATURATE,
        "no_drop_pps": no_drop_pps,
        "rate_capped": rate_capped,
        "search_probes": search_probes,
        "confirm_backoffs": backoffs,
        "window_s": PROFILE_SECONDS,
        "tx_pps": round(tx_pps, 1),
        "rx_pps": round(rx_pps, 1),
        "fanout": round(fanout, 3),
        "delivered_pct": round(delivered_pct, 3),
        "lossy": delivered_pct < MIN_DELIVERED_PCT,
        "datapath_cpus": ",".join(str(cpu) for cpu in cpus),
        "datapath_cpu_source": cpu_source,
        "nic_irqs": ",".join(f"{cpu}:{irq_delta[cpu]}" for cpu in sorted(irq_delta)),
        "datapath_util": round(utilisation, 4),
        "busy_mhz": round(busy_mhz, 1),
        "busy_cycles": int(busy),
        "stat_cycles": int(stat_cycles),
        "sampled_cycles": int(sampled_total),
        "sample_scale": round(scale, 4),
        "throttled": throttles,
        "ipc": round(stat_instructions / stat_cycles, 3) if stat_cycles else 0.0,
        "off_datapath_cycles": int(off_datapath_cycles),
        "busiest_cpus": " ".join(f"{cpu}:{int(value)}" for value, cpu in busiest),
        "app_cpus": ",".join(str(cpu) for cpu in app_cpus),
        "samples": collected["samples"],
        "cycles_per_pkt": round(busy / packets_in, 1) if packets_in else float("nan"),
        "cycles_per_frame": round(busy / frames_out, 1) if frames_out else float("nan"),
        "folded": _under_results(folded_path),
    }

    tqdm.write(
        f"  fan-out {fanout:.2f} of {copies + 1}, delivered {delivered_pct:.2f}%, "
        f"cpu {utilisation * 100:.1f}% busy at {summary['busy_mhz']:.0f} MHz, "
        f"ipc {summary['ipc']:.2f}, "
        f"{summary['cycles_per_pkt']:.0f} cycles/pkt, "
        f"{summary['cycles_per_frame']:.0f} cycles/frame"
    )
    if throttles or abs(scale - 1.0) > 0.05:
        tqdm.write(
            f"  ⚠️  {throttles} throttle records, sampling caught "
            f"{1 / scale * 100:.0f}% of the counted cycles: the totals are still "
            "perf stat's, but the shares of this point are biased"
        )
    if SATURATE and utilisation == utilisation and utilisation < 0.9:
        tqdm.write(
            f"  ⚠️  the no-drop rate left the datapath CPU at {utilisation * 100:.0f}%: "
            "something other than this core is the limit, so these cycles are not "
            "a saturated cost structure"
        )
    if summary["lossy"]:
        tqdm.write(
            f"  ⚠️  {100 - delivered_pct:.2f}% of the fan-out did not come back: "
            "the per-frame cycles of this point are an upper bound"
        )
    quietest = min(
        (stat_sum(counters, [cpu], "cycles")[0] for cpu in cpus), default=0.0
    )
    intruders = [
        (cpu, value)
        for value, cpu in busiest
        if cpu not in set(cpus) and cpu not in set(app_cpus) and value > quietest
    ]
    if intruders:
        tqdm.write(
            "  ⚠️  busier than a profiled CPU: "
            + ", ".join(f"cpu{cpu} ({int(value):,} cycles)" for cpu, value in intruders)
            + " -- the datapath may not be where nic_irqs says it is"
        )

    return summary, self_cycles, phases, busy, packets_in, frames_out


# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------
SUMMARY_FIELDS = (
    "application",
    "configured_copies",
    "load_fps",
    "publish_pps",
    "saturated",
    "no_drop_pps",
    "rate_capped",
    "search_probes",
    "confirm_backoffs",
    "window_s",
    "tx_pps",
    "rx_pps",
    "fanout",
    "delivered_pct",
    "lossy",
    "datapath_cpus",
    "datapath_cpu_source",
    "nic_irqs",
    "datapath_util",
    "busy_mhz",
    "busy_cycles",
    "stat_cycles",
    "sampled_cycles",
    "sample_scale",
    "throttled",
    "ipc",
    "off_datapath_cycles",
    "busiest_cpus",
    "app_cpus",
    "samples",
    "cycles_per_pkt",
    "cycles_per_frame",
    "folded",
)


def _under_results(path):
    relative = os.path.relpath(path, bench.RESULTS_DIR)
    return path if relative.startswith("..") else relative


SYMBOL_FIELDS = (
    "application",
    "configured_copies",
    "phase",
    "symbol",
    "dso",
    "self_cycles",
    "pct_busy",
    "cycles_per_pkt",
    "cycles_per_frame",
)

PHASE_FIELDS = (
    "application",
    "configured_copies",
    "phase",
    "cycles",
    "pct_busy",
    "cycles_per_pkt",
    "cycles_per_frame",
)


def save_csv(path, fieldnames, rows):
    with open(path, "w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)


def symbol_rows(app_name, copies, self_cycles, busy, packets_in, frames_out):
    rows = []
    for (dso, symbol), cycles in self_cycles.most_common():
        rows.append(
            {
                "application": app_name,
                "configured_copies": copies,
                "phase": classify(symbol, dso),
                "symbol": symbol,
                "dso": dso,
                "self_cycles": int(cycles),
                "pct_busy": round(100.0 * cycles / busy, 4) if busy else 0.0,
                "cycles_per_pkt": round(cycles / packets_in, 2) if packets_in else 0.0,
                "cycles_per_frame": round(cycles / frames_out, 3) if frames_out else 0.0,
            }
        )
    return rows


def phase_rows(app_name, copies, phases, busy, packets_in, frames_out):
    rows = []
    for phase, cycles in phases.most_common():
        rows.append(
            {
                "application": app_name,
                "configured_copies": copies,
                "phase": phase,
                "cycles": int(cycles),
                "pct_busy": round(100.0 * cycles / busy, 3) if busy else 0.0,
                "cycles_per_pkt": round(cycles / packets_in, 2) if packets_in else 0.0,
                "cycles_per_frame": round(cycles / frames_out, 3) if frames_out else 0.0,
            }
        )
    return rows


def report_phase_table(phase_rows_all):
    """Cycles per frame out, by stage, per point -- the sweep in one table."""
    if not phase_rows_all:
        return
    points = {}
    for row in phase_rows_all:
        points.setdefault((row["application"], row["configured_copies"]), {})[
            row["phase"]
        ] = row["cycles_per_frame"]

    phases = sorted(
        {phase for values in points.values() for phase in values},
        key=lambda phase: -sum(values.get(phase, 0.0) for values in points.values()),
    )
    phases = [phase for phase in phases if phase != "idle"][:8]

    print("\ncycles per frame out, by stage")
    header = f"{'application':<18}{'copies':>7}" + "".join(
        f"{phase:>14}" for phase in phases
    )
    print(header)
    for (app_name, copies), values in sorted(points.items()):
        line = f"{app_name:<18}{copies:>7}" + "".join(
            f"{values.get(phase, 0.0):>14.1f}" for phase in phases
        )
        print(line)


def report_unclassified(symbol_rows_all):
    """The symbols that fell through the PHASES table, largest first.

    Printed rather than hidden: a large "other" means the table is missing a
    line, and reading the numbers before fixing it is reading a stage of the
    path that has been split in two.
    """
    other = collections.Counter()
    for row in symbol_rows_all:
        if row["phase"] == "other":
            other[row["symbol"]] += row["self_cycles"]
    if not other:
        return
    print("\nUnclassified symbols (add them to PHASES in cycles.py if they matter):")
    for symbol, cycles in other.most_common(10):
        print(f"  {cycles:>14,}  {symbol}")


def main():
    configs = bench.CYCLES_APPS

    iface = bench.check_nic(
        need_inline=any(config.get("inline") for config in configs.values())
    )
    check_perf()

    global TSC_HZ
    TSC_HZ = tsc_hz()
    if not TSC_HZ:
        print(
            "[preflight] no TSC frequency in dmesg: datapath_util and busy_mhz "
            "will be empty, everything else is unaffected"
        )
    else:
        print(f"[preflight] reference cycles tick at {TSC_HZ / 1e6:.0f} MHz")
    if FLAMEGRAPH_PL is None:
        print(
            "[preflight] flamegraph.pl not found: the .folded files are still "
            "written, render them with FlameGraph or upload them to speedscope"
        )

    bench.set_governor("performance")
    saved_ceiling = raise_sampling_ceiling()

    client = setup_trex()
    perf_dir = (
        bench.result("perf") if KEEP_PERF_DATA else tempfile.mkdtemp(prefix="cycles-")
    )
    os.makedirs(perf_dir, exist_ok=True)

    summaries = []
    all_symbols = []
    all_phases = []
    per_app_folded = collections.defaultdict(dict)

    total = sum(len(config.get("clones", [])) for config in configs.values())
    pbar = tqdm(total=total, desc="cycles", unit="point", leave=True)

    try:
        for app_name, config in configs.items():
            load_fps = config.get("load_fps", bench.CYCLES_LOAD_FPS)
            for copies in config.get("clones", []):
                tqdm.write(f"\n=== {app_name} | copies={copies} ===")
                process = bench.launch_app(config, copies)
                if process is None:
                    raise RuntimeError(f"Failed to start {app_name} at {copies} copies")
                pin_to(process, APP_CPU)
                try:
                    (
                        summary,
                        self_cycles,
                        phases,
                        busy,
                        packets_in,
                        frames_out,
                    ) = profile_point(
                        client, iface, app_name, copies, load_fps, perf_dir, process
                    )
                finally:
                    client.stop(ports=PORTS)
                    stop_program(process)

                summaries.append(summary)
                all_symbols.extend(
                    symbol_rows(
                        app_name, copies, self_cycles, busy, packets_in, frames_out
                    )
                )
                all_phases.extend(
                    phase_rows(app_name, copies, phases, busy, packets_in, frames_out)
                )
                per_app_folded[app_name][copies] = os.path.join(
                    FOLDED_DIR, f"{app_name}-{copies}copies.folded"
                )

                save_csv(SUMMARY_CSV, SUMMARY_FIELDS, summaries)
                save_csv(SYMBOLS_CSV, SYMBOL_FIELDS, all_symbols)
                save_csv(PHASES_CSV, PHASE_FIELDS, all_phases)
                pbar.update(1)
    finally:
        pbar.close()
        try:
            client.stop(ports=PORTS)
            client.release(ports=PORTS)
            client.disconnect()
        except Exception:
            pass
        bench.set_governor("schedutil")
        restore_sampling_ceiling(saved_ceiling)
        if not KEEP_PERF_DATA:
            sp.run(["sudo", "rm", "-rf", perf_dir], check=False)

    # The comparison the sweep is for, drawn: the same frames per second out of
    # the fewest copies and out of the most.
    for app_name, folded in per_app_folded.items():
        if len(folded) < 2:
            continue
        low, high = min(folded), max(folded)
        render_diff(
            folded[low],
            folded[high],
            os.path.join(FOLDED_DIR, f"{app_name}-{low}to{high}copies-diff"),
            f"{app_name}: {low} copies to {high} copies",
            "red is what the higher copy count spends and the lower one does not",
        )

    report_phase_table(all_phases)
    report_unclassified(all_symbols)
    print(f"\nWrote {SUMMARY_CSV}\n      {PHASES_CSV}\n      {SYMBOLS_CSV}")
    print(f"      {FOLDED_DIR}/ (folded stacks and flame graphs)")
    print(f"      {ANNOTATE_DIR}/ (instruction-level, for the hottest symbols)")


if __name__ == "__main__":
    main()