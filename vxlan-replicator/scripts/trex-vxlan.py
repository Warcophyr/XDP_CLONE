#!/usr/bin/env python3
"""A VXLAN replication node (RFC 9574 AR-REPLICATOR) on maestrale, driven by TRex.

TRex plays the ingress leaf and every remote VTEP. It sends BUM frames,
VXLAN-encapsulated, to the replicator's tunnel address. The replicator sends
each one on to every VTEP on that VNI's flood list, and the copies come back to
TRex, since every VTEP is given TRex's MAC as its next hop. Nothing on the path
is a userspace process, so what is measured is the replication and nothing
else.

Modes, all the same job on the same frames:

  xdp         vrep.bpf.o: XDP_CLONE_TX, a page and a header rewrite per copy
  xdp-inline  vrep_inline.bpf.o: XDP_CLONE_TX on the shared RX page, the outer
              header of each copy inline in its WQE
  tc          vrep_tc.bpf.o: TC ingress, bpf_clone_redirect() per copy
  xdp-bcast   vrep_bcast.bpf.o: upstream XDP, bpf_redirect_map(BPF_F_BROADCAST)
              over a devmap, header rewritten by the devmap egress program
  linux       stock kernel: vxlan decap -> bridge flood -> vxlan encap per VTEP
              (scripts/linux-vxlan.sh)

Sweep: VTEPs per VNI x outer frame size x number of VNIs. The VNIs are cycled
frame by frame (TRex field engine), so with --vnis > 1 the node serves that many
flood lists at once, which is what a real replicator does.

Per point: the no-drop rate (input frames/s, capped where the DUT's egress hits
line rate or TRex its packet ceiling), and at a fixed output rate the unhalted
cycles per *output* frame, from perf over all CPUs minus their idle count, plus
TRex's latency histogram (one sample per copy).

Runs on maestrale. The receive queue is narrowed to one core
(electrode/scripts/dut-cores.sh one), so the NDR is one core's.

    make                                             # in vxlan-replicator/
    export ETH=enp52s0f1np1
    python3 scripts/trex-vxlan.py --modes xdp-inline --vteps 8 --frames 512 --no-ndr
    python3 scripts/trex-vxlan.py                    # the whole sweep

Output: results/vxlan_probes.csv and results/vxlan_summary.csv.
"""

import argparse
import csv
import os
import statistics
import struct
import subprocess as sp
import sys
import time

sys.path.append("/trex/v3.08/automation/trex_control_plane/interactive")
from trex.stl.api import (STLClient, STLStream, STLPktBuilder, STLTXCont,  # noqa: E402
                          STLFlowLatencyStats, STLScVmRaw, STLVmFlowVar,
                          STLVmWrFlowVar, Ether, IP, UDP, Raw)

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
REPO = os.path.dirname(ROOT)
sys.path.insert(0, os.path.join(REPO, "microbenchmark"))
import bench_common as bench  # noqa: E402

RESULTS = os.path.join(ROOT, "results")
PROBES_CSV = os.path.join(RESULTS, "vxlan_probes.csv")
SUMMARY_CSV = os.path.join(RESULTS, "vxlan_summary.csv")
CONF = os.path.join(ROOT, "vteps-trex.conf")
LOADER = os.path.join(ROOT, "bpf", "vrep")
LINUX = os.path.join(HERE, "linux-vxlan.sh")
DUT_CORES = os.path.join(REPO, "electrode", "scripts", "dut-cores.sh")

TREX_SERVER = os.environ.get("TREX_SERVER", "100.78.72.16")
PORTS = [0]

SELF_IP = "192.168.101.1"
LEAF_IP = "10.200.1.1"      # not on any flood list
VTEP_NET = "10.200.0."      # VTEP i is VTEP_NET + (i + 1)
VXLAN_PORT = 4789
VNI_BASE = 100
VNI_OFFSET = 45             # 4-byte write: rsvd1[2] (0) + the 24-bit VNI
OUTER = 50                  # Ethernet + IP + UDP + VXLAN
MAX_VTEPS = 65              # original + MLX5E_MAX_XDP_CLONES

OBJECTS = {"xdp": "vrep.bpf.o", "xdp-inline": "vrep_inline.bpf.o",
           "tc": "vrep_tc.bpf.o", "xdp-bcast": "vrep_bcast.bpf.o", "linux": None}

