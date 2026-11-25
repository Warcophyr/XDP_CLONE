"""TX ring size A/B: does the XDP send queue limit the fan-out, and when?

Every application here emits copies + 1 frames per frame it receives, all on
one XDP send queue. That queue has to hold every frame from the moment it is
posted until its completion is reaped on a later NAPI poll -- by Little's law,
roughly (frames/s out) x (time to drain and complete). When it is too small
the driver cannot post and drops (rx_xdp_tx_full) while the core still has
cycles to spare, so the NDR measures the ring, not the datapath.

For each ring size, application and copy count this records:

  ndr_rx_mpps        the no-drop rate (no-drop-throughput.py's search)
  cycles_per_frame   unhalted cycles of all CPUs per emitted frame at the NDR
  over_*             counter deltas in one probe 25% above the NDR: which
                     resource ran out first. rx_xdp_tx_full = the send queue;
                     a saturated core with no tx_full = the CPU.

Same setup as the reference runs (driver Makefile `reload`): one RX queue
(`ethtool -X equal 1`), promisc on, rx_striding_rq and xdp_tx_mpwqe off.

    export ETH=enp52s0f1np1
    python3 ring-ab.py                                  # default matrix
    python3 ring-ab.py --rings 1024,32768 --apps inline-xdp-clone --copies 64

Output: results/ring_ab.csv. The ring is put back to --restore-ring at the end.
"""

import argparse
import csv
import importlib.util
import os
import subprocess as sp
import sys
from time import sleep

import bench_common as bench

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location(
    "ndt", os.path.join(HERE, "no-drop-throughput.py"))
ndt = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ndt)

OUT_CSV = bench.result("ring_ab.csv")
COUNTERS = ("rx_xdp_tx_full", "rx_xdp_drop", "rx_out_of_buffer",
            "rx_discards_phy", "rx_buff_alloc_err", "rx_pp_alloc_empty")
OVER_FACTOR = 1.25


def ethtool_stats(eth):
    out = sp.run(["ethtool", "-S", eth], capture_output=True, text=True).stdout
    stats = {}
    for line in out.splitlines():
        name, _, value = line.strip().partition(":")
        if name in COUNTERS:
            stats[name] = int(value)
    return stats


def set_ring(eth, size):
    sp.run(["sudo", "ethtool", "-G", eth, "tx", str(size)], check=True)
    out = sp.run(["ethtool", "-g", eth], capture_output=True, text=True).stdout
    current = out.split("Current hardware settings:")[1]
    for line in current.splitlines():
        if line.startswith("TX:"):
            return int(line.split()[1])
    raise RuntimeError("could not read the TX ring back")


def cycles_during(client, copies, tx_mpps):
    """One probe at @tx_mpps with perf counting over its measurement window."""
    perf = None
    fanout = copies + 1
    pps = max(1, int(round(min(tx_mpps, ndt._tx_cap_mpps(copies)) * 1e6)))
    try:
        client.start(ports=ndt.PORTS, force=True, mult=f"{pps}pps")
        sleep(ndt.WARMUP_SECONDS)
        before = ndt._read_port_counters(client.get_stats(ports=ndt.PORTS))
        perf = sp.run(["sudo", "perf", "stat", "-a", "-e", "cycles", "-x,", "--",
                       "sleep", str(ndt.MEASURE_SECONDS)],
                      capture_output=True, text=True)
        client.stop(ports=ndt.PORTS)
        sleep(ndt.DRAIN_SECONDS)
        after = ndt._read_port_counters(client.get_stats(ports=ndt.PORTS))
    finally:
        client.stop(ports=ndt.PORTS)
    cycles = None
    for line in perf.stderr.splitlines():
        f = line.split(",")
        if len(f) > 2 and f[2] == "cycles" and f[0].isdigit():
            cycles = float(f[0])
    rx = after["rx_pkts"] - before["rx_pkts"]
    tx = after["tx_pkts"] - before["tx_pkts"]
    return {
        "rx_frames": rx,
        "delivered": rx / (tx * fanout) if tx else 0.0,
        "cycles_per_frame": cycles / rx if cycles and rx else None,
        "core_ghz_sum": cycles / ndt.MEASURE_SECONDS / 1e9 if cycles else None,
    }


def main():
    ints = lambda s: [int(x) for x in s.split(",") if x]  # noqa: E731
    ap = argparse.ArgumentParser(description="TX ring size A/B on the fan-out.")
    ap.add_argument("--rings", type=ints, default=[1024, 4096, 8192, 32768])
    ap.add_argument("--apps", default="inline-xdp-clone,xdp-clone")
    ap.add_argument("--copies", type=ints, default=[1, 8, 64])
    ap.add_argument("--restore-ring", type=int, default=32768,
                    help="the driver Makefile's TX_RING, which the reference runs used")
    args = ap.parse_args()

    apps = {a: bench.THROUGHPUT_APPS[a] for a in args.apps.split(",")}
    eth = bench.check_nic(need_inline=any(c.get("inline") for c in apps.values()))
    client = ndt.setup_trex()
    bench.set_governor("performance")
    rows = []
    fields = ["tx_ring", "application", "configured_copies", "ndr_tx_mpps",
              "ndr_rx_mpps", "ndr_fanout", "cycles_per_frame", "core_ghz_sum",
              "over_tx_mpps", "over_delivered", *[f"over_{c}" for c in COUNTERS]]

    def save():
        with open(OUT_CSV, "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=fields, restval="", extrasaction="ignore")
            w.writeheader()
            w.writerows(rows)

    try:
        for ring in args.rings:
            got = set_ring(eth, ring)
            print(f"\n######## TX ring {got} ########", flush=True)
            for name, config in apps.items():
                for copies in args.copies:
                    print(f"\n=== ring {got} | {name} | copies={copies} ===", flush=True)
                    proc = bench.launch_app(config, copies)
                    if proc is None:
                        raise RuntimeError(f"{name} did not start")
                    try:
                        best, rate, _ = ndt.find_ndr(client, copies)
                        row = {"tx_ring": got, "application": name,
                               "configured_copies": copies}
                        if best:
                            row.update(ndr_tx_mpps=best["measured_tx_mpps"],
                                       ndr_rx_mpps=best["measured_rx_mpps"],
                                       ndr_fanout=best["measured_fanout"])
                            at = cycles_during(client, copies, rate)
                            row.update(cycles_per_frame=at["cycles_per_frame"],
                                       core_ghz_sum=at["core_ghz_sum"])
                            over_rate = rate * OVER_FACTOR
                            c0 = ethtool_stats(eth)
                            over = cycles_during(client, copies, over_rate)
                            c1 = ethtool_stats(eth)
                            row.update(over_tx_mpps=min(over_rate, ndt._tx_cap_mpps(copies)),
                                       over_delivered=over["delivered"])
                            for c in COUNTERS:
                                row[f"over_{c}"] = c1.get(c, 0) - c0.get(c, 0)
                            print(f"  NDR rx={row['ndr_rx_mpps']:.2f} Mpps  "
                                  f"{row['cycles_per_frame'] or 0:.0f} cyc/frame  "
                                  f"over: delivered={over['delivered'] * 100:.1f}% "
                                  f"tx_full={row['over_rx_xdp_tx_full']}", flush=True)
                        rows.append(row)
                        save()
                    finally:
                        bench.stop_program(proc)
    finally:
        bench.set_governor("schedutil")
        set_ring(eth, args.restore_ring)
        save()
        client.release(ports=ndt.PORTS)
        client.disconnect()


if __name__ == "__main__":
    main()
