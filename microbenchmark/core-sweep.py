"""Throughput and latency against the number of cores serving the NIC.

For each core count N the NIC is set to N combined channels with RSS spread
evenly over them and channel k's interrupt pinned to CPU k (so the N queues,
and the N cores that take their interrupts, are the ones doing the fan-out), and every application is measured at a few
frame sizes and copy counts:

  NDR      highest rate that delivers the whole fan-out (size-sweep.py's
           search, same 99% rule), with the DUT's net unhalted cycles at that
           point, so the cores actually used show next to the rate.
  latency  p50/p95/p99 of an uncloned 1 kpps probe while a fan-out load of
           500 kframes/s per core (so 500k x N in total) runs over RSS-spread
           flows (profiles/multicore-lat.py).

The TX ring is left as the driver Makefile's `reload` sets it (32768); the
script reads it back after every channel change and stops if it moved.

    export ETH=enp52s0f1np1
    python3 core-sweep.py                      # the full sweep
    python3 core-sweep.py --cores 1,2 --sizes 64 --copies 1 --apps inline-xdp-clone
    python3 plot_core_sweep.py

Results are appended to results/core_sweep_summary.csv as each point finishes,
and a point already in the file is skipped, so an interrupted sweep resumes.
"""

import argparse
import csv
import datetime
import importlib.util
import os
import statistics
import subprocess as sp
import sys
from time import sleep

from tqdm import tqdm

sys.path.append("/trex/v3.08/automation/trex_control_plane/interactive")
from trex.stl.api import STLProfile

import bench_common as bench
import lat

_spec = importlib.util.spec_from_file_location(
    "size_sweep", os.path.join(bench.BASE_DIR, "size-sweep.py"))
sweep = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sweep)

LAT_PROFILE = bench.profile("multicore-lat.py")
SUMMARY_CSV = bench.result("core_sweep_summary.csv")
PROBES_CSV = bench.result("core_sweep_probes.csv")

# The fan-out load of the latency test grows with the cores: this many frames/s
# on the wire for every core serving the queues, so each core sees the same
# offered load at every N and what changes with N is what N cores do with it.
LAT_LOAD_FPS_PER_CORE = 500_000
LAT_PROBE_PPS = 1000
LAT_FLOWS = 1024
LAT_SETTLE = 2
LAT_WINDOW = 4

FIELDS = [
    "cores", "application", "size", "configured_copies",
    "ndr_tx_mpps", "ndr_rx_mpps", "ndr_rx_wire_gbps", "ndr_capped",
    "ndr_cpu_net_ghz", "ndr_cycles_per_frame", "ndr_delivery",
    "lat_load_fps", "lat_reps", "lat_min", "lat_avg", "lat_p50", "lat_p95",
    "lat_p99", "lat_max", "lat_samples", "lat_probe_tx", "lat_probe_delivery",
    "lat_fanout",
    # lowest and highest of the windows, for the error bars (two windows: the range)
    "lat_p50_lo", "lat_p50_hi", "lat_p95_lo", "lat_p95_hi", "lat_p99_lo", "lat_p99_hi",
    "timestamp",
]


def tx_ring(iface):
    out = sp.run(["ethtool", "-g", iface], capture_output=True, text=True).stdout
    cur = out.split("Current hardware settings:")[1]
    for line in cur.splitlines():
        if line.startswith("TX:"):
            return int(line.split()[1])
    raise RuntimeError("cannot read the TX ring")


def comp_irqs(iface):
    """{channel: irq} for the interface's completion vectors, in channel order.

    mlx5 names them mlx5_comp<k+1>@pci:<bdf> for channel k.
    """
    bdf = os.path.basename(os.path.realpath(f"/sys/class/net/{iface}/device"))
    irqs = {}
    with open("/proc/interrupts") as f:
        for line in f:
            parts = line.split()
            if parts and parts[-1].startswith("mlx5_comp") and parts[-1].endswith(f"@pci:{bdf}"):
                k = int(parts[-1].split("@")[0][len("mlx5_comp"):]) - 1
                irqs[k] = int(parts[0].rstrip(":"))
    return irqs


