#!/usr/bin/env python3
"""Pass 3: latency and CPU of the replicator variants, under two interrupt
moderation settings, paired.

Passes 1 and 2 left two questions open:

  - their CPU columns read /proc/stat as (total - idle) / total, which on this
    kernel (no CONFIG_IRQ_TIME_ACCOUNTING, tickless idle) drops the time a core
    spends in a hardirq and its softirq while otherwise idle: a core doing TC's
    clones at 844 kpps read 11 % busy. repbench.cpu_busy() is now 1 - idle /
    wall-clock; this pass also runs `perf stat -e ref-cycles` on the same cores
    (unhalted reference cycles over TSC cycles) as an independent check.

  - tc and the socket baseline showed 100-275 us of probe latency at moderate
    load, XDP 6-14 us, and all three 5 us unloaded. Two mechanisms fit:
    adaptive interrupt moderation (DIM, on by default here) holding packets
    back, and head-of-line blocking in the NAPI poll -- the probe's XDP_TX
    doorbell rings after the whole batch, every XDP_PASS packet's stack and TC
    work included. Each window records queue 0's polls, interrupts and arms
    (ethtool ch0_*) and packets, so packets per poll and interrupts per second
    tell the two apart; and each variant is measured with moderation as found
    and then off (tune.sh's settings: adaptive off, rx/tx-usecs 0, frames 1),
    back to back within one start of the variant, so the comparison is paired.

Loads are those of pass 1: the common 200 kframes/s out, and half of each
variant's no-drop rate (report.conservative). No search here.

    python3 latcpu.py --ndr-from results/night-X/pass1 --out results/night-X/pass3
"""
import argparse
import csv
import json
import os
import re
import subprocess as sp
import sys
import time

import pandas as pd

import repbench as rb
from repbench import log, run
from report import conservative

TSC_HZ = 3.096e9   # dmesg: "tsc: Detected 3096.000 MHz TSC"
CH_KEYS = ("ch0_poll", "ch0_events", "ch0_arm", "rx0_packets", "rx0_xdp_tx_xmit")
MODES = ("default", "off")


def ch_counters():
    c = {}
    for line in run(f"ethtool -S {rb.ETH}", check=False).stdout.splitlines():
        k, _, v = line.strip().partition(":")
        if k in CH_KEYS:
            c[k] = int(v)
    return c


def coalesce_snapshot():
    text = run(f"ethtool -c {rb.ETH}").stdout
    m = re.search(r"Adaptive RX:\s*(\w+)\s+TX:\s*(\w+)", text)
    snap = {"arx": m.group(1), "atx": m.group(2), "raw": text}
    for k in ("rx-usecs", "rx-frames", "tx-usecs", "tx-frames"):
        m = re.search(rf"^{k}:\s*(\S+)", text, re.M)
        snap[k] = m.group(1) if m else None
    return snap


def coalesce_apply(mode, snap):
    if mode == "off":
        run(f"sudo ethtool -C {rb.ETH} adaptive-rx off adaptive-tx off "
            f"rx-usecs 0 rx-frames 1 tx-usecs 0 tx-frames 1")
    else:
        # Adaptive first: with it on, the static values may be refused.
        run(f"sudo ethtool -C {rb.ETH} adaptive-rx {snap['arx']} adaptive-tx {snap['atx']}",
            check=False)
        vals = " ".join(f"{k} {snap[k]}" for k in ("rx-usecs", "rx-frames", "tx-usecs", "tx-frames")
                        if snap[k] not in (None, "n/a"))
        if vals:
            run(f"sudo ethtool -C {rb.ETH} {vals}", check=False)