WARMUP_S = 2
MEASURE_S = 4
DRAIN_S = 1.0
IDLE_S = 4.0
SETTLE_S = 2.0
MIN_DELIVERED = 0.99
NDR_START_FPS = 20_000      # input frames/s
NDR_STEPS = 8
NDR_MIN_STEP = 1_000
LATENCY_PPS = 1_000
WIRE_OVERHEAD = 24          # preamble + IFG + FCS
TREX_CAP_PPS = 30e6


# ---------------------------------------------------------------------------
# Frames
# ---------------------------------------------------------------------------
def vtep_ip(i):
    return f"{VTEP_NET}{i + 1}"


def build_frame(ctx, vni):
    vx = struct.pack("!BBBBI", 0x08, 0, 0, 0, vni << 8)
    inner = (Ether(src="02:00:00:00:00:01", dst="02:00:00:00:99:99")
             / IP(src="172.16.0.1", dst="172.16.0.2") / UDP(sport=1234, dport=5678))
    outer = (Ether(src=ctx["trex_mac"], dst=ctx["dut_mac"])
             / IP(src=LEAF_IP, dst=SELF_IP, ttl=64)
             # Checksum 0: RFC 7348's SHOULD, and the field engine below
             # changes the VNI without fixing one up.
             / UDP(sport=49152, dport=VXLAN_PORT, chksum=0)
             / Raw(vx) / inner)
    pad = ctx["frame"] - len(outer)
    if pad < 16:
        raise ValueError(f"frame {ctx['frame']} B leaves no room for TRex's latency tag")
    return outer / Raw(b"\x42" * pad)


def build_streams(ctx, in_fps, latency):
    vm = None
    if ctx["vnis"] > 1:
        vm = STLScVmRaw([
            STLVmFlowVar(name="vni", min_value=VNI_BASE,
                         max_value=VNI_BASE + ctx["vnis"] - 1, size=4, op="inc"),
            STLVmWrFlowVar(fv_name="vni", pkt_offset=VNI_OFFSET),
        ])
    streams = [STLStream(packet=STLPktBuilder(pkt=build_frame(ctx, VNI_BASE), vm=vm),
                         mode=STLTXCont(pps=in_fps))]
    if latency:
        streams.append(STLStream(packet=STLPktBuilder(pkt=build_frame(ctx, VNI_BASE)),
                                 mode=STLTXCont(pps=LATENCY_PPS),
                                 flow_stats=STLFlowLatencyStats(pg_id=1)))
    return streams


def cap_fps(ctx, speed_mbps):
    """Input frames/s at which the DUT's egress reaches line rate, or TRex its
    receive ceiling, whichever is first."""
    out = min(speed_mbps * 1e6 / ((ctx["frame"] + WIRE_OVERHEAD) * 8), TREX_CAP_PPS)
    return out / ctx["vteps"]


# ---------------------------------------------------------------------------
# The DUT
# ---------------------------------------------------------------------------
def sh(cmd, check=True):
    return sp.run(cmd, shell=True, check=check, text=True, capture_output=True)


def write_conf(vnis, vteps, mac):
    with open(CONF, "w") as f:
        f.write("# generated by scripts/trex-vxlan.py: every VTEP is TRex\n")
        hi = VNI_BASE + vnis - 1
        rng = f"{VNI_BASE}-{hi}" if vnis > 1 else f"{VNI_BASE}"
        for i in range(vteps):
            f.write(f"{rng} {vtep_ip(i)} {mac}\n")


