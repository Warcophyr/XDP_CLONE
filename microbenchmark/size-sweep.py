"""Frame-size sweep: how each fan-out mechanism scales with the size of what it
copies.

Every other test here sends one frame size, so they cannot say the one thing
the size changes: xdp-clone and xdp-bpf-f-broadcast pay a page and a memcpy of
the whole frame *per copy*, tc-clone pays an skb per copy but shares the data,
and inline-xdp-clone's shared-page path emits every copy out of the one RX page
and copies nothing. The expectation, which this measures rather than assumes:

  xdp-clone, xdp-bpf-f-broadcast   per-frame cost grows with the size
  tc-clone                         flat, and high
  inline-xdp-clone                 flat, and low

Two numbers per (size, application, copy count):

  NDR       the highest rate that delivers the whole fanout, capped at the
            link's line rate for that size. At large frames every mechanism
            may reach line rate, and then the NDR says nothing -- which is the
            reason for the second number.
  CPU cost  unhalted DUT cycles per frame put on the wire, at a fixed frame
            rate that every application sustains (the same constant-frame-rate
            rule as the latency and cycles tests). This is the number that
            still separates the mechanisms once the link is the limit: what
            fanning out a 3 KB frame costs, not how many of them fit in 100G.

The CPU is perf's unhalted-cycles count over the measurement window, all cores
(/proc/stat misses softirq on idle cores on this kernel; see
unhalted_cycles_per_s), minus
what the same cores did with the application attached and no traffic. So this
script has to run *on the DUT* (as the other scripts do: ETH is a local
interface), and anything else busy on the DUT during a run is charged to the
fan-out. RSS spreads the profile's flows over every queue, which is what makes
"all cores" the right denominator.

Frame sizes are L2 bytes without the FCS (zipf-profile.py's packet_size). Above
1514 the DUT's MTU has to be raised, and mlx5 refuses a non-multi-buffer XDP
program above an MTU of 3498 on the legacy RQ -- so the default sweep stops at
3498 + 14. The script checks the DUT's MTU; TRex's port MTU it cannot check, and
a TRex that drops oversized frames shows up as a fanout of 0.

    export ETH=enp52s0f1np1
    sudo ip link set $ETH mtu 3498          # for anything above 1514
    python3 size-sweep.py                   # every app, default sizes/copies
    python3 size-sweep.py --apps inline-xdp-clone,xdp-clone --copies 4 \\
                          --sizes 64,1024,3000
    python3 plot_size_sweep.py

Output: results/size_sweep_probes.csv (every probe) and
results/size_sweep_summary.csv (one row per point).
"""

import argparse
import csv
import os
import statistics
import subprocess as sp
import sys
from time import sleep, monotonic

from tqdm import tqdm

sys.path.append("/trex/v3.08/automation/trex_control_plane/interactive")
from trex.stl.api import STLClient, STLProfile

import bench_common as bench

PROFILE_FILE = bench.profile("zipf-profile.py")
PROBES_CSV = bench.result("size_sweep_probes.csv")
SUMMARY_CSV = bench.result("size_sweep_summary.csv")

PORTS = [0]
TREX_SERVER = "100.78.72.16"

# 64 is the reference row every other test uses; 1514 is a full standard
# frame; 3512 is the largest an XDP program without frags can see on mlx5.
DEFAULT_SIZES = [64, 256, 512, 1024, 1514, 2048, 3072, 3512]
# Few copies, the page_pool cliff, and well past it.
DEFAULT_COPIES = [1, 4, 16]

# The same constant frame rate as the latency test, and for the same reason:
# it sits under every application's NDR at 64 B up to 64 copies. At 3512 B it
# is 14 Gbit/s of egress, well under the link.
DEFAULT_LOAD_FPS = bench.LATENCY_LOAD_FPS

WARMUP_SECONDS = 2
MEASURE_SECONDS = 4
DRAIN_SECONDS = 1.0
IDLE_SECONDS = 2.0
MIN_DELIVERED_PCT = 99.0