class LatTrex(rb.Trex):
    def window(self, n, measure):
        c = self.c
        rb.mem_guard_check()
        c.start(ports=rb.PORTS, force=True)
        time.sleep(rb.WARMUP)
        c.clear_pgid_stats(clear_flow_stats=True, clear_latency_stats=True)
        tx0, rx0 = rb.port_counters(c)
        ch0, cpu0, t0 = ch_counters(), rb.cpu_times(), time.time()
        perf = sp.Popen(["sudo", "perf", "stat", "-C", f"{rb.REP_CPU},{rb.SOCK_CPU}", "-A",
                         "-e", "ref-cycles", "-x,", "--", "sleep", str(measure)],
                        stdout=sp.DEVNULL, stderr=sp.PIPE, text=True)
        time.sleep(measure)
        lat = rb.bench.latency_sample(c, pg_id=1) if self.probe else None
        cpu1, ch1, t1 = rb.cpu_times(), ch_counters(), time.time()
        perr = perf.communicate(timeout=30)[1]
        c.stop(ports=rb.PORTS)
        time.sleep(rb.DRAIN)
        tx1, rx1 = rb.port_counters(c)
        ptx = prx = 0.0
        if self.probe:
            try:
                ptx, prx = rb.bench.flow_counters(c, 1)
            except RuntimeError:
                pass
        tx, rx = (tx1 - tx0) - ptx, (rx1 - rx0) - prx
        wall = t1 - t0
        row = {"window_s": wall, "tx_pkts": tx, "rx_pkts": rx, "tx_pps": tx / measure,
               "rx_pps": rx / measure, "probe_tx": ptx, "probe_rx": prx,
               "delivery": (rx / (tx * n)) if tx > 0 else float("nan"),
               "fanout": (rx / tx) if tx > 0 else float("nan")}
        busy = rb.cpu_busy(cpu0, cpu1)
        row["cpu_rep"] = busy.get(rb.REP_CPU, float("nan"))
        row["cpu_sock"] = busy.get(rb.SOCK_CPU, float("nan"))
        row["cpu_total_cores"] = sum(busy.values())
        for line in perr.splitlines():
            p = line.split(",")
            if len(p) > 3 and p[0].startswith("CPU") and p[3].startswith("ref-cycles"):
                try:
                    frac = float(p[1]) / (TSC_HZ * measure)
                except ValueError:
                    continue
                if p[0] == f"CPU{rb.REP_CPU}":
                    row["ref_rep"] = frac
                elif p[0] == f"CPU{rb.SOCK_CPU}":
                    row["ref_sock"] = frac
        d = {k: ch1.get(k, 0) - ch0.get(k, 0) for k in CH_KEYS}
        row["polls_per_s"] = d["ch0_poll"] / wall
        row["irqs_per_s"] = d["ch0_events"] / wall
        row["arms_per_s"] = d["ch0_arm"] / wall
        row["pkts_per_poll"] = d["rx0_packets"] / d["ch0_poll"] if d["ch0_poll"] else float("nan")
        row["pkts_per_irq"] = d["rx0_packets"] / d["ch0_events"] if d["ch0_events"] else float("nan")
        # rx0_packets counts only what goes up the stack: for the XDP variants
        # it is 0 and pkts_per_poll with it. The raw deltas let a report count
        # an XDP variant's packets from rx0_xdp_tx_xmit (N frames per packet).
        for k in CH_KEYS:
            row["d_" + k] = d[k]
        if lat:
            row.update(lat)
        return row


KEYS = ["frame", "n", "variant", "mode", "phase", "rep", "offered_pps", "ok", "tx_pps", "rx_pps",
        "delivery", "fanout", "lat_min", "lat_avg", "lat_p50", "lat_p90", "lat_p99", "lat_max",
        "probe_tx", "probe_rx", "cpu_rep", "ref_rep", "cpu_sock", "ref_sock", "cpu_total_cores",
        "polls_per_s", "irqs_per_s", "arms_per_s", "pkts_per_poll", "pkts_per_irq", "window_s"] + \
       ["d_" + k for k in CH_KEYS]