def irq_affinity(irq):
    with open(f"/proc/irq/{irq}/smp_affinity_list") as f:
        return f.read().strip()


def pin_irqs(iface, n):
    """Channel k's interrupt on CPU k, for k < n.

    Left alone, mlx5 puts channel 0's vector on a mask of CPUs 0-3 and the
    kernel delivers it to CPU 1, which is where channel 1 also sits: N=2 then
    runs on one core. It also breaks ndo_xdp_xmit, which picks the XDP send
    queue with smp_processor_id() and refuses a CPU >= the channel count, so a
    BPF_F_BROADCAST fan-out sends nothing at N=1.
    """
    irqs = comp_irqs(iface)
    for k in range(n):
        sp.run(["sudo", "tee", f"/proc/irq/{irqs[k]}/smp_affinity_list"],
               input=str(k), text=True, stdout=sp.DEVNULL, check=True)
    sleep(1)
    for k in range(n):
        with open(f"/proc/irq/{irqs[k]}/effective_affinity_list") as f:
            eff = f.read().strip()
        if eff != str(k):
            raise RuntimeError(f"channel {k} (irq {irqs[k]}) runs on CPU {eff}, wanted {k}")


def restore_irqs(iface, saved):
    for irq, mask in saved.items():
        sp.run(["sudo", "tee", f"/proc/irq/{irq}/smp_affinity_list"],
               input=mask, text=True, stdout=sp.DEVNULL)


def current_channels(iface):
    out = sp.run(["ethtool", "-l", iface], capture_output=True, text=True).stdout
    cur = out.split("Current hardware settings:")[1]
    for line in cur.splitlines():
        if line.startswith("Combined:"):
            return int(line.split()[1])
    raise RuntimeError("cannot read the channel count")


def pin_harness(n):
    """Keep this process, threads included, off the cores serving the queues.

    The machine has SMT (CPU k and k+16 are one core). The queue cores are CPUs
    0..n-1; the harness gets the physical cores above them, both threads. At
    n = 16 no free core is left and it takes the siblings of cores 12-15.
    """
    ncpu = os.cpu_count()
    half = ncpu // 2 if ncpu > 16 else ncpu
    free = [c for c in range(ncpu) if (c % half) >= n]
    if not free:
        free = [c for c in range(half, ncpu) if (c % half) >= half - 4]
    sp.run(["taskset", "-a", "-cp", ",".join(map(str, free)), str(os.getpid())],
           stdout=sp.DEVNULL, check=True)
    tqdm.write(f"[harness] pinned to CPUs {free}")


def set_cores(iface, n, ring):
    sp.run(["sudo", "ethtool", "-L", iface, "combined", str(n)], check=True)
    sp.run(["sudo", "ethtool", "-X", iface, "equal", str(n)], check=True)
    sleep(3)
    pin_irqs(iface, n)
    pin_harness(n)
    got = tx_ring(iface)
    if got != ring:
        raise RuntimeError(f"TX ring is {got} after -L {n}, expected {ring}")
    tqdm.write(f"[cores] {n} combined channels on CPUs 0-{n - 1}, RSS equal {n}, TX ring {got}")


def load_done(path):
    done = set()
    if os.path.exists(path):
        with open(path) as f:
            for r in csv.DictReader(f):
                done.add((int(r["cores"]), r["application"], int(r["size"]),
                          int(r["configured_copies"]), bool(r["ndr_rx_mpps"]),
                          bool(r["lat_p50"])))
    return done


