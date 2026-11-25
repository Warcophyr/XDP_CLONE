"""Shared bits for the three microbenchmarks: where things live, what the NIC
has to look like, and the list of applications under test.

The rest of each script is left as it was, so that numbers taken before and
after this refactor stay comparable.
"""

import os
import shlex
import subprocess as sp
import sys

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
APPS_DIR = os.path.join(BASE_DIR, "apps")
PROFILES_DIR = os.path.join(BASE_DIR, "profiles")
RESULTS_DIR = os.path.join(BASE_DIR, "results")

# Paths are anchored to this file rather than to the working directory: the
# scripts used to only work when run from their own directory, and silently
# wrote their CSVs wherever they were started from.


def profile(name):
    return os.path.join(PROFILES_DIR, name)


def _gather_mode():
    """BENCH_GATHER, normalised: "" (off), "1" or "only". See the gather tables."""
    mode = os.environ.get("BENCH_GATHER", "").strip().lower()
    return "" if mode in ("", "0", "no", "off") else mode


def result(name):
    """Path of an output CSV, with its directory created if it is not there yet.

    With BENCH_GATHER set the run measures a different driver and a different
    set of apps, so it writes under results/gather/ instead: the same file names
    in results/ hold the reference runs, and must not be overwritten by it.
    """
    directory = os.path.join(RESULTS_DIR, "gather") if _gather_mode() else RESULTS_DIR
    # BENCH_RESULTS_SUBDIR=<name> keeps one run apart from the others, e.g.
    # the same apps measured on a different driver.
    sub = os.environ.get("BENCH_RESULTS_SUBDIR", "").strip().strip("/")
    if sub:
        directory = os.path.join(directory, sub)
    os.makedirs(directory, exist_ok=True)
    return os.path.join(directory, name)


def app(directory, binary):
    """Command line for one application under test, minus the copy count.

    $ETH is left in the string for os.path.expandvars() to fill in, the way the
    scripts have always done it.
    """
    return f"sudo {os.path.join(APPS_DIR, directory, binary)} $ETH"


SWEEP = [0, 1, 2, 4, 8, 16, 32, 64]


# ---------------------------------------------------------------------------
# Applications under test
#
# The -tstamp builds are the ones the latency test needs: they strip TRex's
# latency magic from every copy but one, so that the generator gets a single
# sample per packet it sent instead of n+1 duplicates. Everything else uses the
# plain builds.
#
# 'inline' marks the applications that stamp an A-XDP TX descriptor, and
# therefore need xdp_tx_mpwqe off to be measuring anything at all.
#
# The two inline builds are not the same experiment. inline-xdp-clone stamps the
# original, which puts the driver on its shared-page path: one page for the
# whole batch, no memcpy per copy. inline-xdp-clone-tstamp cannot do that -- its
# latency magic is a per-copy edit of the payload -- so it stamps on the copies
# and stays on the copy path, measuring the inline header rather than the page.
# See README.md.
# ---------------------------------------------------------------------------
# Latency is measured on a probe stream that is never cloned, while the fan-out
# load runs beside it (profiles/clonlat.py).
#
# The load is held at a constant *frame* rate, not a constant publish rate: the
# publish rate for a given copy count is LATENCY_LOAD_FPS // (copies + 1), so
# every point of the sweep offers the machine the same work and the difference
# between the columns is the fan-out mechanism rather than the load. A constant
# publish rate does not do that -- the offered load then grows with the copy
# count, 65-fold from one end of the sweep to the other, and the two effects
# cannot be told apart. It also put the last point beyond capacity (the fan-out
# came out as 40, 36 and 1 copies instead of 64) while leaving the first point
# almost idle, which is where the run-to-run spread at low copy counts came
# from.
#
# 500k frames/s sits under every application's measured no-drop rate at every
# copy count (results/ndr_summary.csv). The binding case is tc-clone at 64
# copies, whose NDR is 1.03 Mframes/s, so this is about half of it; for the two
# XDP applications it is a far smaller fraction, which is unavoidable when
# comparing datapaths an order of magnitude apart in capacity.
LATENCY_LOAD_FPS = 500_000
LATENCY_PROBE_PPS = 1_000