# The packet-rate ceiling the other scripts use, kept as the cap for small
# frames, where the line rate in frames is above what TRex is asked to receive.
RX_CAP_MPPS = 30.0

NDR_START_TX_MPPS = 0.25
NDR_BINARY_STEPS = 8
NDR_MIN_RATE_STEP_MPPS = 0.01

# Preamble + SFD (8) and inter-frame gap (12), plus the FCS (4) that
# packet_size leaves out: what a frame occupies on the wire beyond its L2
# bytes.
WIRE_OVERHEAD = 24
XDP_MAX_MTU = 3498


# ---------------------------------------------------------------------------
# Line rate
# ---------------------------------------------------------------------------
def link_speed_mbps(iface):
    with open(f"/sys/class/net/{iface}/speed") as f:
        speed = int(f.read().strip())
    if speed <= 0:
        raise RuntimeError(f"{iface} reports speed {speed}: is the link up?")
    return speed


def line_rate_mpps(size, speed_mbps):
    return speed_mbps / ((size + WIRE_OVERHEAD) * 8.0)


def wire_gbps(mpps, size):
    return mpps * (size + WIRE_OVERHEAD) * 8.0 / 1000.0


def rx_cap_mpps(size, speed_mbps):
    return min(RX_CAP_MPPS, line_rate_mpps(size, speed_mbps))


def tx_cap_mpps(size, copies, speed_mbps):
    # The DUT sends copies + 1 frames per frame it receives, out of the same
    # port, so its egress is what reaches line rate first.
    return rx_cap_mpps(size, speed_mbps) / (copies + 1)


def check_mtu(iface, sizes):
    with open(f"/sys/class/net/{iface}/mtu") as f:
        mtu = int(f.read().strip())
    need = max(sizes) - 14
    if need > XDP_MAX_MTU:
        raise RuntimeError(
            f"a {max(sizes)}-byte frame needs an MTU of {need}, above the "
            f"{XDP_MAX_MTU} mlx5 allows a non-multi-buffer XDP program"
        )
    if mtu < need:
        raise RuntimeError(
            f"{iface} has MTU {mtu}; a {max(sizes)}-byte frame needs {need}.\n"
            f"Fix it with:\n  sudo ip link set {iface} mtu {need}"
        )
    print(f"[preflight] {iface}: mtu={mtu} (largest frame {max(sizes)} B)")


# ---------------------------------------------------------------------------
# DUT CPU, out of /proc/stat
# ---------------------------------------------------------------------------
def unhalted_cycles_per_s(seconds):
    """Unhalted cycles per second summed over every CPU, from perf.

    Not /proc/stat: this kernel has no CONFIG_IRQ_TIME_ACCOUNTING, and with the
    tick stopped in idle (NOHZ) a softirq that runs on an otherwise idle core is
    never charged to anyone, so the fan-out reads as nearly free until a core
    saturates. The cycles counter stops while a core is halted in idle, so it
    counts exactly the work done.
    """
    out = sp.run(["sudo", "perf", "stat", "-a", "-e", "cycles", "-x,",
                  "--", "sleep", str(seconds)], capture_output=True, text=True)
    for line in out.stderr.splitlines():
        fields = line.split(",")
        if len(fields) > 2 and fields[2] == "cycles" and fields[0].isdigit():
            return float(fields[0]) / seconds
    raise RuntimeError(f"perf stat gave nothing usable: {out.stderr.strip()}")


def idle_cycles():
    """What the DUT's CPUs do with the application attached and no traffic."""
    return unhalted_cycles_per_s(IDLE_SECONDS)


# ---------------------------------------------------------------------------
# TRex
# ---------------------------------------------------------------------------
def _port_counters(client):
    stats = client.get_stats(ports=PORTS)
    port = stats.get(PORTS[0], stats.get(str(PORTS[0])))
    if port is None:
        raise RuntimeError(f"No stats for port {PORTS[0]}")
    return float(port["opackets"]), float(port["ipackets"])


def connect_trex():
    client = STLClient(server=TREX_SERVER)
    client.connect()
    client.acquire(ports=PORTS, force=True)
    return client