class Replicator:
    def __init__(self, eth, ctx):
        self.eth, self.ctx, self.proc = eth, ctx, None

    def _clear(self):
        sh(f"sudo bpftool net detach xdp dev {self.eth}", check=False)
        sh(f"sudo tc qdisc del dev {self.eth} clsact", check=False)

    def __enter__(self):
        c = self.ctx
        self._clear()
        if c["mode"] == "linux":
            sh(f"sudo {LINUX} up {self.eth} {VNI_BASE} {c['vnis']} {c['vteps']} "
               f"{c['trex_mac']} {SELF_IP}")
            return self
        write_conf(c["vnis"], c["vteps"], c["trex_mac"])
        obj = os.path.join(ROOT, "bpf", OBJECTS[c["mode"]])
        self.proc = sp.Popen(["sudo", LOADER, self.eth, "-o", obj, "-c", CONF, "-s", SELF_IP],
                             stdout=sp.PIPE, stderr=sp.STDOUT, text=True)
        for line in self.proc.stdout:
            if line.startswith("ready"):
                return self
            if self.proc.poll() is not None:
                break
        raise RuntimeError(f"vrep did not come up ({c['mode']})")

    def __exit__(self, *exc):
        c = self.ctx
        if c["mode"] == "linux":
            sh(f"sudo {LINUX} down {self.eth} {VNI_BASE} {c['vnis']} {c['vteps']}", check=False)
        elif self.proc and self.proc.poll() is None:
            sh(f"sudo kill -INT {self.proc.pid}", check=False)
            try:
                out, _ = self.proc.communicate(timeout=5)
                for line in out.splitlines():
                    if line.startswith("frames="):
                        print(f"  [vrep] {line}", flush=True)
            except sp.TimeoutExpired:
                sh(f"sudo kill -9 {self.proc.pid}", check=False)
        self._clear()


def cycles(seconds, cpu):
    """Unhalted cycles over @seconds: (all CPUs, the receive core).

    perf, not /proc/stat: this kernel has no CONFIG_IRQ_TIME_ACCOUNTING and a
    softirq on an otherwise idle core is never charged (see trex-bcast.py).
    All CPUs, because the stock path may complete its transmissions on another
    core than the one that received. Kernel cycles only (cycles:k): every mode
    replicates in the kernel, while the background on the DUT (gnome-shell, an
    editor's server, this script's own TRex client) is mostly userspace and
    bursty -- summed over 16 CPUs it was as large as the signal.
    """
    out = sp.run(["sudo", "perf", "stat", "-a", "-A", "-e", "cycles:k", "-x,", "--",
                  "sleep", str(seconds)], capture_output=True, text=True)
    total, core = 0.0, None
    for line in out.stderr.splitlines():
        f = line.split(",")
        if len(f) > 3 and f[0].startswith("CPU") and f[3].startswith("cycles") and f[1].isdigit():
            total += float(f[1])
            if f[0] == f"CPU{cpu}":
                core = float(f[1])
    if core is None:
        raise RuntimeError(f"perf stat gave nothing usable: {out.stderr.strip()[:300]}")
    return total, core


# ---------------------------------------------------------------------------
# Probes
# ---------------------------------------------------------------------------
def port_counters(client):
    s = client.get_stats(ports=PORTS)
    p = s.get(PORTS[0], s.get(str(PORTS[0])))
    return float(p["opackets"]), float(p["ipackets"])


def run_probe(client, ctx, in_fps, latency=False):
    in_fps = min(in_fps, ctx["cap_fps"])
    client.reset(ports=PORTS)
    client.add_streams(build_streams(ctx, max(1, int(in_fps)), latency), ports=PORTS)
    lat = None
    try:
        client.start(ports=PORTS, force=True)
        time.sleep(WARMUP_S)
        if latency:
            client.clear_pgid_stats(clear_flow_stats=True, clear_latency_stats=True)
        tx0, rx0 = port_counters(client)
        all_c, core_c = cycles(MEASURE_S, ctx["cpu"])
        if latency:
            lat = bench.latency_sample(client)
        client.stop(ports=PORTS)
        time.sleep(DRAIN_S)
        tx1, rx1 = port_counters(client)
    finally:
        client.stop(ports=PORTS)

    tx, rx = tx1 - tx0, rx1 - rx0
    expected = tx * ctx["vteps"]
    delivered = rx / expected if expected > 0 else 0.0
    net_all = max(0.0, all_c - ctx["idle_all"] * MEASURE_S)
    net_core = max(0.0, core_c - ctx["idle_core"] * MEASURE_S)
    out_frames = tx * ctx["vteps"] * min(delivered, 1.0)
    probe = {
        "requested_fps": in_fps,
        "cap_fps": ctx["cap_fps"],
        "rate_capped": in_fps >= ctx["cap_fps"] - 1e-6,
        "in_fps": tx / MEASURE_S,
        "out_mpps": rx / MEASURE_S / 1e6,
        "out_gbps_wire": rx / MEASURE_S * (ctx["frame"] + WIRE_OVERHEAD) * 8 / 1e9,
        "measured_fanout": rx / tx if tx else 0.0,
        "delivered": delivered,
        "lost": int(round(expected - rx)),
        "success": delivered >= MIN_DELIVERED,
        "core_ghz": core_c / MEASURE_S / 1e9,
        "all_ghz": all_c / MEASURE_S / 1e9,
        "cycles_per_out_all": net_all / out_frames if out_frames else None,
        "cycles_per_out_core": net_core / out_frames if out_frames else None,
        **(lat or {}),
    }
    print(f"  in {probe['in_fps'] / 1e3:8.1f} kfps  out {probe['out_mpps']:6.2f} Mpps "
          f"{probe['out_gbps_wire']:5.1f} Gb/s  delivered={delivered * 100:6.2f}%  "
          f"core={probe['core_ghz']:4.2f} GHz all={probe['all_ghz']:5.2f} GHz"
          + (f"  {probe['cycles_per_out_all']:.0f} cyc/out" if probe["cycles_per_out_all"] else "")
          + (f"  p50={lat['lat_p50']:.1f} p99={lat['lat_p99']:.1f} us" if lat else "")
          + ("  OK" if probe["success"] else "  LOSS"), flush=True)
    return probe