def latency_load_pps(copies):
    """Publish rate that puts LATENCY_LOAD_FPS frames/s on the wire at @copies.

    Rounded down and floored at 1, so that even a very large copy count still
    offers some load rather than none.
    """
    if LATENCY_LOAD_FPS <= 0:
        return 0
    return max(1, LATENCY_LOAD_FPS // (copies + 1))

LATENCY_APPS = {
    "xdp-clone": {
        "base_command": app("xdp-clone-tstamp", "xdp_clone"),
        "clones": [0, 1, 2, 4, 8, 16, 32, 64],
    },
    "inline-xdp-clone": {
        "base_command": app("inline-xdp-clone-tstamp", "inline_xdp_clone"),
        "clones": [0, 1, 2, 4, 8, 16, 32, 64],
        "inline": True,
    },
    "tc-clone": {
        "base_command": app("tc-clone-tstamp", "tc_clone"),
        "clones": [0, 1, 2, 4, 8, 16, 32, 64],
    },
    # The -tstamp build bounces the probe (UDP 8902) back with a plain XDP_TX and
    # broadcasts everything else, like the other -tstamp apps. The plain build
    # would broadcast the probe too, and the histogram would hold copies + 1
    # samples per probe packet sent.
    "xdp-bpf-f-broadcast": {
        "base_command": app("xdp-bpf-f-broadcast-tstamp", "xdp_bpf_f_broadcast"),
        "clones": SWEEP,
    },
}

THROUGHPUT_APPS = {
    "xdp-clone": {
        "base_command": app("xdp-clone", "xdp_clone"),
        "clones": [0, 1, 2, 4, 8, 16, 32, 64],
    },
    "inline-xdp-clone": {
        "base_command": app("inline-xdp-clone", "inline_xdp_clone"),
        "clones": [0, 1, 2, 4, 8, 16, 32, 64],
        "inline": True,
    },
    "tc-clone": {
        "base_command": app("tc-clone", "tc_clone"),
        "clones": [0, 1, 2, 4, 8, 16, 32, 64],
    },
    "xdp-bpf-f-broadcast": {
        "base_command": app("xdp-bpf-f-broadcast", "xdp_bpf_f_broadcast"),
        "clones": SWEEP,
    },

    # "xdp-clone": {
    #         "base_command": app("xdp-clone", "xdp_clone"),
    #         "clones": [0],
    # },
    # "inline-xdp-clone": {
    #                 "base_command": app("inline-xdp-clone", "inline_xdp_clone"),
    #                 "clones": [0],
    #                 "inline": True,
    # },
        
}


# ---------------------------------------------------------------------------
# Applications under the cycle profile (cycles.py)
# ---------------------------------------------------------------------------
# The plain builds, not the -tstamp ones: the question here is where the time
# goes on the datapath the throughput numbers describe, and inline-xdp-clone is
# only on its shared-page path in the plain build.
#
# The sweep is 8 to 32 copies. That is the range where the three mechanisms
# have already separated in the throughput tests and where the per-copy work
# dominates what the machine does; copies=0 and 1 are mostly the fixed cost of
# an RX cycle, and 64 is past the point where tc-clone keeps up. Add the ends
# back to the "clones" lists below if a whole curve is wanted -- nothing in the
# script assumes the range.
#
# The load is held at a constant *frame* rate, as in the latency test: the
# publish rate is load_fps // (copies + 1), so every point puts the same number
# of frames on the wire and the difference between the per-frame columns is the
# fan-out rather than the offered load.
#
# The rate is per application because their capacities are an order of
# magnitude apart and a single one cannot keep all three both busy and
# lossless. tc-clone's measured no-drop rate is 1.03 Mframes/s at 64 copies
# (results/ndr_summary.csv), so it gets 600 kframes/s here; the two XDP
# applications are several Mframes/s and take the 1 Mframe/s default. Neither
# number is a capacity measurement -- it is a load chosen to keep the point
# lossless, and cycles.py writes out delivered_pct and lossy so that a point
# that was not can be thrown away rather than read.
CYCLES_LOAD_FPS = 1_000_000


def cycles_load_pps(copies, load_fps=None):
    """Publish rate that puts @load_fps frames/s on the wire at @copies."""
    fps = CYCLES_LOAD_FPS if load_fps is None else load_fps
    if fps <= 0:
        return 0
    return max(1, int(fps) // (copies + 1))


CYCLES_APPS = {
    "xdp-clone": {
        "base_command": app("xdp-clone", "xdp_clone"),
        "clones": [8, 16, 32],
    },
    "inline-xdp-clone": {
        "base_command": app("inline-xdp-clone", "inline_xdp_clone"),
        "clones": [8, 16, 32],
        "inline": True,
    },
    "tc-clone": {
        "base_command": app("tc-clone", "tc_clone"),
        "clones": [8, 16, 32],
        "load_fps": 600_000,
    },
    # Stock-kernel fan-out: every copy is an xdpf_clone() (page + memcpy) queued
    # through the devmap and sent with ndo_xdp_xmit, rather than built in the
    # driver's RX loop. cycles.py charges the devmap to "clone-helper".
    "xdp-bpf-f-broadcast": {
        "base_command": app("xdp-bpf-f-broadcast", "xdp_bpf_f_broadcast"),
        "clones": [8, 16, 32],
    },
}

# ---------------------------------------------------------------------------
# Gather applications (opt-in)
# ---------------------------------------------------------------------------
# The gather counterparts of the inline apps (apps/gather-xdp-clone*), each
# built twice from one source: "gather-xdp-clone" hands the header to the NIC
# through the driver's header ring and an extra data segment (AXDP_TX_GATHER),
# "gather-inline-ref" inlines the very same header into the WQE. Same program,
# same header, byte-identical frames: the pair isolates the mechanism. Both are
# on the shared-page path. Neither compares directly with inline-xdp-clone,
# whose frames carry no header at all.
#
# Opt-in, so that the default runs stay exactly what they were:
#
#   BENCH_GATHER=1     the default tables, plus these
#   BENCH_GATHER=only  these alone
#
# 'gather' marks the apps that need the gather driver *loaded*. A driver
# without it masks the flag off and inlines the header instead, so a run on
# the wrong driver gives a full set of numbers for the wrong mechanism:
# launch_app() checks the loaded module against GATHER_KO and refuses if they
# differ.
GATHER_KO = os.environ.get(
    "BENCH_GATHER_KO",
    os.path.join(BASE_DIR, "..", "mellanox-clone-xdp",
                 "mellanox-out-of-tree-clone", "mlx5", "core", "mlx5_core.ko"),
)
GATHER_CLONES = [0, 1, 2, 4, 8, 16, 32, 64]

GATHER_THROUGHPUT_APPS = {
    "gather-xdp-clone": {
        "base_command": app("gather-xdp-clone", "gather_xdp_clone"),
        "clones": GATHER_CLONES,
        "inline": True,
        "gather": True,
    },
    "gather-inline-ref": {
        "base_command": app("gather-xdp-clone", "gather_xdp_clone_inline"),
        "clones": GATHER_CLONES,
        "inline": True,
        # Inline only: runs on any A-XDP driver, gather or not, which is
        # what lets it measure the gather patch's cost to the inline path.
        "gather": False,
    },
}

GATHER_LATENCY_APPS = {
    "gather-xdp-clone": {
        "base_command": app("gather-xdp-clone-tstamp", "gather_xdp_clone"),
        "clones": GATHER_CLONES,
        "inline": True,
        "gather": True,
    },
    "gather-inline-ref": {
        "base_command": app("gather-xdp-clone-tstamp", "gather_xdp_clone_inline"),
        "clones": GATHER_CLONES,
        "inline": True,
        # Inline only: runs on any A-XDP driver, gather or not, which is
        # what lets it measure the gather patch's cost to the inline path.
        "gather": False,
    },
}

GATHER_CYCLES_APPS = {
    name: {**config, "clones": [8, 16, 32]}
    for name, config in GATHER_THROUGHPUT_APPS.items()
}


def _merge_gather_apps():
    mode = _gather_mode()
    if not mode:
        return
    pairs = ((THROUGHPUT_APPS, GATHER_THROUGHPUT_APPS),
             (LATENCY_APPS, GATHER_LATENCY_APPS),
             (CYCLES_APPS, GATHER_CYCLES_APPS))
    for table, extra in pairs:
        if mode == "only":
            table.clear()
        table.update(extra)


_merge_gather_apps()


def _restrict_clones():
    """BENCH_CLONES=0,8 runs only those copy counts, in every table, and
    BENCH_APPS=a,b only those applications.

    For a quick look without editing the tables; unset, nothing changes.
    """
    apps = [a.strip() for a in os.environ.get("BENCH_APPS", "").split(",") if a.strip()]
    if apps:
        for table in (THROUGHPUT_APPS, LATENCY_APPS, CYCLES_APPS):
            for name in list(table):
                if name not in apps:
                    del table[name]
    raw = os.environ.get("BENCH_CLONES", "").strip()
    if not raw:
        return
    wanted = [int(x) for x in raw.split(",") if x.strip()]
    for table in (THROUGHPUT_APPS, LATENCY_APPS, CYCLES_APPS):
        for config in table.values():
            config["clones"] = list(wanted)


_restrict_clones()


def _module_srcversion(ko=None):
    """srcversion of the loaded mlx5_core, or of the .ko at @ko."""
    if ko is None:
        try:
            with open("/sys/module/mlx5_core/srcversion") as f:
                return f.read().strip()
        except OSError:
            return None
    out = sp.run(["modinfo", "-F", "srcversion", ko],
                 capture_output=True, text=True)
    return out.stdout.strip() or None


# A string only the gather driver has (en/xdp.c, mlx5e_xdp_read_tx_desc()).
# The srcversion match alone is not enough: GATHER_KO sits in the same tree as
# the reference driver, and a .ko not rebuilt since the `gather` checkout
# matches the loaded reference module perfectly well.
GATHER_KO_MARKER = b"gather header on an SQ with no header ring"


def check_gather_driver():
    """Refuse unless GATHER_KO is a gather build and it is the one loaded."""
    try:
        with open(GATHER_KO, "rb") as f:
            is_gather = GATHER_KO_MARKER in f.read()
    except OSError as e:
        raise RuntimeError(
            f"cannot read {GATHER_KO} ({e}); build the gather driver "
            "or point BENCH_GATHER_KO at it") from e
    if not is_gather:
        raise RuntimeError(
            f"{GATHER_KO} is not a gather build: rebuild it from the "
            "mellanox-clone-xdp `gather` branch and load it")
    loaded = _module_srcversion()
    wanted = _module_srcversion(GATHER_KO)
    if wanted is None:
        raise RuntimeError(
            f"cannot read srcversion of {GATHER_KO}; build the gather driver "
            "or point BENCH_GATHER_KO at it")
    if loaded != wanted:
        raise RuntimeError(
            f"the loaded mlx5_core ({loaded}) is not the gather build "
            f"({wanted}, {GATHER_KO}). Load it first (its Makefile's `reload`): "
            "the old driver would silently inline the header instead.")


# ---------------------------------------------------------------------------
# NIC preflight
# ---------------------------------------------------------------------------
# Two mlx5 private flags decide whether the driver features under test are
# reachable at all, and getting either wrong produces a full set of
# plausible-looking numbers that measure something else:
#
#   rx_striding_rq off  the XDP_CLONE_* actions are only implemented in
#                       mlx5e_skb_from_cqe_linear(), the legacy-RQ path. With
#                       striding RQ the RX path goes through mlx5e_xdp_handle(),
#                       which does not know the actions and drops the packets.
#   xdp_tx_mpwqe off    the A-XDP TX descriptor is only read on the regular-WQE
#                       path. An MPWQE session shares one eseg between many
#                       packets, so the inline header is ignored -- the packet
#                       still goes out, just without the header, and the
#                       benchmark measures a plain clone.
REQUIRED_PRIV_FLAGS = {
    "rx_striding_rq": "off",
    "xdp_tx_mpwqe": "off",
}


def _read_priv_flags(iface):
    out = sp.run(
        ["sudo", "ethtool", "--show-priv-flags", iface],
        capture_output=True,
        text=True,
    )
    if out.returncode != 0:
        raise RuntimeError(
            f"ethtool --show-priv-flags {iface} failed: {out.stderr.strip()}"
        )

    flags = {}
    for line in out.stdout.splitlines():
        if ":" not in line:
            continue
        name, _, value = line.partition(":")
        flags[name.strip()] = value.strip()
    return flags


def check_nic(iface=None, need_inline=False):
    """Refuse to start unless the NIC is set up the way the tests assume.

    Loud and up front: every one of these mistakes yields a complete set of
    numbers that look fine and mean nothing.
    """
    iface = iface or os.environ.get("ETH")
    if not iface:
        raise RuntimeError("ETH is not set; export ETH=<ifname> before running")

    flags = _read_priv_flags(iface)
    wanted = dict(REQUIRED_PRIV_FLAGS)
    if not need_inline:
        # Only the inline applications care about this one.
        wanted.pop("xdp_tx_mpwqe")

    wrong = {
        name: flags.get(name)
        for name, expected in wanted.items()
        if flags.get(name) != expected
    }
    if wrong:
        fixes = "\n".join(
            f"  sudo ethtool --set-priv-flags {iface} {name} {wanted[name]}"
            for name in wrong
        )
        raise RuntimeError(
            f"{iface} is not set up for these tests: "
            + ", ".join(f"{n}={v}" for n, v in wrong.items())
            + "\nFix it with:\n"
            + fixes
        )

    print(f"[preflight] {iface}: " + ", ".join(f"{n}={flags[n]}" for n in wanted))
    return iface


# ---------------------------------------------------------------------------
# CPU governor
# ---------------------------------------------------------------------------
def cpu_list():
    """Every CPU that has a cpufreq governor, not the first nine of them."""
    cpus = []
    base = "/sys/devices/system/cpu"
    for entry in sorted(os.listdir(base)):
        if not entry.startswith("cpu") or not entry[3:].isdigit():
            continue
        if os.path.exists(os.path.join(base, entry, "cpufreq", "scaling_governor")):
            cpus.append(int(entry[3:]))
    return cpus


def set_governor(governor):
    cpus = cpu_list()
    if not cpus:
        print("No cpufreq governor to set (driver missing?), skipping")
        return

    failed = []
    for core in cpus:
        path = f"/sys/devices/system/cpu/cpu{core}/cpufreq/scaling_governor"
        try:
            sp.run(
                ["sudo", "tee", path],
                input=governor,
                text=True,
                stdout=sp.DEVNULL,
                check=True,
            )
        except sp.CalledProcessError:
            failed.append(core)

    if failed:
        print(f"governor {governor}: failed on cores {failed}")
    else:
        print(f"governor {governor}: set on {len(cpus)} cores")


# ---------------------------------------------------------------------------
# Starting and stopping the application under test
# ---------------------------------------------------------------------------
# One copy of this, shared by the three scripts, which used to carry three
# identical ones. Two things are different from those:
#
#   - stderr is folded into stdout and the last lines are kept. The old code
#     left stderr on a pipe nobody read, so a program that said much on it would
#     block on a full pipe forever, and a program that failed to start reported
#     nothing but "timeout".
#   - terminate() is given a deadline and followed by kill(). A program that
#     does not go away leaves its XDP program attached to the interface, and the
#     next measurement runs against it.
import collections
import threading

from tqdm import tqdm

READY_MARK = "bpf program attached"


def launch_program(base_command, clones, ready_timeout=15):
    command = os.path.expandvars(f"{base_command} {clones}")
    tqdm.write("Running command: " + command)

    try:
        process = sp.Popen(
            shlex.split(command),
            stdout=sp.PIPE,
            stderr=sp.STDOUT,
            text=True,
            bufsize=1,
        )
    except Exception as exc:
        tqdm.write("Exception occurred while running command: " + str(exc))
        return None

    ready = threading.Event()
    tail = collections.deque(maxlen=20)

    def read_output():
        for line in process.stdout:
            tail.append(line.rstrip())
            if READY_MARK in line.lower():
                ready.set()

    threading.Thread(target=read_output, daemon=True).start()

    if ready.wait(timeout=ready_timeout):
        tqdm.write("Program ready")
        return process

    tqdm.write(f"Timeout: ready signal not received in {ready_timeout}s")
    if tail:
        tqdm.write("Last output from the program:")
        for line in tail:
            tqdm.write("  " + line)
    stop_program(process)
    return None


def launch_app(config, copies, ready_timeout=15):
    """launch_program() for one entry of an *_APPS table, at @copies copies.

    Every application takes the copy count as-is and puts copies + 1 frames on
    the wire; xdp-bpf-f-broadcast turns it into copies + 1 devmap slots itself.
    """
    if config.get("gather"):
        check_gather_driver()
    return launch_program(config["base_command"], copies, ready_timeout)


def stop_program(process, timeout=5):
    if process is None or not hasattr(process, "terminate"):
        return
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=timeout)
        except sp.TimeoutExpired:
            tqdm.write(
                f"Program did not exit in {timeout}s after SIGTERM, killing it "
                "(check that no XDP program is left attached)"
            )
            process.kill()
            process.wait()
    tqdm.write("Program terminated.")


# ---------------------------------------------------------------------------
# Latency out of TRex's per-pg_id stats
# ---------------------------------------------------------------------------
# One implementation, shared by lat.py and no-drop-throughput.py, because the
# one they used to carry was wrong in a way that is worth writing down.
#
# After clear_pgid_stats(clear_latency_stats=True) the *histogram* TRex hands
# back is correct: trex_stl_stats.py subtracts the reference bucket by bucket,
# so it describes exactly the window since the clear. 'total_max' is not. The
# client zeroes it at the clear and then rebuilds it from 'last_max' -- the max
# of the server's most recent sampling interval -- and only at the moments
# get_pgid_stats() is called. Clear, sleep five seconds, read once, and
# total_max describes the last fraction of a second while the histogram
# describes all five.
#
# That is where percentiles above the maximum came from: the old code passed
# total_max in as the top of the range and clamped every bucket to it, so a
# 400 us bucket was reported as a p50 of 400 next to a max of 8. The fix is not
# to involve total_max at all -- the histogram already carries the range.
#
# TRex's buckets are logarithmic and keyed by their lower bound, and the
# documented meaning of {100: 13} is "13 packets between 100 and 200 usec", so
# the upper bound of a bucket is the next key that exists in the scale, not the
# next key present in the dict.

LATENCY_PERCENTILES = (50, 90, 95, 99)


def _bucket_upper(lo):
    """Upper bound of TRex's logarithmic bucket whose lower bound is @lo.

    The scale runs 1..9, 10..90, 100..900, ... so the step at any magnitude is
    the magnitude itself: bucket 300 ends at 400, bucket 900 at 1000.

    Bucket 0 is the exception: the formula would make it one microsecond wide,
    when in the histograms TRex actually returns it is the whole [0, 10) decade
    -- 0 and 10 are adjacent keys with nothing between them. Getting this wrong
    put p50 at 0.5 us for every run whose latency sat in that first bucket,
    which is how the summary ended up reporting a median below its own minimum.
    """
    if lo <= 0:
        return 10.0
    step = 10 ** (len(str(int(lo))) - 1)
    return lo + step


def histogram_percentiles(histogram, percentiles=LATENCY_PERCENTILES):
    """Interpolate @percentiles out of a TRex latency histogram.

    Returns {percentile: usec}, plus the highest populated bucket's upper bound
    under the key 'max', or None if the histogram is empty.
    """
    buckets = sorted(
        (float(lo), int(count)) for lo, count in histogram.items() if int(count) > 0
    )
    if not buckets:
        return None

    total = sum(count for _, count in buckets)
    out = {}

    for percentile in percentiles:
        target = (percentile / 100.0) * total
        cumulative = 0
        value = buckets[-1][0]

        for lo, count in buckets:
            previous = cumulative
            cumulative += count
            if cumulative >= target:
                fraction = (target - previous) / count
                fraction = min(1.0, max(0.0, fraction))
                value = lo + fraction * (_bucket_upper(lo) - lo)
                break

        out[percentile] = value

    out["max"] = _bucket_upper(buckets[-1][0])
    return out


def corrected_histogram(stats, pg_id):
    """The probe's latency histogram with its first bucket rebuilt.

    Returns (histogram, info). TRex's bucket "0" -- every sample under 10 us --
    cannot be trusted. CTimeHistogram::Add() keeps those samples out of the
    buckets and only counts them; dump_json() then reports that count through
    m_short_latency, which is never initialised or reset and only ever grows.
    So the bucket holds the largest number of sub-10-us samples any earlier
    run on that server produced, not the current window's. Whenever the
    window has fewer of them than the high-water mark -- the usual case on a
    machine whose round trip is about 10 us -- the histogram looks like it
    holds a few percent of the packets: 1% to 100% on identical runs.

    The buckets from 10 us up are exact and rx_pkts counts the very same
    packets (both are incremented in RXLatency::handle_correct_flow), so what
    is under 10 us is what is left: rx_pkts minus those buckets. Both come out
    of the one get_pgid_stats() call, hence the one window.

    info: {"rx": rx_pkts, "above": samples in buckets >= 10 us,
           "below": rebuilt bucket 0, "raw_total": what TRex reported,
           "short": True if rx_pkts was less than the exact buckets} -- the
    last flags a window where the two counters disagree (packets in flight at
    the read), which the caller may want to say out loud.
    """
    section = stats.get("latency") or {}
    entry = section.get(pg_id, section.get(str(pg_id)))
    raw = ((entry or {}).get("latency") or {}).get("histogram", {}) or {}

    flows = stats.get("flow_stats") or {}
    flow = flows.get(pg_id, flows.get(str(pg_id)))
    if not flow:
        raise RuntimeError(f"No flow_stats for pg_id={pg_id}: cannot rebuild bucket 0.")
    rx = int(counter_total(flow.get("rx_pkts", {}), "rx_pkts"))

    histogram = {int(k): int(v) for k, v in raw.items() if int(k) != 0 and int(v) > 0}
    above = sum(histogram.values())
    below = rx - above
    if below > 0:
        histogram[0] = below
    info = {
        "rx": rx,
        "above": above,
        "below": max(below, 0),
        "raw_total": sum(int(v) for v in raw.values()),
        "short": below < 0,
    }
    return histogram, info


def latency_sample(client, pg_id=1):
    """min / avg / p50..p99 / max for @pg_id since the last clear, or None.

    'max' is the top of the highest populated bucket rather than TRex's
    total_max, for the reason above; it is therefore a bucket bound and not an
    observed value, which is also true of the percentiles.
    """
    stats = client.get_pgid_stats([pg_id])
    section = stats.get("latency") or {}
    entry = section.get(pg_id, section.get(str(pg_id)))
    if not entry:
        return None

    values = entry.get("latency", {})
    histogram, _ = corrected_histogram(stats, pg_id)
    percentiles = histogram_percentiles(histogram)
    if percentiles is None:
        return None

    sample = {
        "lat_min": float(values.get("total_min", float("nan"))),
        "lat_avg": float(values.get("average", float("nan"))),
        "lat_max": percentiles.pop("max"),
    }
    for percentile, usec in percentiles.items():
        sample[f"lat_p{percentile}"] = usec

    err = entry.get("err_cntrs", {}) or {}
    sample["lat_dup"] = int(err.get("dup", 0))
    sample["lat_seq_err"] = int(err.get("seq_too_high", 0)) + int(
        err.get("seq_too_low", 0)
    )
    return sample


# ---------------------------------------------------------------------------
# Per-pg_id packet counters
# ---------------------------------------------------------------------------
def counter_total(counter_values, counter_name="counter"):
    """Total of one of TRex's flow_stats counters.

    The dict is per-port ({0: 12, 1: 0, 'total': 12}) except when it is not, so
    'total' is used when it is there and the numeric keys are summed when it is
    missing.
    """
    if not isinstance(counter_values, dict) or not counter_values:
        raise RuntimeError(f"Missing {counter_name} stats.")

    if "total" in counter_values:
        return float(counter_values["total"])

    total = 0.0
    found = False
    for key, value in counter_values.items():
        if isinstance(key, int) or (isinstance(key, str) and key.isdigit()):
            total += float(value)
            found = True

    if not found:
        raise RuntimeError(f"Cannot compute total for {counter_name}.")
    return total


def flow_counters(client, pg_id):
    """(tx_pkts, rx_pkts) of @pg_id, both totals over the ports."""
    stats = client.get_pgid_stats([pg_id])
    flow_section = stats.get("flow_stats")
    if not flow_section:
        raise RuntimeError("No flow_stats section returned by TRex.")

    entry = flow_section.get(pg_id, flow_section.get(str(pg_id)))
    if not entry:
        raise RuntimeError(f"No flow_stats for pg_id={pg_id}.")

    return (
        counter_total(entry.get("tx_pkts", {}), "tx_pkts"),
        counter_total(entry.get("rx_pkts", {}), "rx_pkts"),
    )


LATENCY_FIELDS = (
    "lat_min",
    "lat_avg",
    "lat_p50",
    "lat_p90",
    "lat_p95",
    "lat_p99",
    "lat_max",
)