def release_trex(client):
    """Leave the TRex port without streams, then disconnect.

    A client that connects syncs every stream already on the port. With the
    thousands of Zipf streams a run leaves behind, that reply takes TRex's RPC
    thread past its 1 s watchdog and TRex aborts (TrexRpcCmdGetAllStreams in
    the crash trace). Found by vladimiro's no-drop-zip.py, which does the same.
    """
    try:
        client.stop(ports=PORTS)
        client.reset(ports=PORTS)
        client.release(ports=PORTS)
    except Exception as exc:
        tqdm.write(f"release_trex: {exc}")
    finally:
        try:
            client.disconnect()
        except Exception:
            pass


def load_streams(client, size, flows):
    """Replace the port's streams with the Zipf profile at @size bytes."""
    client.reset(ports=PORTS)
    streams = STLProfile.load_py(
        PROFILE_FILE,
        direction=0,
        port_id=0,
        packet_size=size,
        num_flows=flows,
    ).get_streams()
    client.add_streams(streams, ports=PORTS)


def run_probe(client, ctx, tx_mpps):
    """One window at @tx_mpps: delivery, rates, and the DUT's CPU."""
    size, copies, speed, idle = ctx["size"], ctx["copies"], ctx["speed"], ctx["idle"]
    cap = tx_cap_mpps(size, copies, speed)
    tx_mpps = min(tx_mpps, cap)
    fanout = copies + 1
    pps = max(1, int(round(tx_mpps * 1e6)))

    try:
        client.start(ports=PORTS, force=True, mult=f"{pps}pps")
        sleep(WARMUP_SECONDS)
        tx0, rx0 = _port_counters(client)
        busy = unhalted_cycles_per_s(MEASURE_SECONDS)
        # Stop, drain, then read: see no-drop-throughput.py's run_probe for
        # why reading while the generator still sends biases the loss count.
        client.stop(ports=PORTS)
        sleep(DRAIN_SECONDS)
        tx1, rx1 = _port_counters(client)
    finally:
        client.stop(ports=PORTS)

    tx = max(0.0, tx1 - tx0)
    rx = max(0.0, rx1 - rx0)
    expected = tx * fanout
    delivery = rx / expected if expected > 0 else 0.0

    tx_rate = tx / (MEASURE_SECONDS * 1e6)
    rx_rate = rx / (MEASURE_SECONDS * 1e6)
    net = max(0.0, busy - idle)
    # CPU per frame emitted. rx counts the drain too, so it is a hair high and
    # the cost a hair low; the drain is one second of nothing after four of
    # traffic, and every application gets the same bias.
    per_frame = net / (rx_rate * 1e6) if rx_rate > 0 else None

    probe = {
        "requested_tx_mpps": tx_mpps,
        "tx_cap_mpps": cap,
        "rate_capped": tx_mpps >= cap - 1e-9,
        "measured_tx_mpps": tx_rate,
        "measured_rx_mpps": rx_rate,
        "rx_wire_gbps": wire_gbps(rx_rate, size),
        "measured_fanout": rx / tx if tx > 0 else 0.0,
        "lost_pkts": int(round(expected - rx)),
        "delivery_ratio": delivery,
        "success": delivery >= MIN_DELIVERED_PCT / 100.0,
        "cpu_ghz": busy / 1e9,
        "cpu_idle_ghz": idle / 1e9,
        "cpu_net_ghz": net / 1e9,
        "cpu_cycles_per_frame": per_frame,
        "cpu_cycles_per_kbyte": (per_frame * 1024.0 / size) if per_frame else None,
    }

    tqdm.write(
        f"  tx={tx_rate:.4f} rx={rx_rate:.4f} Mpps ({probe['rx_wire_gbps']:.1f} Gb/s) "
        f"fanout={probe['measured_fanout']:.2f}/{fanout} "
        f"delivered={delivery * 100:.2f}% cpu={net / 1e9:.2f} GHz "
        + (f"{per_frame:.0f} cyc/frame " if per_frame else "")
        + ("OK" if probe["success"] else "LOSS")
        + (" [capped]" if probe["rate_capped"] else "")
    )
    return probe