def find_ndr(client, ctx, record):
    cap, best = ctx["cap_fps"], None
    low, high, rate = 0.0, None, min(NDR_START_FPS, cap)
    while True:
        p = record("ndr", run_probe(client, ctx, rate))
        if not p["success"]:
            high = rate
            break
        best, low = p, rate
        if rate >= cap:
            return best
        rate = min(rate * 2, cap)
    for _ in range(NDR_STEPS):
        if high - low < NDR_MIN_STEP:
            break
        mid = (low + high) / 2
        p = record("ndr", run_probe(client, ctx, mid))
        if p["success"]:
            best, low = p, mid
        else:
            high = mid
    return best


# ---------------------------------------------------------------------------
KEYS = ["mode", "vteps", "frame", "vnis"]
PROBE_FIELDS = [*KEYS, "phase", "requested_fps", "cap_fps", "rate_capped", "in_fps",
                "out_mpps", "out_gbps_wire", "measured_fanout", "delivered", "lost",
                "success", "core_ghz", "all_ghz", "cycles_per_out_all",
                "cycles_per_out_core", *bench.LATENCY_FIELDS]
SUMMARY_FIELDS = [*KEYS, "cap_fps", "ndr_in_fps", "ndr_out_mpps", "ndr_out_gbps_wire",
                  "ndr_capped", "ndr_core_ghz", "ndr_cycles_per_out_all",
                  "fixed_out_mpps", "fixed_lossy", "fixed_cycles_per_out_all",
                  "fixed_cycles_per_out_all_sd", "fixed_cycles_per_out_core",
                  *bench.LATENCY_FIELDS]


def write_csv(path, fields, rows):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields, restval="", extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)


def summarize(ctx, ndr, fixed):
    row = {k: ctx[k] for k in KEYS}
    row["cap_fps"] = ctx["cap_fps"]
    if ndr:
        row.update(ndr_in_fps=ndr["in_fps"], ndr_out_mpps=ndr["out_mpps"],
                   ndr_out_gbps_wire=ndr["out_gbps_wire"], ndr_capped=ndr["rate_capped"],
                   ndr_core_ghz=ndr["core_ghz"],
                   ndr_cycles_per_out_all=ndr["cycles_per_out_all"])
    if fixed:
        costs = [p["cycles_per_out_all"] for p in fixed if p["cycles_per_out_all"]]
        core = [p["cycles_per_out_core"] for p in fixed if p["cycles_per_out_core"]]
        row.update(fixed_out_mpps=statistics.fmean(p["out_mpps"] for p in fixed),
                   fixed_lossy=not all(p["success"] for p in fixed))
        if costs:
            row["fixed_cycles_per_out_all"] = statistics.fmean(costs)
            row["fixed_cycles_per_out_all_sd"] = statistics.stdev(costs) if len(costs) > 1 else 0.0
        if core:
            row["fixed_cycles_per_out_core"] = statistics.fmean(core)
        for k in bench.LATENCY_FIELDS:
            vals = [p[k] for p in fixed if p.get(k) is not None]
            row[k] = statistics.fmean(vals) if vals else None
    return row


