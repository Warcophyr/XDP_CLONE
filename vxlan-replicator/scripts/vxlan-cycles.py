#!/usr/bin/env python3
"""Where the cycles go in the VXLAN replication node, mode by mode.

The VXLAN counterpart of microbenchmark/cycles.py, and built out of it: the same
sampling (perf record on the receive core, one sample per 100k cycles, the
kernel's sampling ceiling raised for the run), the same reading of the stacks
and the same PHASES table, so a stage here means what it means there. What is
different is the workload: the replicator of this directory, with its real
per-copy header rewrite, in all five modes trex-vxlan.py knows.

Each point is profiled at PROFILE_AT of its own no-drop rate, taken from the
sweep summaries (results/vxlan_summary_*.csv) rather than searched again. At a
fixed low rate the two XDP_CLONE modes cost the same, because most of the core
goes on interrupts and empty NAPI polls; near the limit the composition is the
cost of the path.

    python3 scripts/vxlan-cycles.py                       # 32 VTEPs, 128 and 1514 B
    python3 scripts/vxlan-cycles.py --modes xdp-bcast --vteps 8 --frames 512

Writes results/vxlan_cycles_phases.csv (cycles per output frame per stage),
results/vxlan_cycles_symbols.csv (the heaviest symbols) and
results/vxlan_cycles_summary.csv (one row per point).
"""

import argparse
import collections
import csv
import glob
import importlib.util
import os
import subprocess as sp
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
REPO = os.path.dirname(ROOT)
sys.path.insert(0, os.path.join(REPO, "microbenchmark"))
import cycles as mc  # noqa: E402  microbenchmark/cycles.py: PHASES, perf plumbing


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


tv = _load("trex_vxlan", os.path.join(HERE, "trex-vxlan.py"))
bench = tv.bench

PHASES_CSV = os.path.join(tv.RESULTS, "vxlan_cycles_phases.csv")
SYMBOLS_CSV = os.path.join(tv.RESULTS, "vxlan_cycles_symbols.csv")
SUMMARY_CSV = os.path.join(tv.RESULTS, "vxlan_cycles_summary.csv")
FOLDED_DIR = os.path.join(tv.RESULTS, "vxlan_flamegraphs")

PROFILE_AT = 0.90
WARMUP_S = 3
PROFILE_S = 10
TOP_SYMBOLS = 25
PHASE_NAMES = [name for name, _ in mc.PHASES] + ["other", "user"]


# Leaves that say where the time went but not what for: a spin_trylock is the
# per-CPU page list in the page allocator, rmqueue is the allocator itself, a
# hash lookup is the program reading the flood list. cycles.py charges a sample
# to its leaf; here a leaf in one of these two buckets is charged instead to the
# first caller up the stack that has a stage of its own.
RESOLVE_UP = {"locks", "other"}


def stack_phases(folded):
    """Cycles per stage from the folded stacks, with RESOLVE_UP applied."""
    phases = collections.Counter()
    resolved = collections.Counter()  # (leaf stage, stage it went to) -> cycles
    for stack, cyc in folded.items():
        frames = stack.split(";")[1:]  # drop the comm
        if not frames:
            continue
        leaf = mc.classify(frames[-1], "[kernel.kallsyms]" if not frames[-1].startswith("bpf_prog_") else frames[-1])
        phase = leaf
        if leaf in RESOLVE_UP:
            for sym in reversed(frames[:-1]):
                p = mc.classify(sym, sym if sym.startswith("bpf_prog_") else "[kernel.kallsyms]")
                if p not in RESOLVE_UP:
                    phase = p
                    break
            resolved[(leaf, phase)] += cyc
        phases[phase] += cyc
    return phases, resolved


def known_ndr(mode, vteps, frame):
    """No-drop input rate of a point from the sweep summaries (1 VNI)."""
    best = None
    for path in glob.glob(os.path.join(tv.RESULTS, "vxlan_summary_*.csv")):
        if "vni256" in path or "smoke" in path:
            continue
        with open(path, newline="") as f:
            for r in csv.DictReader(f):
                if (r["mode"], int(r["vteps"]), int(r["frame"]), int(r["vnis"])) == (mode, vteps, frame, 1):
                    if r.get("ndr_in_fps"):
                        best = float(r["ndr_in_fps"])
    return best


def counters(client):
    s = client.get_stats(ports=tv.PORTS)
    p = s.get(tv.PORTS[0], s.get(str(tv.PORTS[0])))
    return float(p["opackets"]), float(p["ipackets"])