def find_ndr(client, ctx, record):
    """Exponential ramp then binary search, as in no-drop-throughput.py, but
    against a cap that is the line rate for this frame size."""
    cap = tx_cap_mpps(ctx["size"], ctx["copies"], ctx["speed"])
    best = None

    probe = record("ndr", run_probe(client, ctx, min(NDR_START_TX_MPPS, cap)))
    low, high = 0.0, None
    if probe["success"]:
        best, low = probe, probe["requested_tx_mpps"]
        while low < cap:
            nxt = min(low * 2.0, cap)
            probe = record("ndr", run_probe(client, ctx, nxt))
            if not probe["success"]:
                high = nxt
                break
            best, low = probe, nxt
        if high is None:
            return best
    else:
        high = probe["requested_tx_mpps"]

    for _ in range(NDR_BINARY_STEPS):
        if high - low < NDR_MIN_RATE_STEP_MPPS:
            break
        mid = (low + high) / 2.0
        probe = record("ndr", run_probe(client, ctx, mid))
        if probe["success"]:
            best, low = probe, mid
        else:
            high = mid
    return best


def fixed_load(client, ctx, load_fps, reps, record):
    """@reps windows at @load_fps frames/s on the wire."""
    tx_mpps = bench.cycles_load_pps(ctx["copies"], load_fps) / 1e6
    return [record("fixed", run_probe(client, ctx, tx_mpps)) for _ in range(reps)]


# ---------------------------------------------------------------------------
# CSV
# ---------------------------------------------------------------------------
PROBE_FIELDS = [
    "application", "size", "configured_copies", "phase",
    "requested_tx_mpps", "tx_cap_mpps", "rate_capped",
    "measured_tx_mpps", "measured_rx_mpps", "rx_wire_gbps",
    "measured_fanout", "lost_pkts", "delivery_ratio", "success",
    "cpu_ghz", "cpu_idle_ghz", "cpu_net_ghz",
    "cpu_cycles_per_frame", "cpu_cycles_per_kbyte",
]

SUMMARY_FIELDS = [
    "application", "size", "configured_copies",
    "line_rate_rx_mpps",
    # NDR
    "ndr_tx_mpps", "ndr_rx_mpps", "ndr_rx_wire_gbps", "ndr_capped",
    "ndr_cpu_net_ghz", "ndr_cpu_cycles_per_frame",
    # fixed load
    "fixed_load_fps", "fixed_rx_mpps", "fixed_delivery_min", "fixed_lossy",
    "fixed_cpu_net_ghz", "fixed_cpu_cycles_per_frame", "fixed_cpu_cycles_per_frame_stddev",
    "fixed_cpu_cycles_per_kbyte",
]


def write_csv(path, fields, rows):
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fields, restval="", extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def summarize(app_name, ctx, ndr, fixed, load_fps):
    row = {
        "application": app_name,
        "size": ctx["size"],
        "configured_copies": ctx["copies"],
        "line_rate_rx_mpps": rx_cap_mpps(ctx["size"], ctx["speed"]),
        "fixed_load_fps": load_fps,
    }
    if ndr:
        row.update({
            "ndr_tx_mpps": ndr["measured_tx_mpps"],
            "ndr_rx_mpps": ndr["measured_rx_mpps"],
            "ndr_rx_wire_gbps": ndr["rx_wire_gbps"],
            "ndr_capped": ndr["rate_capped"],
            "ndr_cpu_net_ghz": ndr["cpu_net_ghz"],
            "ndr_cpu_cycles_per_frame": ndr["cpu_cycles_per_frame"],
        })
    if fixed:
        costs = [p["cpu_cycles_per_frame"] for p in fixed if p["cpu_cycles_per_frame"]]
        row.update({
            "fixed_rx_mpps": statistics.fmean(p["measured_rx_mpps"] for p in fixed),
            "fixed_delivery_min": min(p["delivery_ratio"] for p in fixed),
            # A lossy point measured the CPU of a saturated datapath, not the
            # cost of the load; keep it, but say so.
            "fixed_lossy": not all(p["success"] for p in fixed),
            "fixed_cpu_net_ghz": statistics.fmean(p["cpu_net_ghz"] for p in fixed),
        })
        if costs:
            mean = statistics.fmean(costs)
            row["fixed_cpu_cycles_per_frame"] = mean
            row["fixed_cpu_cycles_per_frame_stddev"] = (
                statistics.stdev(costs) if len(costs) > 1 else 0.0)
            row["fixed_cpu_cycles_per_kbyte"] = mean * 1024.0 / ctx["size"]
    return row