def main():
    ints = lambda s: [int(x) for x in s.split(",") if x]  # noqa: E731
    ap = argparse.ArgumentParser(description="VXLAN replication node driven by TRex.")
    ap.add_argument("--modes", default="xdp-inline,xdp,tc,linux")
    ap.add_argument("--vteps", type=ints, default=[4, 8, 16, 32, 64],
                    help="remote VTEPs per VNI = output frames per input frame")
    ap.add_argument("--frames", type=ints, default=[128, 512, 1514],
                    help="outer frame size in bytes, without FCS")
    ap.add_argument("--vnis", type=ints, default=[1],
                    help="flood lists served at once (VNIs cycled per frame)")
    ap.add_argument("--load-fps", type=int, default=500_000,
                    help="output frames/s for the fixed-load probes")
    ap.add_argument("--fixed-reps", type=int, default=3)
    ap.add_argument("--cpu", type=int, default=1, help="the core the receive queue gets")
    ap.add_argument("--restore-queues", type=int, default=1,
                    help="queues to put back at the end (the Makefile reload uses 1)")
    ap.add_argument("--trex-mac", default="94:6d:ae:f6:ec:0e",
                    help="MAC of TRex's port on grecale (ac:00.0, cfg_mlx.yaml)")
    ap.add_argument("--no-ndr", action="store_true")
    ap.add_argument("--no-fixed", action="store_true")
    args = ap.parse_args()

    modes = args.modes.split(",")
    for m in modes:
        if m not in OBJECTS:
            sys.exit(f"unknown mode {m}; known: {', '.join(OBJECTS)}")
    if max(args.vteps) > MAX_VTEPS:
        sys.exit(f"at most {MAX_VTEPS} VTEPs (the original + 64 copies)")

    eth = bench.check_nic(need_inline="xdp-inline" in modes)
    with open(f"/sys/class/net/{eth}/address") as f:
        dut_mac = f.read().strip()
    with open(f"/sys/class/net/{eth}/speed") as f:
        speed = int(f.read())
    with open(f"/sys/class/net/{eth}/mtu") as f:
        mtu = int(f.read())
    if max(args.frames) - 14 > mtu:
        sys.exit(f"frame {max(args.frames)} B needs MTU {max(args.frames) - 14}, {eth} has {mtu}")

    client = STLClient(server=TREX_SERVER)
    client.connect()
    client.acquire(ports=PORTS, force=True)
    probes, summary = [], []
    sh(f"sudo {DUT_CORES} one {eth} {args.cpu}")
    bench.set_governor("performance")

    try:
        for mode in modes:
            for m in args.vnis:
                for n in args.vteps:
                    for size in args.frames:
                        ctx = {"mode": mode, "vteps": n, "frame": size, "vnis": m,
                               "cpu": args.cpu, "trex_mac": args.trex_mac,
                               "dut_mac": dut_mac}
                        ctx["cap_fps"] = cap_fps(ctx, speed)
                        with Replicator(eth, ctx):
                            time.sleep(SETTLE_S)  # device setup, loader start
                            idle_all, idle_core = cycles(IDLE_S, args.cpu)
                            ctx["idle_all"], ctx["idle_core"] = idle_all / IDLE_S, idle_core / IDLE_S
                            print(f"\n=== {mode} | {n} VTEPs | {size} B | {m} VNIs | idle "
                                  f"{ctx['idle_all'] / 1e9:.2f} GHz all, "
                                  f"{ctx['idle_core'] / 1e6:.0f} Mcyc/s core ===", flush=True)

                            def record(phase, p, ctx=ctx):
                                probes.append({**{k: ctx[k] for k in KEYS}, "phase": phase, **p})
                                return p

                            ndr = None if args.no_ndr else find_ndr(client, ctx, record)
                            fixed = None
                            if not args.no_fixed:
                                rate = args.load_fps / n
                                fixed = [record("fixed", run_probe(client, ctx, rate, latency=True))
                                         for _ in range(args.fixed_reps)]
                        summary.append(summarize(ctx, ndr, fixed))
                        write_csv(PROBES_CSV, PROBE_FIELDS, probes)
                        write_csv(SUMMARY_CSV, SUMMARY_FIELDS, summary)
    finally:
        bench.set_governor("schedutil")
        sh(f"sudo {DUT_CORES} restore {eth} {args.restore_queues}", check=False)
        write_csv(PROBES_CSV, PROBE_FIELDS, probes)
        write_csv(SUMMARY_CSV, SUMMARY_FIELDS, summary)
        client.release(ports=PORTS)
        client.disconnect()


if __name__ == "__main__":
    main()