def append(path, fields, row):
    new = not os.path.exists(path)
    with open(path, "a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields, restval="", extrasaction="ignore")
        if new:
            w.writeheader()
        w.writerow(row)


def measure_ndr(client, cfg, cores, app, size, copies, speed, args):
    ctx = {"size": size, "copies": copies, "speed": speed}
    ctx["idle"] = sweep.idle_cycles()
    sweep.load_streams(client, size, args.flows)

    def record(phase, probe):
        append(PROBES_CSV, ["cores", "application", "size", "configured_copies",
                            "phase"] + sorted(probe),
               {"cores": cores, "application": app, "size": size,
                "configured_copies": copies, "phase": phase, **probe})
        return probe

    best = sweep.find_ndr(client, ctx, record)
    if best is None:
        return {}
    return {
        "ndr_tx_mpps": best["measured_tx_mpps"],
        "ndr_rx_mpps": best["measured_rx_mpps"],
        "ndr_rx_wire_gbps": best["rx_wire_gbps"],
        "ndr_capped": best["rate_capped"],
        "ndr_cpu_net_ghz": best["cpu_net_ghz"],
        "ndr_cycles_per_frame": best["cpu_cycles_per_frame"],
        "ndr_delivery": best["delivery_ratio"],
    }


def measure_latency(client, size, copies, args, cores):
    total_fps = args.lat_fps_per_core * cores
    load_pps = max(1, total_fps // (copies + 1))
    os.environ.update({"MCL_LOAD_PPS": str(load_pps), "MCL_PROBE_PPS": str(LAT_PROBE_PPS),
                       "MCL_SIZE": str(size), "MCL_FLOWS": str(LAT_FLOWS)})
    client.stop(ports=lat.PORTS)
    client.reset(ports=lat.PORTS)
    client.add_streams(STLProfile.load_py(LAT_PROFILE, direction=0, port_id=0).get_streams(),
                       ports=lat.PORTS)
    client.start(ports=lat.PORTS, force=True)
    tqdm.write(f"  latency: load {load_pps} x {copies + 1} = {load_pps * (copies + 1)} frames/s, {size} B")
    sleep(1)
    reps = []
    try:
        for _ in range(args.lat_reps):
            sleep(LAT_SETTLE)
            client.clear_pgid_stats(clear_flow_stats=True, clear_latency_stats=True)
            sleep(LAT_WINDOW)
            reps.append(lat.latency_stats(client, load_pg_id=lat.PG_LOAD))
    finally:
        client.stop(ports=lat.PORTS)
    mean = lambda k: statistics.fmean(r[k] for r in reps)
    lo = lambda k: min(r[k] for r in reps)
    hi = lambda k: max(r[k] for r in reps)
    return {
        "lat_p50_lo": lo("p50"), "lat_p50_hi": hi("p50"),
        "lat_p95_lo": lo("p95"), "lat_p95_hi": hi("p95"),
        "lat_p99_lo": lo("p99"), "lat_p99_hi": hi("p99"),
        "timestamp": datetime.datetime.now().isoformat(timespec="seconds"),
        "lat_load_fps": total_fps, "lat_reps": len(reps),
        "lat_min": mean("min"), "lat_avg": mean("avg"), "lat_p50": mean("p50"),
        "lat_p95": mean("p95"), "lat_p99": mean("p99"), "lat_max": mean("max"),
        "lat_samples": mean("probe_samples"), "lat_probe_tx": mean("probe_tx"),
        # Probes that came back over probes sent: a point where this is well
        # under 1 reports the latency of the survivors only.
        "lat_probe_delivery": statistics.fmean(
            r["probe_samples"] / r["probe_tx"] for r in reps if r["probe_tx"]),
        # rx/tx of the load stream, unrounded (latency_stats rounds it to an int).
        "lat_fanout": statistics.fmean(r["rx_pkts"] / r["tx_pkts"] for r in reps if r["tx_pkts"]),
    }


def main():
    ints = lambda t: [int(x) for x in t.split(",") if x.strip()]
    p = argparse.ArgumentParser()
    p.add_argument("--apps", default=",".join(bench.THROUGHPUT_APPS))
    p.add_argument("--cores", type=ints, default=[1, 2, 4, 8, 16])
    p.add_argument("--sizes", type=ints, default=[64, 256, 1400])
    p.add_argument("--copies", type=ints, default=[1, 4, 16])
    p.add_argument("--flows", type=int, default=10000)
    p.add_argument("--rx-cap", type=float, default=45.0,
                   help="Mpps ceiling on what TRex is asked to receive")
    p.add_argument("--lat-fps-per-core", type=int, default=LAT_LOAD_FPS_PER_CORE,
                   help="frames/s of fan-out load on the wire per core, in the latency test")
    p.add_argument("--lat-reps", type=int, default=3)
    p.add_argument("--ndr-start", type=float, default=0.5, help="Mpps of the first NDR probe")
    p.add_argument("--out-suffix", default="",
                   help="write results/core_sweep_summary<suffix>.csv, for runs on a different machine state")
    p.add_argument("--no-ndr", action="store_true")
    p.add_argument("--no-lat", action="store_true")
    args = p.parse_args()

    global SUMMARY_CSV, PROBES_CSV
    if args.out_suffix:
        SUMMARY_CSV = bench.result(f"core_sweep_summary{args.out_suffix}.csv")
        PROBES_CSV = bench.result(f"core_sweep_probes{args.out_suffix}.csv")
    sweep.RX_CAP_MPPS = args.rx_cap
    sweep.NDR_START_TX_MPPS = args.ndr_start
    sweep.NDR_BINARY_STEPS = 7

    for a in args.apps.split(","):
        if a not in bench.THROUGHPUT_APPS:
            sys.exit(f"unknown app {a}")
    iface = bench.check_nic(need_inline=True)
    ring = tx_ring(iface)
    tqdm.write(f"[preflight] TX ring {ring} (kept for the whole run)")
    speed = sweep.link_speed_mbps(iface)
    done = load_done(SUMMARY_CSV)
    saved_irqs = {irq: irq_affinity(irq) for irq in comp_irqs(iface).values()}
    client = sweep.connect_trex()
    bench.set_governor("performance")
    max_ch = current_channels(iface)
    try:
        for cores in args.cores:
            set_cores(iface, cores, ring)
            for app in args.apps.split(","):
                for copies in args.copies:
                    rows = {s: {"cores": cores, "application": app, "size": s,
                                "configured_copies": copies} for s in args.sizes}
                    todo_ndr = [s for s in args.sizes if not args.no_ndr and
                                (cores, app, s, copies, True, False) not in done]
                    todo_lat = [s for s in args.sizes if not args.no_lat and
                                (cores, app, s, copies, False, True) not in done]
                    if todo_ndr:
                        tqdm.write(f"\n=== NDR | {cores} cores | {app} | copies={copies} ===")
                        proc = bench.launch_app(bench.THROUGHPUT_APPS[app], copies)
                        if proc is None:
                            raise RuntimeError(f"cannot start {app} copies={copies}")
                        try:
                            for s in todo_ndr:
                                tqdm.write(f"--- {s} B")
                                rows[s].update(measure_ndr(client, None, cores, app, s,
                                                           copies, speed, args))
                                append(SUMMARY_CSV, FIELDS, rows[s])
                        finally:
                            bench.stop_program(proc)
                    if todo_lat:
                        tqdm.write(f"\n=== LAT | {cores} cores | {app} | copies={copies} ===")
                        proc = bench.launch_app(bench.LATENCY_APPS[app], copies)
                        if proc is None:
                            raise RuntimeError(f"cannot start {app}-tstamp copies={copies}")
                        try:
                            for s in todo_lat:
                                r = {"cores": cores, "application": app, "size": s,
                                     "configured_copies": copies}
                                r.update(measure_latency(client, s, copies, args, cores))
                                append(SUMMARY_CSV, FIELDS, r)
                        finally:
                            bench.stop_program(proc)
    finally:
        sp.run(["sudo", "ethtool", "-L", iface, "combined", str(max_ch)])
        sp.run(["sudo", "ethtool", "-X", iface, "equal", "1"])
        restore_irqs(iface, saved_irqs)
        bench.set_governor("schedutil")
        sweep.release_trex(client)


if __name__ == "__main__":
    main()
