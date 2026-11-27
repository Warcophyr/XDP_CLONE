#!/usr/bin/env python3
"""What scallop's per-copy logic costs on the clone driver.

Same node, same packets (AV1 RTP with a dependency descriptor, one flow, from
TRex), same N; three programs:

  fc       flexicast/bpf/fc_replicator: header-only replication, the floor
  sfu-hi   scallop/bpf/sfu: every receiver without rate adaptation -- the
           descriptor is parsed and every receiver's rewriter runs, nothing
           is dropped
  sfu-ra   the same, receivers in turn at hi / mid / lo: L1T3 drops some
           copies, the rewriters count them

Each in three builds, chosen by a suffix: none (the copy path: a page and an
in-place rewrite per copy), -gather (the shared page, each copy's header handed
to the NIC by gather: mellanox-clone-xdp 132296b) and -bcast (no clone driver:
the stock kernel's BPF_F_BROADCAST over a devmap, a devmap egress program per
frame). fc-gather and fc-bcast are the same floor in those builds.

There is no scallop baseline here (its software model needs libnice, which is
not installed), so this is the price of the SFU logic relative to a plain
replicator, not a comparison with Scallop. Expected frames per input packet for
sfu-ra follow from L1T3 over the 64 template ids the profile cycles through:
hi keeps all, mid keeps tid%5 in {0,1,2} (39 of 64), lo keeps {0,1} (26 of 64).

    python3 sfubench.py --out results/sfu1
"""
import argparse
import csv
import json
import os
import sys
import time

import latcpu as lc
import repbench as rb
from repbench import log, run, STLProfile

SFU_PORT = 3000
SFUCTL = os.path.join(rb.ROOT, "scallop/bpf/sfuctl")
OBJ_SFU = os.path.join(rb.ROOT, "scallop/bpf/sfu.bpf.o")
SFU_OBJS = {"": OBJ_SFU,
            "-inline": os.path.join(rb.ROOT, "scallop/bpf/sfu_inline.bpf.o"),
            "-gather": os.path.join(rb.ROOT, "scallop/bpf/sfu_gather.bpf.o"),
            "-bcast": os.path.join(rb.ROOT, "scallop/bpf/sfu_bcast.bpf.o")}
FC_OBJS = {"fc": "xdp", "fc-inline": "xdp-inline", "fc-gather": "xdp-gather",
           "fc-bcast": "xdp-bcast"}
RTP_PROFILE = os.path.join(rb.HERE, "profiles/rtp_dd.py")
# The software SFU of the paper's comparison: mediasoup (scallop/mediasoup),
# one worker pinned to one core as in their Section 2.2, fed plain RTP. It
# forwards and rewrites, but does not negotiate the dependency descriptor, so
# it does no L1T3 dropping: its counterpart is sfu-hi, not sfu-ra.
MS = "ms"
MS_JS = os.path.join(rb.ROOT, "scallop/mediasoup/sfu.js")
COMMON_IN_PPS = 100_000
KEEP = {"hi": 1.0, "mid": 39 / 64, "lo": 26 / 64, "nosvc": 1.0}


def build_of(variant):
    """'-gather' for sfu-ra-gather, '' for sfu-hi, ..."""
    for suffix in ("-inline", "-gather", "-bcast"):
        if variant.endswith(suffix):
            return suffix
    return ""


def is_ra(variant):
    return variant.startswith("sfu-ra")


def targets(variant, n):
    if is_ra(variant):
        return [("hi", "mid", "lo")[i % 3] for i in range(n)]
    return ["nosvc"] * n


