"""CPU utilisation of every core while the device fans out, per core count.

core-sweep.py reports the DUT's CPU as one number, unhalted cycles summed over
every core and minus an idle baseline. This asks the other question: how busy
is each core, and are the cores that serve the queues the ones doing the work.

For each point (cores N, application, frame size, copies) the application is
attached, TRex sends at the point's no-drop rate (the ndr_tx_mpps that
core-sweep.py found, read from results/core_sweep_summary.csv; or a fixed
frame rate with --fixed-fps), and for a few seconds perf counts, on every CPU:

  cycles      unhalted core cycles (what the core really executed)
  ref-cycles  unhalted cycles at the fixed TSC rate

  busy %      ref-cycles / (window * TSC Hz): the share of time the core was
              out of idle. It does not depend on the core's clock, and it does
              not depend on /proc/stat, which on this kernel charges a softirq
              on an otherwise idle core to nobody (see size-sweep.py).
  clock GHz   cycles / window: the average clock over the busy time.

CPUs 0..N-1 are the queue cores (channel k's interrupt is pinned to CPU k, as in
core-sweep.py); the rest are reported as "other". Work on the "other" CPUs is
what core-sweep's total cannot tell from the queues: the test client (it shares
CPUs 12-15), the kernel's housekeeping, and any TX completion that lands off
the queue core.

    export ETH=enp52s0f1np1
    python3 cpu-sweep.py                                  # the full matrix
    python3 cpu-sweep.py --cores 4 --apps inline-xdp-clone --sizes 64 --copies 1
    python3 cpu-sweep.py --fixed-fps 500000               # a light, fixed load

Output: results/cpu_usage_summary.csv (one row per point) and
results/cpu_usage_percpu.csv (one row per point and CPU). A point already in the
summary is skipped, so an interrupted run resumes.
"""

import argparse
import csv
import importlib.util
import os
import subprocess as sp
import sys
from time import sleep

from tqdm import tqdm

sys.path.append("/trex/v3.08/automation/trex_control_plane/interactive")

import bench_common as bench


def _load(name, filename):
    spec = importlib.util.spec_from_file_location(name, os.path.join(bench.BASE_DIR, filename))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


sweep = _load("size_sweep", "size-sweep.py")
cores_mod = _load("core_sweep", "core-sweep.py")

NDR_CSV = bench.result("core_sweep_summary.csv")
SUMMARY_CSV = bench.result("cpu_usage_summary.csv")
PERCPU_CSV = bench.result("cpu_usage_percpu.csv")

WARMUP = 3
WINDOW = 5
DRAIN = 1.0

SUMMARY_FIELDS = [
    "cores", "application", "size", "configured_copies", "load",
    "offered_tx_mpps", "measured_tx_mpps", "measured_rx_mpps", "delivery_ratio",
    "queue_busy_mean_pct", "queue_busy_min_pct", "queue_busy_max_pct",
    "other_busy_sum_pct", "total_busy_cores", "queue_clock_ghz",
]
PERCPU_FIELDS = ["cores", "application", "size", "configured_copies", "load",
                 "cpu", "role", "busy_pct", "clock_ghz"]


def tsc_hz():
    """TSC rate, from ref-cycles counted on a core that is kept busy."""
    busy = sp.Popen(["taskset", "-c", "15", "python3", "-c",
                     "import time\nt=time.time()\nwhile time.time()-t<2.5: pass"])
    sleep(0.5)
    out = sp.run(["sudo", "perf", "stat", "-C", "15", "-e", "ref-cycles", "-x,",
                  "--", "sleep", "1"], capture_output=True, text=True)
    busy.wait()
    for line in out.stderr.splitlines():
        f = line.split(",")
        if len(f) > 2 and f[2] == "ref-cycles" or (len(f) > 3 and f[3] == "ref-cycles"):
            return float(f[0])
    raise RuntimeError(f"cannot calibrate the TSC: {out.stderr.strip()}")


def per_cpu(seconds):
    """{cpu: (cycles, ref_cycles)} over @seconds, from perf -a -A."""
    out = sp.run(["sudo", "perf", "stat", "-a", "-A", "-e", "cycles,ref-cycles", "-x,",
                  "--", "sleep", str(seconds)], capture_output=True, text=True)
    got = {}
    for line in out.stderr.splitlines():
        f = line.split(",")
        if len(f) > 3 and f[0].startswith("CPU") and f[0][3:].isdigit():
            try:
                v = float(f[1])
            except ValueError:
                continue
            ev = f[3]
            cpu = int(f[0][3:])
            cur = got.setdefault(cpu, [0.0, 0.0])
            if ev == "cycles":
                cur[0] = v
            elif ev == "ref-cycles":
                cur[1] = v
    if not got:
        raise RuntimeError(f"perf stat gave nothing usable: {out.stderr.strip()}")
    return got


def read_ndr():
    ndr = {}
    if os.path.exists(NDR_CSV):
        for r in csv.DictReader(open(NDR_CSV)):
            if r["ndr_tx_mpps"]:
                ndr[(int(r["cores"]), r["application"], int(r["size"]),
                     int(r["configured_copies"]))] = float(r["ndr_tx_mpps"])
    return ndr


def done_set():
    done = set()
    if os.path.exists(SUMMARY_CSV):
        for r in csv.DictReader(open(SUMMARY_CSV)):
            done.add((int(r["cores"]), r["application"], int(r["size"]),
                      int(r["configured_copies"]), r["load"]))
    return done