def profile(client, ctx, in_fps, cpu, tag):
    client.reset(ports=tv.PORTS)
    client.add_streams(tv.build_streams(ctx, max(1, int(in_fps)), False), ports=tv.PORTS)
    data = os.path.join(tempfile.gettempdir(), f"vxlan-cycles-{tag}.data")
    stat_path = os.path.join(tempfile.gettempdir(), f"vxlan-cycles-{tag}.stat")
    try:
        client.start(ports=tv.PORTS, force=True)
        time.sleep(WARMUP_S)
        tx0, rx0 = counters(client)
        t0 = time.monotonic()
        # Counted beside the sampling, as cycles.py does: when the kernel
        # throttles the sampling interrupt, the cycles it misses are in no
        # sample's period, so the samples give the split and this the total.
        stat = mc.perf_stat_start(PROFILE_S, stat_path)
        mc.perf_record(data, PROFILE_S, [cpu])
        stat.wait()
        elapsed = time.monotonic() - t0
        tx1, rx1 = counters(client)
        client.stop(ports=tv.PORTS)
    finally:
        client.stop(ports=tv.PORTS)
    packets_in, frames_out = tx1 - tx0, rx1 - rx0
    got = mc.perf_collect(data, [cpu])
    throttles = mc.perf_throttles(data)
    counted, _ = mc.stat_sum(mc.perf_stat_read(stat_path), [cpu], "cycles")
    sp.run(["sudo", "rm", "-f", data, stat_path], check=False)
    return got, packets_in, frames_out, elapsed, throttles, counted