class SfuTrex(rb.Trex):
    def load(self, frame, load_pps, probe_pps=0):
        os.environ.update({
            "REPBENCH_FRAME": str(frame), "REPBENCH_LOAD_PPS": str(int(load_pps)),
            "REPBENCH_DUT_MAC": rb.DUT_MAC, "REPBENCH_FANOUT_IP": rb.FANOUT_IP,
            "REPBENCH_FANOUT_PORT": str(SFU_PORT)})
        streams = STLProfile.load_py(RTP_PROFILE, direction=0, port_id=0).get_streams()
        if probe_pps > 0:
            # repbench's probe (pg_id 1) beside the RTP load (pg_id 2): its
            # profile with the load at zero yields the probe stream alone.
            os.environ.update({"REPBENCH_LOAD_PPS": "0", "REPBENCH_PROBE_PPS": str(int(probe_pps)),
                               "REPBENCH_PROBE_IP": rb.PROBE_IP})
            streams += STLProfile.load_py(rb.PROFILE, direction=0, port_id=0).get_streams()
            os.environ["REPBENCH_LOAD_PPS"] = str(int(load_pps))
        self.c.reset(ports=rb.PORTS)
        self.c.add_streams(streams, ports=rb.PORTS)
        self.probe = probe_pps > 0


class SfuVariant(rb.Variant):
    # With --lat-only the probe goes through the kernel in every variant: the SFU
    # program passes whatever is not media up the stack and has no router, so
    # fc does not route it either (no -x), and both forward it the same way.
    route_probe = True

    def start(self):
        os.makedirs(self.workdir, exist_ok=True)
        if self.name == MS:
            # As repbench's socket baseline: the XDP program only routes (no -R,
            # so port 3000 goes up the stack), and the kernel reaches every
            # receiver through a permanent neighbour with TRex's MAC.
            rcv, hosts = rb.write_confs(self.n, self.workdir)
            x = f"-x {hosts} " if self.route_probe else ""
            self._launch(f"sudo {rb.FCREP} xdp {rb.ETH} -o {rb.XDP_OBJS['xdp']} -r {rcv} {x}"
                         f"-f {rb.FANOUT_IP} -p {SFU_PORT}")
            rb.run(f"sudo ip route replace {rb.RCV_PREFIX}.0.0/16 dev {rb.ETH}")
            for i in range(self.n):
                ip = rb.receiver_ip(i)
                rb.run(f"sudo ip neigh replace {ip} lladdr {rb.TREX_MAC} dev {rb.ETH} nud permanent")
                self.neighs.append(ip)
            rcvs = " ".join(f"{rb.receiver_ip(i)}:{40000 + i}" for i in range(self.n))
            self._launch(f"env SFU_LISTEN={rb.FANOUT_IP} SFU_PORT={SFU_PORT} SFU_RECEIVERS='{rcvs}' "
                         f"taskset -c {rb.SOCK_CPU} node {MS_JS}")
            return
        if self.name in FC_OBJS:
            rcv, hosts = rb.write_confs(self.n, self.workdir)
            x = f"-x {hosts} " if self.route_probe else ""
            self._launch(f"sudo {rb.FCREP} xdp {rb.ETH} -o {rb.XDP_OBJS[FC_OBJS[self.name]]} "
                         f"-r {rcv} {x}-f {rb.FANOUT_IP} -p {SFU_PORT} -R")
            return
        conf = os.path.join(self.workdir, "streams.conf")
        with open(conf, "w") as f:
            f.write("stream 20.0.0.1 1234 0x11223344\n")
            for i, t in enumerate(targets(self.name, self.n)):
                f.write(f"rcv {rb.receiver_ip(i)} {40000 + i} {rb.TREX_MAC} {t}\n")
        self._launch(f"sudo {SFUCTL} {rb.ETH} -o {SFU_OBJS[build_of(self.name)]} -c {conf} "
                     f"-s {rb.FANOUT_IP}:{SFU_PORT} -d 12")