def append(path, fields, row):
    new = not os.path.exists(path)
    with open(path, "a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields, restval="", extrasaction="ignore")
        if new:
            w.writeheader()
        w.writerow(row)


def measure(client, cores, app, size, copies, load, tx_mpps, tsc):
    pps = max(1, int(round(tx_mpps * 1e6)))
    client.start(ports=sweep.PORTS, force=True, mult=f"{pps}pps")
    try:
        sleep(WARMUP)
        tx0, rx0 = sweep._port_counters(client)
        counts = per_cpu(WINDOW)
        client.stop(ports=sweep.PORTS)
        sleep(DRAIN)
        tx1, rx1 = sweep._port_counters(client)
    finally:
        client.stop(ports=sweep.PORTS)

    tx = max(0.0, tx1 - tx0)
    rx = max(0.0, rx1 - rx0)
    expected = tx * (copies + 1)
    cpus = sorted(counts)
    busy, clock, role = {}, {}, {}
    for c in cpus:
        cyc, ref = counts[c]
        busy[c] = 100.0 * ref / (WINDOW * tsc)
        clock[c] = cyc / WINDOW / 1e9
        role[c] = "queue" if c < cores else "other"
    q = [busy[c] for c in cpus if role[c] == "queue"]
    qclock = [clock[c] for c in cpus if role[c] == "queue" and busy[c] > 5]
    summary = {
        "cores": cores, "application": app, "size": size, "configured_copies": copies,
        "load": load, "offered_tx_mpps": tx_mpps,
        "measured_tx_mpps": tx / (WINDOW * 1e6), "measured_rx_mpps": rx / (WINDOW * 1e6),
        "delivery_ratio": rx / expected if expected > 0 else 0.0,
        "queue_busy_mean_pct": sum(q) / len(q), "queue_busy_min_pct": min(q),
        "queue_busy_max_pct": max(q),
        "other_busy_sum_pct": sum(busy[c] for c in cpus if role[c] == "other"),
        "total_busy_cores": sum(busy.values()) / 100.0,
        "queue_clock_ghz": sum(qclock) / len(qclock) if qclock else "",
    }
    tqdm.write(
        f"  tx={summary['measured_tx_mpps']:.3f} rx={summary['measured_rx_mpps']:.3f} Mpps "
        f"delivered={summary['delivery_ratio'] * 100:.1f}%  queue cores busy "
        f"mean={summary['queue_busy_mean_pct']:.0f}% min={summary['queue_busy_min_pct']:.0f}% "
        f"max={summary['queue_busy_max_pct']:.0f}%  other cores {summary['other_busy_sum_pct']:.0f}% total"
    )
    for c in cpus:
        append(PERCPU_CSV, PERCPU_FIELDS,
               {"cores": cores, "application": app, "size": size, "configured_copies": copies,
                "load": load, "cpu": c, "role": role[c], "busy_pct": busy[c],
                "clock_ghz": clock[c]})
    append(SUMMARY_CSV, SUMMARY_FIELDS, summary)


def main():
    ints = lambda t: [int(x) for x in t.split(",") if x.strip()]
    p = argparse.ArgumentParser()
    p.add_argument("--apps", default=",".join(bench.THROUGHPUT_APPS))
    p.add_argument("--cores", type=ints, default=[1, 2, 4, 8, 16])
    p.add_argument("--sizes", type=ints, default=[64, 256, 1400])
    p.add_argument("--copies", type=ints, default=[1, 4, 16])
    p.add_argument("--flows", type=int, default=1000)
    p.add_argument("--fixed-fps", type=int, default=0,
                   help="offer this many frames/s on the wire instead of each point's no-drop rate")
    args = p.parse_args()

    load = f"fixed{args.fixed_fps}" if args.fixed_fps else "ndr"
    iface = bench.check_nic(need_inline=True)
    ring = cores_mod.tx_ring(iface)
    tqdm.write(f"[preflight] TX ring {ring}, load={load}")
    tsc = tsc_hz()
    tqdm.write(f"[preflight] TSC {tsc / 1e9:.3f} GHz")
    ndr = read_ndr()
    done = done_set()
    orig_ch = cores_mod.current_channels(iface)
    saved = {irq: cores_mod.irq_affinity(irq) for irq in cores_mod.comp_irqs(iface).values()}
    client = sweep.connect_trex()
    bench.set_governor("performance")
    try:
        for cores in args.cores:
            cores_mod.set_cores(iface, cores, ring)
            for app in args.apps.split(","):
                for copies in args.copies:
                    todo = []
                    for size in args.sizes:
                        if (cores, app, size, copies, load) in done:
                            continue
                        if args.fixed_fps:
                            rate = bench.cycles_load_pps(copies, args.fixed_fps) / 1e6
                        else:
                            rate = ndr.get((cores, app, size, copies))
                            if rate is None:
                                tqdm.write(f"  skip {cores}c {app} {size}B {copies}cp: no NDR on record")
                                continue
                        todo.append((size, rate))
                    if not todo:
                        continue
                    tqdm.write(f"\n=== {cores} cores | {app} | copies={copies} ===")
                    proc = bench.launch_app(bench.THROUGHPUT_APPS[app], copies)
                    if proc is None:
                        raise RuntimeError(f"cannot start {app} copies={copies}")
                    try:
                        for size, rate in todo:
                            tqdm.write(f"--- {size} B at {rate:.3f} Mpps in")
                            sweep.load_streams(client, size, args.flows)
                            measure(client, cores, app, size, copies, load, rate, tsc)
                    finally:
                        bench.stop_program(proc)
    finally:
        sp.run(["sudo", "ethtool", "-L", iface, "combined", str(orig_ch)])
        sp.run(["sudo", "ethtool", "-X", iface, "equal", "1"])
        cores_mod.restore_irqs(iface, saved)
        bench.set_governor("schedutil")
        sweep.release_trex(client)


if __name__ == "__main__":
    main()