# ---------------------------------------------------------------------------
def parse_args():
    def ints(text):
        return [int(x) for x in text.split(",") if x.strip()]

    p = argparse.ArgumentParser(description="Frame-size sweep of the fan-out mechanisms.")
    p.add_argument("--apps", default=",".join(bench.THROUGHPUT_APPS),
                   help="comma-separated keys of bench.THROUGHPUT_APPS")
    p.add_argument("--sizes", type=ints, default=DEFAULT_SIZES,
                   help="frame sizes in bytes, L2 without FCS")
    p.add_argument("--copies", type=ints, default=DEFAULT_COPIES)
    p.add_argument("--load-fps", type=int, default=DEFAULT_LOAD_FPS,
                   help="frames/s on the wire for the fixed-load CPU probe")
    p.add_argument("--fixed-reps", type=int, default=3)
    p.add_argument("--flows", type=int, default=10000,
                   help="flows in the Zipf profile (RSS spread)")
    p.add_argument("--no-ndr", action="store_true", help="fixed-load probes only")
    p.add_argument("--no-fixed", action="store_true", help="NDR search only")
    return p.parse_args()


def main():
    args = parse_args()
    apps = {}
    for name in args.apps.split(","):
        if name not in bench.THROUGHPUT_APPS:
            sys.exit(f"unknown application {name!r}; "
                     f"known: {', '.join(bench.THROUGHPUT_APPS)}")
        apps[name] = bench.THROUGHPUT_APPS[name]

    iface = bench.check_nic(need_inline=any(c.get("inline") for c in apps.values()))
    check_mtu(iface, args.sizes)
    speed = link_speed_mbps(iface)
    print(f"[preflight] {iface}: {speed} Mb/s; line rate "
          + ", ".join(f"{s}B={line_rate_mpps(s, speed):.2f}" for s in args.sizes)
          + " Mpps")

    client = connect_trex()
    probes, summary = [], []
    bench.set_governor("performance")

    try:
        for size in args.sizes:
            tqdm.write(f"\n##### frame size {size} B #####")
            load_streams(client, size, args.flows)

            for app_name, config in apps.items():
                for copies in args.copies:
                    tqdm.write(f"\n=== {app_name} | {size} B | copies={copies} ===")
                    process = bench.launch_app(config, copies)
                    if process is None:
                        raise RuntimeError(f"Failed to start {app_name} copies={copies}")
                    try:
                        ctx = {"size": size, "copies": copies, "speed": speed}
                        ctx["idle"] = idle_cycles()
                        tqdm.write(f"  idle: {ctx['idle'] / 1e9:.2f} GHz of unhalted cycles")

                        def record(phase, probe):
                            probes.append({"application": app_name, "size": size,
                                           "configured_copies": copies,
                                           "phase": phase, **probe})
                            return probe

                        ndr = None if args.no_ndr else find_ndr(client, ctx, record)
                        fixed = (None if args.no_fixed else
                                 fixed_load(client, ctx, args.load_fps,
                                            args.fixed_reps, record))
                        summary.append(summarize(app_name, ctx, ndr, fixed, args.load_fps))
                        write_csv(PROBES_CSV, PROBE_FIELDS, probes)
                        write_csv(SUMMARY_CSV, SUMMARY_FIELDS, summary)
                    finally:
                        bench.stop_program(process)
    finally:
        bench.set_governor("schedutil")
        write_csv(PROBES_CSV, PROBE_FIELDS, probes)
        write_csv(SUMMARY_CSV, SUMMARY_FIELDS, summary)
        release_trex(client)


if __name__ == "__main__":
    main()