def calibrate(trex, frame, n_formula, exact, pps=10_000):
    """Measured frames per input packet at 10 kpps (or pps), checked against the formula.

    The formula assumes the profile's template ids come round evenly; a
    multi-core generator only approximates that, so the measured value is what
    the no-drop criterion uses -- provided it is within 2 % of the formula
    (0.01 frames for the variants that drop nothing), which is what says the
    program and the expectation agree at all.
    """
    trex.load(frame, pps)
    row = trex.window(n_formula, 5.0)
    meas = row["fanout"]
    ok = abs(meas - n_formula) <= (0.01 if exact else 0.02 * n_formula)
    log(f"   calibration: {meas:.4f} frames per packet measured, {n_formula:.4f} expected"
        f" -> {'OK' if ok else 'MISMATCH'}")
    if not ok:
        raise RuntimeError(f"fan-out {meas:.4f} vs expected {n_formula:.4f}")
    return meas


def l1t3_keeps(target, tid):
    m = tid % 5
    if target in ("hi", "nosvc"):
        return True
    if target == "mid":
        return m not in (3, 4)
    return m not in (2, 3, 4)


def check_sfu_frames(pkts, vname, n):
    """The copies on the wire, per input packet (frames grouped by the gaps a
    low rate leaves between packets). For the SFU: exactly the receivers L1T3
    keeps for the packet's template id (read from the descriptor in the payload,
    which the copies carry unchanged), each from the SFU's address and port 3000
    to the receiver's port, IP checksum valid, UDP checksum zero, the payload the
    same in every copy, and the sender's sequence number on every receiver that
    never drops. For fc: N frames, the receivers' addresses, source and ports
    untouched. MACs everywhere. Returns (ok, detail)."""
    if len(pkts) < 3:
        return False, f"captured {len(pkts)} frames"
    groups, cur, last = [], [], None
    for p in pkts:
        if last is not None and p["ts"] - last > 0.005:
            groups.append(cur)
            cur = []
        cur.append(p["binary"])
        last = p["ts"]
    groups.append(cur)
    groups = groups[:-1] if len(groups) > 3 else groups   # the last may be cut by the limit
    tg = targets(vname, n)
    by_addr = {(rb.receiver_ip(i), 40000 + i): i for i in range(n)}
    fc_addr = {rb.receiver_ip(i): i for i in range(n)}
    dut = bytes.fromhex(rb.DUT_MAC.replace(":", ""))
    trex_mac = bytes.fromhex(rb.TREX_MAC.replace(":", ""))
    for g, frames in enumerate(groups):
        got, body, seqs = set(), None, {}
        for k, b in enumerate(frames):
            where = f"packet {g} frame {k}"
            if len(b) < 62 or b[12:14] != b"\x08\x00":
                return False, f"{where}: not an IPv4 frame"
            ip, udp = b[14:34], b[34:42]
            if b[0:6] != trex_mac or b[6:12] != dut:
                return False, f"{where}: MACs"
            if ip[0] != 0x45 or rb._csum16(ip) != 0xffff:
                return False, f"{where}: IP header or checksum"
            src, dst = ".".join(map(str, ip[12:16])), ".".join(map(str, ip[16:20]))
            sport, dport, ucs = (int.from_bytes(udp[i:i + 2], "big") for i in (0, 2, 6))
            if vname in FC_OBJS:
                if (src, sport, dport) != ("20.0.0.1", 1234, SFU_PORT) or dst not in fc_addr:
                    return False, f"{where}: {src}:{sport} -> {dst}:{dport}"
                i = fc_addr[dst]
            else:
                if (src, sport) != (rb.FANOUT_IP, SFU_PORT) or (dst, dport) not in by_addr:
                    return False, f"{where}: {src}:{sport} -> {dst}:{dport}"
                i = by_addr[(dst, dport)]
            if ucs:
                return False, f"{where}: UDP checksum {ucs:#06x}, want 0"
            if i in got:
                return False, f"{where}: receiver {i} twice"
            got.add(i)
            rest = b[46:]
            if body is None:
                body = rest
            elif rest != body:
                return False, f"{where}: payload differs between copies"
            seqs[i] = int.from_bytes(b[44:46], "big")
        tid = body[59 - 46] & 0x3F
        want = set(range(n)) if vname in FC_OBJS else {i for i in range(n) if l1t3_keeps(tg[i], tid)}
        if got != want:
            return False, f"packet {g} (tid {tid}): receivers {sorted(got)}, want {sorted(want)}"
        never = [i for i in got if vname in FC_OBJS or tg[i] in ("hi", "nosvc")]
        if len({seqs[i] for i in never}) > 1:
            return False, f"packet {g}: receivers that never drop carry different sequence numbers"
    return True, f"{len(groups)} packets, receivers and headers right"