def main():
    ints = lambda s: [int(x) for x in s.split(",") if x]  # noqa: E731
    ap = argparse.ArgumentParser(description="Cycle breakdown of the VXLAN replicator modes.")
    ap.add_argument("--modes", default="xdp-inline,xdp,xdp-bcast,tc,linux")
    ap.add_argument("--vteps", type=ints, default=[32])
    ap.add_argument("--frames", type=ints, default=[128, 1514])
    ap.add_argument("--cpu", type=int, default=1)
    ap.add_argument("--restore-queues", type=int, default=1)
    ap.add_argument("--trex-mac", default="94:6d:ae:f6:ec:0e")
    ap.add_argument("--at", type=float, default=PROFILE_AT,
                    help="fraction of the no-drop rate to profile at")
    args = ap.parse_args()
    modes = args.modes.split(",")

    mc.check_perf()
    eth = bench.check_nic(need_inline="xdp-inline" in modes)
    with open(f"/sys/class/net/{eth}/address") as f:
        dut_mac = f.read().strip()
    with open(f"/sys/class/net/{eth}/speed") as f:
        speed = int(f.read())
    jit = mc._read_sysctl("net.core.bpf_jit_kallsyms", None, sudo=True)
    mc._write_sysctl("net.core.bpf_jit_kallsyms", 1)

    client = tv.STLClient(server=tv.TREX_SERVER)
    client.connect()
    client.acquire(ports=tv.PORTS, force=True)
    tv.sh(f"sudo {tv.DUT_CORES} one {eth} {args.cpu}")
    bench.set_governor("performance")
    saved = mc.raise_sampling_ceiling()
    os.makedirs(FOLDED_DIR, exist_ok=True)
    # Re-profiling some points replaces their rows and keeps everyone else's.
    redo = {(m, str(n), str(f)) for m in modes for n in args.vteps for f in args.frames}

    def keep(path):
        if not os.path.exists(path):
            return []
        with open(path, newline="") as f:
            return [r for r in csv.DictReader(f) if (r["mode"], r["vteps"], r["frame"]) not in redo]

    phase_rows, symbol_rows, summary_rows = keep(PHASES_CSV), keep(SYMBOLS_CSV), keep(SUMMARY_CSV)

    try:
        for size in args.frames:
            for n in args.vteps:
                for mode in modes:
                    ndr = known_ndr(mode, n, size)
                    if not ndr:
                        print(f"skip {mode} {n} VTEPs {size} B: no no-drop rate in the summaries")
                        continue
                    ctx = {"mode": mode, "vteps": n, "frame": size, "vnis": 1, "cpu": args.cpu,
                           "trex_mac": args.trex_mac, "dut_mac": dut_mac}
                    ctx["cap_fps"] = tv.cap_fps(ctx, speed)
                    rate = min(ndr * args.at, ctx["cap_fps"])
                    tag = f"{mode}-{n}-{size}"
                    with tv.Replicator(eth, ctx):
                        time.sleep(tv.SETTLE_S)
                        got, pin, fout, elapsed, thr, counted = profile(client, ctx, rate, args.cpu, tag)

                    phases, resolved = stack_phases(got["folded"])
                    sampled = sum(phases.values())
                    scale = counted / sampled if sampled and counted else 1.0
                    for p in list(phases):
                        phases[p] *= scale
                    for (frm, to), cyc in resolved.most_common(4):
                        print(f"  [{frm} -> {to}: {cyc / 1e6:.0f} Mcycles]")
                    busy = sum(c for p, c in phases.items() if p != "idle")
                    # perf_record's window and TRex's counter window are the same
                    # sleep; scale the frames to the sampled seconds.
                    fout_w = fout * PROFILE_S / elapsed
                    pin_w = pin * PROFILE_S / elapsed
                    per_out = lambda c: c / fout_w if fout_w else 0.0  # noqa: E731
                    delivered = fout / (pin * n) if pin else 0.0
                    print(f"\n=== {mode} | {n} VTEPs | {size} B | at {rate / 1e3:.0f} kfps in "
                          f"({args.at:.0%} of NDR) | delivered {delivered:.2%} | "
                          f"{busy / fout_w:.0f} busy cycles/out | {got['samples']} samples, "
                          f"{thr} throttles, counted/sampled {scale:.2f} ===", flush=True)
                    for p in PHASE_NAMES:
                        if phases.get(p):
                            share = phases[p] / busy if p != "idle" else None
                            print(f"  {p:14s} {phases[p] / fout_w:7.1f} cyc/out"
                                  + (f"  {share:6.1%}" if share is not None else "  (idle)"))
                            phase_rows.append({"mode": mode, "vteps": n, "frame": size, "phase": p,
                                               "cycles": int(phases[p]),
                                               "cycles_per_out": round(per_out(phases[p]), 2),
                                               "share_of_busy": round(share, 4) if share is not None else ""})
                    for (dso, sym), cyc in got["self_cycles"].most_common(TOP_SYMBOLS):
                        symbol_rows.append({"mode": mode, "vteps": n, "frame": size, "symbol": sym,
                                            "dso": dso, "phase": mc.classify(sym, dso),
                                            "cycles_per_out": round(per_out(cyc * scale), 2),
                                            "share_of_busy": round(cyc * scale / busy, 4) if busy else ""})
                    summary_rows.append({"mode": mode, "vteps": n, "frame": size, "ndr_in_fps": ndr,
                                         "profiled_at": args.at, "profiled_in_fps": round(rate), "packets_in": int(pin_w),
                                         "frames_out": int(fout_w), "delivered": round(delivered, 4),
                                         "busy_cycles": int(busy),
                                         "busy_cycles_per_out": round(busy / fout_w, 1) if fout_w else "",
                                         "samples": got["samples"], "throttles": thr,
                                         "counted_cycles": int(counted), "sample_scale": round(scale, 3)})
                    mc.write_folded(got["folded"], os.path.join(FOLDED_DIR, f"{tag}.folded"))
                    for path, fields, rows in (
                            (PHASES_CSV, ["mode", "vteps", "frame", "phase", "cycles", "cycles_per_out", "share_of_busy"], phase_rows),
                            (SYMBOLS_CSV, ["mode", "vteps", "frame", "symbol", "dso", "phase", "cycles_per_out", "share_of_busy"], symbol_rows),
                            (SUMMARY_CSV, list(summary_rows[-1].keys()), summary_rows)):
                        with open(path, "w", newline="") as f:
                            w = csv.DictWriter(f, fieldnames=fields, restval="")
                            w.writeheader()
                            w.writerows(rows)
    finally:
        mc.restore_sampling_ceiling(saved)
        if jit is not None:
            mc._write_sysctl("net.core.bpf_jit_kallsyms", jit)
        bench.set_governor("schedutil")
        tv.sh(f"sudo {tv.DUT_CORES} restore {eth} {args.restore_queues}", check=False)
        client.release(ports=tv.PORTS)
        client.disconnect()
    print(f"\nWrote {PHASES_CSV}\n      {SYMBOLS_CSV}\n      {SUMMARY_CSV}")


if __name__ == "__main__":
    main()