def main():
    rb.restore_on_signals()
    ap = argparse.ArgumentParser()
    ap.add_argument("--ndr-from", required=True, help="a repbench pass directory")
    ap.add_argument("--frames", type=int, nargs="+", default=[466, 1300])
    ap.add_argument("--fanouts", type=int, nargs="+", default=[1, 2, 4, 8, 16, 32, 64])
    ap.add_argument("--variants", nargs="+", default=["base", "tc", "xdp"])
    ap.add_argument("--reps", type=int, default=3)
    ap.add_argument("--out", required=True)
    args = ap.parse_args()

    ndr = conservative(pd.read_csv(os.path.join(args.ndr_from, "summary.csv")),
                       pd.read_csv(os.path.join(args.ndr_from, "windows.csv")))
    ndr = {(int(r.frame), int(r.n), r.variant): float(r.ndr_cons_pps) for r in ndr.itertuples()}

    os.makedirs(args.out, exist_ok=True)
    os.environ["ETH"] = rb.ETH
    rb.bench.check_nic(rb.ETH, need_inline=any(v in rb.NEEDS_NO_MPWQE for v in args.variants))
    rb.wait_for_free_testbed()
    snap = rb.nicstate.snapshot(rb.ETH)
    rb.nicstate.save(os.path.join(args.out, "nic_before.json"), snap)
    coal = coalesce_snapshot()
    with open(os.path.join(args.out, "coalesce_before.txt"), "w") as f:
        f.write(coal["raw"])
    trex = LatTrex()
    with open(os.path.join(args.out, "meta.json"), "w") as f:
        json.dump({"started": time.strftime("%F %T"), "args": vars(args), "coalesce": coal,
                   **rb.provenance(snap, trex)}, f, indent=1, default=str)
    rb.bench.set_governor("performance")
    added = []
    rows_f = open(os.path.join(args.out, "windows.csv"), "a", newline="")
    rows_w = csv.DictWriter(rows_f, fieldnames=KEYS, extrasaction="ignore")
    if rows_f.tell() == 0:
        rows_w.writeheader()
    cur = {}
    try:
        added = rb.nicstate.steer(rb.ETH, snap, rb.REP_CPU, [rb.FANOUT_PORT, rb.PROBE_PORT])
        for frame in args.frames:
            for n in args.fanouts:
                for vname in args.variants:
                    rb.wait_for_free_testbed()
                    log(f"== frame {frame} N {n} variant {vname}")
                    v = rb.Variant(vname, n, os.path.join(args.out, "conf", f"{vname}-{n}"))
                    try:
                        v.start()
                        half = ndr.get((frame, n, vname), 0.0) / 2
                        plans = [("lat0", 0, 1), ("latC", rb.COMMON_LOAD_FPS / n, args.reps)]
                        if half > 0:
                            plans.append(("latH", half, args.reps))
                        for mode in MODES:
                            coalesce_apply(mode, coal)
                            for phase, load, reps in plans:
                                p50 = []
                                for rep in range(1, reps + 1):
                                    trex.load(frame, load, rb.PROBE_PPS)
                                    row = trex.window(n, rb.LAT_MEASURE)
                                    row.update(frame=frame, n=n, variant=vname, mode=mode,
                                               phase=phase, rep=rep, offered_pps=load,
                                               ok=int(load == 0 or row["delivery"] >= rb.NDR_DELIVERED))
                                    rows_w.writerow(row)
                                    rows_f.flush()
                                    p50.append(row.get("lat_p50", float("nan")))
                                log(f"   {mode:7s} {phase}: p50 {sum(p50)/len(p50):7.1f} us "
                                    f"cpu5 {row['cpu_rep']*100:5.1f}% ref {row.get('ref_rep', float('nan'))*100:5.1f}% "
                                    f"pkts/poll {row['pkts_per_poll']:.1f} irq/s {row['irqs_per_s']:.0f}")
                    except Exception as e:
                        log(f"   ERROR at frame {frame} N {n} {vname}: {e!r}")
                    finally:
                        coalesce_apply("default", coal)
                        v.stop(snap)
        return 0
    finally:
        rows_f.close()
        coalesce_apply("default", coal)
        now = coalesce_snapshot()
        if any(now[k] != coal[k] for k in ("arx", "atx", "rx-usecs", "rx-frames", "tx-usecs", "tx-frames")):
            log(f"WARNING: coalescing differs after restore:\n{now['raw']}")
        try:
            trex.c.stop(ports=rb.PORTS)
            trex.c.release(ports=rb.PORTS)
            trex.c.disconnect()
        except Exception:
            pass
        problems = rb.nicstate.restore(rb.ETH, snap, added)
        rb.bench.set_governor(snap["governor"])
        rb.nicstate.save(os.path.join(args.out, "nic_after.json"), rb.nicstate.snapshot(rb.ETH))
        log("NIC restored" + ("" if not problems else " WITH PROBLEMS: " + "; ".join(problems)))
        log("done")


if __name__ == "__main__":
    sys.exit(main())