def wire_check_sfu(trex, vname, n, frame, packets=8, pps=20):
    c = trex.c
    trex.load(frame, pps)
    cap = c.start_capture(rx_ports=rb.PORTS, limit=packets * n, mode="fixed",
                          bpf_filter="udp")
    c.start(ports=rb.PORTS, force=True)
    time.sleep(packets / pps + 1.0)
    c.stop(ports=rb.PORTS)
    time.sleep(0.5)
    pkts = []
    c.stop_capture(cap["id"], output=pkts)
    pkts.sort(key=lambda p: p["index"])
    return check_sfu_frames(pkts, vname, n)


def probe_route(on):
    """The probe's way back to TRex through the kernel: a /32 and a permanent
    neighbour with TRex's MAC on the DUT port, removed at the end."""
    if on:
        rb.run(f"sudo ip neigh replace {rb.PROBE_IP} lladdr {rb.TREX_MAC} dev {rb.ETH} nud permanent")
        rb.run(f"sudo ip route replace {rb.PROBE_IP}/32 dev {rb.ETH}")
    else:
        rb.run(f"sudo ip route del {rb.PROBE_IP}/32 dev {rb.ETH}", check=False)
        rb.run(f"sudo ip neigh del {rb.PROBE_IP} dev {rb.ETH}", check=False)


def read_ndr(dirs):
    """(variant, n) -> NDR in input packets/s, the last summary that has it."""
    ndr = {}
    for d in dirs:
        path = os.path.join(d, "summary.csv")
        if os.path.exists(path):
            for r in csv.DictReader(open(path)):
                ndr[(r["variant"], int(r["n"]))] = float(r["ndr_pps"])
    return ndr


def run_latency(args, trex, emit):
    """The probe's latency (repbench's, uncloned, steered to the replicating
    core's queue) at two loads per variant and N: the common 100 kpps, and
    --lat-frac of the variant's NDR. One window of rb.LAT_MEASURE each."""
    ndr = read_ndr(args.ndr_from)
    out = []
    keys = ["lat_min", "lat_p50", "lat_p90", "lat_p99", "lat_max"]
    for n in args.fanouts:
        for vname in args.variants:
            rb.wait_for_free_testbed()
            n_eff = sum(KEEP[t] for t in targets(vname, n)) if vname not in FC_OBJS else float(n)
            rb.cur.clear()
            rb.cur.update(frame=args.frame, n=n, variant=vname, rep=1, n_eff=n_eff)
            log(f"== N {n} {vname}: latency")
            v = SfuVariant(vname, n, os.path.join(args.out, "conf", f"{vname}-{n}"))
            try:
                v.start()
                n_eff = calibrate(trex, args.frame, n_eff, not is_ra(vname))
                rb.cur["n_eff"] = n_eff
                loads = [("common", COMMON_IN_PPS)]
                if (vname, n) in ndr and ndr[(vname, n)] > 0:
                    loads.append(("frac", args.lat_frac * ndr[(vname, n)]))
                s = {"frame": args.frame, "n": n, "variant": vname, "n_eff": n_eff}
                for tag, pps in loads:
                    trex.load(args.frame, pps, rb.PROBE_PPS)
                    row = trex.window(n_eff, rb.LAT_MEASURE)
                    row.update(phase=f"lat-{tag}", offered_pps=pps,
                               ok=int(row["delivery"] >= rb.NDR_DELIVERED))
                    emit(row)
                    s.update({f"{tag}_in_pps": pps, f"{tag}_delivery": row["delivery"],
                              f"{tag}_cpu_rep": row["cpu_rep"], f"{tag}_probe_lost":
                              row["probe_tx"] - row["probe_rx"]})
                    s.update({f"{tag}_{k}": row.get(k, "") for k in keys})
                    log(f"   {tag}: {pps/1e3:.1f} kpps in, delivery {row['delivery']*100:.2f}%, "
                        f"cpu {row['cpu_rep']*100:.1f}%, probe p50 {row.get('lat_p50', '?')} "
                        f"p99 {row.get('lat_p99', '?')} us")
                out.append(s)
                fields = list(dict.fromkeys(k for r in out for k in r))
                with open(os.path.join(args.out, "latency.csv"), "w", newline="") as f:
                    w = csv.DictWriter(f, fieldnames=fields)
                    w.writeheader()
                    w.writerows(out)
            except Exception as e:
                log(f"   ERROR at N {n} {vname}: {e!r}")
            finally:
                v.stop(snap_holder[0])
    return 0


snap_holder = [None]

coal_holder = [None]


def run_fwd_latency(args, trex):
    """The paper's Figure 15 on our bench: one sender, one receiver (a two-party
    call), the media stream itself carrying TRex's latency signature, at
    --fwd-pps (their 720p call is ~290 packets/s per participant). Each variant
    twice, interrupt moderation as found and then off (latcpu.py's settings),
    because at this rate moderation decides the latency of any packet on this
    NIC. Writes fwdlat.csv (percentiles) and fwdlat_hist.json (the corrected
    histograms, what the CDF is drawn from)."""
    out, hists = [], {}
    keys = ["lat_min", "lat_avg", "lat_p50", "lat_p90", "lat_p95", "lat_p99", "lat_max"]
    for vname in args.variants:
        rb.wait_for_free_testbed()
        rb.cur.clear()
        rb.cur.update(frame=args.frame, n=1, variant=vname, rep=1, n_eff=1.0)
        log(f"== {vname}: forwarding latency, N = 1, {args.fwd_pps} packets/s")
        v = SfuVariant(vname, 1, os.path.join(args.out, "conf", f"{vname}-fwd"))
        try:
            v.start()
            calibrate(trex, args.frame, 1.0, True)
            for mode in ("default", "off"):
                lc.coalesce_apply(mode, coal_holder[0])
                os.environ["REPBENCH_RTP_LATENCY"] = "1"
                trex.load(args.frame, args.fwd_pps)
                os.environ["REPBENCH_RTP_LATENCY"] = "0"
                c = trex.c
                c.start(ports=rb.PORTS, force=True)
                time.sleep(rb.WARMUP)
                c.clear_pgid_stats(clear_flow_stats=True, clear_latency_stats=True)
                time.sleep(rb.LAT_MEASURE)
                stats = c.get_pgid_stats([1])
                lat = rb.bench.latency_sample(c, pg_id=1) or {}
                hist, _ = rb.bench.corrected_histogram(stats, 1)
                c.stop(ports=rb.PORTS)
                time.sleep(rb.DRAIN)
                row = {"variant": vname, "moderation": mode, "pps": args.fwd_pps}
                row.update({k: lat.get(k, "") for k in keys})
                out.append(row)
                hists[f"{vname}/{mode}"] = {str(k): int(v_) for k, v_ in hist.items()}
                log(f"   moderation {mode}: p50 {lat.get('lat_p50', '?')} p99 {lat.get('lat_p99', '?')} us")
            lc.coalesce_apply("default", coal_holder[0])
        except Exception as e:
            log(f"   ERROR {vname}: {e!r}")
            lc.coalesce_apply("default", coal_holder[0])
        finally:
            v.stop(snap_holder[0])
        with open(os.path.join(args.out, "fwdlat.csv"), "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(out[0]) if out else ["variant"])
            w.writeheader()
            w.writerows(out)
        with open(os.path.join(args.out, "fwdlat_hist.json"), "w") as f:
            json.dump(hists, f, indent=1)
    return 0



def main():
    rb.restore_on_signals()
    ap = argparse.ArgumentParser()
    ap.add_argument("--frame", type=int, default=1200)
    ap.add_argument("--fanouts", type=int, nargs="+", default=[2, 4, 8, 16, 32, 64])
    ap.add_argument("--variants", nargs="+", default=["fc", "sfu-hi", "sfu-ra"])
    ap.add_argument("--out", required=True)
    ap.add_argument("--lat-only", action="store_true",
                    help="no NDR search: the probe's latency at the common load and at "
                         "--lat-frac of the NDR found in --ndr-from")
    ap.add_argument("--ndr-from", nargs="*", default=[],
                    help="directories with an earlier summary.csv (the NDR per variant and N)")
    ap.add_argument("--lat-frac", type=float, default=0.5)
    ap.add_argument("--fwd-lat", action="store_true",
                    help="forwarding latency of a two-party call (the paper's Figure 15): "
                         "TRex's latency signature on the media stream itself, N = 1, "
                         "--fwd-pps packets/s, interrupt moderation default and off")
    ap.add_argument("--fwd-pps", type=int, default=1000)
    args = ap.parse_args()

    os.makedirs(args.out, exist_ok=True)
    os.environ["ETH"] = rb.ETH
    rb.bench.check_nic(rb.ETH, need_inline=any(build_of(v) in ("-inline", "-gather")
                                                 for v in args.variants))
    rb.wait_for_free_testbed()
    snap = rb.nicstate.snapshot(rb.ETH)
    snap_holder[0] = snap
    rb.nicstate.save(os.path.join(args.out, "nic_before.json"), snap)
    trex = SfuTrex()
    meta = {"started": time.strftime("%F %T"), "args": vars(args),
            **rb.provenance(snap, trex)}
    with open(os.path.join(args.out, "meta.json"), "w") as f:
        json.dump(meta, f, indent=1)
    rb.bench.set_governor("performance")
    added = []
    rows_f = open(os.path.join(args.out, "windows.csv"), "a", newline="")
    rows_w = csv.DictWriter(rows_f, fieldnames=["n_eff"] + rb.ROW_KEYS, extrasaction="ignore")
    if rows_f.tell() == 0:
        rows_w.writeheader()

    def emit(row):
        rows_w.writerow({**rb.cur, **row})
        rows_f.flush()

    summary = []
    try:
        ports = [SFU_PORT, rb.PROBE_PORT] if args.lat_only else [SFU_PORT]
        added = rb.nicstate.steer(rb.ETH, snap, rb.REP_CPU, ports)
        if args.fwd_lat:
            coal_holder[0] = lc.coalesce_snapshot()
        if args.lat_only:
            SfuVariant.route_probe = False
            probe_route(True)
        # Gate: sfuctl has never been attached to the NIC before tonight.
        passed = []
        for vname in args.variants:
            n_f = sum(KEEP[t] for t in targets(vname, 4)) if vname not in FC_OBJS else 4.0
            rb.cur.clear()
            rb.cur.update(frame=args.frame, n=4, variant=vname, rep=0, n_eff=n_f)
            v = SfuVariant(vname, 4, os.path.join(args.out, "conf", f"gate-{vname}"))
            try:
                v.start()
                calibrate(trex, args.frame, n_f, not is_ra(vname))
                if vname == MS:
                    # check_sfu_frames would reject it by design: mediasoup
                    # rewrites SSRC and sequence, sends from a port per transport
                    # and fills the UDP checksum. The fan-out count is the gate.
                    log(f"  gate {vname}: fan-out OK; wire check not applicable")
                    passed.append(vname)
                    continue
                wok, wdetail = wire_check_sfu(trex, vname, 4, args.frame)
                log(f"  gate {vname}: wire {'OK' if wok else 'FAIL'}: {wdetail}")
                if not wok:
                    raise RuntimeError("wire check")
                log(f"  gate {vname}: OK")
                passed.append(vname)
            except Exception as e:
                log(f"  gate {vname}: FAIL {e!r}")
            finally:
                v.stop(snap)
        failed = [v for v in args.variants if v not in passed]
        if not passed:
            log("GATE FAILED for every variant: not running the SFU sweep")
            return 2
        if failed:
            log(f"GATE FAILED for {failed}: measuring only {passed}")
        args.variants = passed
        if args.lat_only:
            return run_latency(args, trex, emit)
        if args.fwd_lat:
            return run_fwd_latency(args, trex)
        for n in args.fanouts:
            for vname in args.variants:
                rb.wait_for_free_testbed()
                n_eff = sum(KEEP[t] for t in targets(vname, n)) if vname not in FC_OBJS else float(n)
                rb.cur.clear()
                rb.cur.update(frame=args.frame, n=n, variant=vname, rep=0, n_eff=n_eff)
                log(f"== N {n} {vname} (expected {n_eff:.3f} frames per packet)")
                v = SfuVariant(vname, n, os.path.join(args.out, "conf", f"{vname}-{n}"))
                try:
                    v.start()
                    n_eff = calibrate(trex, args.frame, n_eff, not is_ra(vname))
                    rb.cur["n_eff"] = n_eff
                    ndr, capped = rb.find_ndr(trex, args.frame, n_eff,
                                              20e3 if vname == MS else 500e3, emit)
                    conf = []
                    for rep in range(1, rb.CONFIRM_REPS + 1 if ndr > 0 else 1):
                        rb.cur["rep"] = rep
                        trex.load(args.frame, ndr)
                        row = trex.window(n_eff, rb.MEASURE)
                        row.update(phase="confirm", offered_pps=ndr,
                                   ok=int(row["delivery"] >= rb.NDR_DELIVERED))
                        emit(row)
                        conf.append(row)
                    rb.cur["rep"] = 1
                    trex.load(args.frame, COMMON_IN_PPS)
                    row = trex.window(n_eff, rb.LAT_MEASURE)
                    row.update(phase="common", offered_pps=COMMON_IN_PPS,
                               ok=int(row["delivery"] >= rb.NDR_DELIVERED))
                    emit(row)
                    s = {"frame": args.frame, "n": n, "variant": vname, "n_eff": n_eff,
                         "ndr_pps": ndr, "ndr_capped": int(capped),
                         "ndr_frames_pps": ndr * n_eff,
                         "confirm_ok": sum(r["ok"] for r in conf),
                         "common_cpu_rep": row["cpu_rep"], "common_ok": row["ok"],
                         "common_fanout": row["fanout"]}
                    summary.append(s)
                    log(f"   NDR {ndr/1e3:.1f} kpps in = {ndr*n_eff/1e6:.3f} Mfps out, "
                        f"confirm {s['confirm_ok']}/{len(conf)}; at {COMMON_IN_PPS/1e3:.0f} kpps "
                        f"fanout {row['fanout']:.3f} cpu {row['cpu_rep']*100:.1f}%")
                    with open(os.path.join(args.out, "summary.csv"), "w", newline="") as f:
                        w = csv.DictWriter(f, fieldnames=list(summary[0]))
                        w.writeheader()
                        w.writerows(summary)
                except Exception as e:
                    log(f"   ERROR at N {n} {vname}: {e!r}")
                finally:
                    v.stop(snap)
        return 0
    finally:
        rows_f.close()
        try:
            trex.c.stop(ports=rb.PORTS)
            trex.c.release(ports=rb.PORTS)
            trex.c.disconnect()
        except Exception:
            pass
        if args.lat_only:
            probe_route(False)
        if coal_holder[0]:
            lc.coalesce_apply("default", coal_holder[0])
        problems = rb.nicstate.restore(rb.ETH, snap, added)
        rb.bench.set_governor(snap["governor"])
        log("NIC restored" + ("" if not problems else " WITH PROBLEMS: " + "; ".join(problems)))
        log("done")


if __name__ == "__main__":
    sys.exit(main())
