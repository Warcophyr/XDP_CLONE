#!/usr/bin/env python3
"""How many meetings one core carries: the Scallop paper's Figure 18 (maximum
concurrent meetings against participants per meeting), measured on one core
instead of derived from a single stream.

    python3 meetbench.py --out results/day-2026-11-26/meet

A meeting of P participants, all sending (the paper's worst case), is P
streams, each replicated to the other P-1: P(P-1) streams out. Every sender at
290 packets/s, the data-plane rate of one participant in the paper's Table 1.
The question per SFU and per P is the largest number of meetings for which the
core delivers 99.9 % of the copies.

The search is repbench's no-drop search over the input rate, with the number of
senders tied to it: at R packets/s TRex sends from R/290 senders, one SSRC each,
every sender at 290 (profiles/rtp_meet.py). The map holds every meeting the
search can reach, and only the senders the rate calls for are active. Meetings
= input rate at the NDR / (P x 290), from the rate TRex measured having sent.

What this adds to sfubench.py's single-stream NDR, which fig19 of the paper
figures divides by N(N+1) x 290: thousands of streams in the map and their
rewriters in the LRU, each stream's packets spread out instead of back to back.

Variants: the SFU with every receiver at full rate (sfu-hi: mediasoup does no
L1T3 dropping, so this is its counterpart) in its four builds, from
scallop/bpf/big/ (the same instructions, a 32768-entry stream map), and
mediasoup on one core (scallop/mediasoup/sfu.js, SFU_MEETINGS). After each
search, the replicating core's busy share at 10, 25, 50 and 75 % of the meetings
found: CPU against meetings hosted.

TRex runs the stream on one core (CORE_MASK_SINGLE), so that every sender's
sequence stays in order; where that core cannot send the rate, tx_pps falls
short of the offer and the point is flagged trex_short.
"""
import argparse
import csv
import json
import math
import os
import sys
import time

import repbench as rb
import sfubench as sb
from repbench import log, run, STLProfile

PROFILE = os.path.join(rb.HERE, "profiles/rtp_meet.py")
BIG = {k: v.replace("/scallop/bpf/", "/scallop/bpf/big/") for k, v in sb.SFU_OBJS.items()}
SSRC_BASE = 0x11223344
PPS_PER_SENDER = 290          # Scallop Table 1: one participant's data plane
MAX_STREAMS = 32768           # scallop/bpf/big: SFU_MAX_STREAMS
CPU_FRACS = (0.10, 0.25, 0.50, 0.75)
# mediasoup holds this many times the meetings its single-stream NDR predicts:
# enough for the search's doubling to overshoot without running out of
# producers, which would read as a loss below its real limit.
MS_HEADROOM = 4
# mediasoup's RTCP (a sender report per consumer and a receiver report per
# producer, about once a second each) reaches TRex's port like the copies and
# would count as delivered: with thousands of consumers that is 1-2 % of the
# frames, more than the 0.1 % the no-drop criterion allows. Dropped on the way
# out of maestrale for the mediasoup runs only (RTP's second byte is marker |
# payload type, and mediasoup's dynamic types are >= 96: never 200-207, RTCP's
# packet types).
NFT_TABLE = "meetbench"


def addr(g):
    """Participant g's address: 200 IPs (permanent neighbours on maestrale for
    mediasoup, which sends through the kernel) times ports."""
    return rb.receiver_ip(g % 200), 40000 + g // 200


def single_stream_frames(variant, n):
    """Frames/s out at the single-stream NDR (sfubench, 25-11), log-interpolated
    in N; only a starting point for the search and mediasoup's map size."""
    base = {"sfu-hi-inline": "sfu-hi-gather"}.get(variant, variant)
    pts = {}
    for d in ("sfu", "sfu-part2", "sfu-ms"):
        p = os.path.join(rb.HERE, "results/day-2026-11-25", d, "summary.csv")
        if os.path.exists(p):
            for r in csv.DictReader(open(p)):
                if r["variant"] == base:
                    pts[int(r["n"])] = float(r["ndr_frames_pps"])
    if not pts:
        return 1e6
    ns = sorted(pts)
    if n <= ns[0]:
        return pts[ns[0]]
    if n >= ns[-1]:
        return pts[ns[-1]]
    lo = max(x for x in ns if x <= n)
    hi = min(x for x in ns if x >= n)
    if lo == hi:
        return pts[lo]
    t = (math.log(n) - math.log(lo)) / (math.log(hi) - math.log(lo))
    return pts[lo] * (pts[hi] / pts[lo]) ** t


class MeetTrex(rb.Trex):
    core_mask = None
    max_senders = 1

    def load(self, frame, load_pps, probe_pps=0):
        senders = max(1, min(self.max_senders, round(load_pps / PPS_PER_SENDER)))
        os.environ.update({
            "REPBENCH_FRAME": str(frame), "REPBENCH_LOAD_PPS": str(int(load_pps)),
            "REPBENCH_DUT_MAC": rb.DUT_MAC, "REPBENCH_FANOUT_IP": rb.FANOUT_IP,
            "REPBENCH_FANOUT_PORT": str(sb.SFU_PORT), "REPBENCH_SSRC": str(SSRC_BASE),
            "REPBENCH_SENDERS": str(senders)})
        streams = STLProfile.load_py(PROFILE, direction=0, port_id=0).get_streams()
        self.c.reset(ports=rb.PORTS)
        self.c.add_streams(streams, ports=rb.PORTS)
        self.probe = False
        self.senders = senders


class MeetVariant(rb.Variant):
    """K meetings of P participants: participant g = m*P + j sends SSRC_BASE + g
    and receives every other stream of meeting m."""

    def __init__(self, name, p, k, workdir):
        super().__init__(name, p - 1, workdir)
        self.p, self.k = p, k

    def start(self):
        os.makedirs(self.workdir, exist_ok=True)
        p, k = self.p, self.k
        if self.name == sb.MS:
            parts, prods = [], []
            for m in range(k):
                for j in range(p):
                    g = m * p + j
                    prods.append(SSRC_BASE + g)
                    ip, port = addr(g)
                    parts.append({"addr": f"{ip}:{port}",
                                  "consume": [SSRC_BASE + m * p + q for q in range(p) if q != j]})
            conf = os.path.join(self.workdir, "meetings.json")
            with open(conf, "w") as f:
                json.dump({"producers": prods, "participants": parts}, f)
            run(f"sudo nft add table ip {NFT_TABLE}")
            run(f"sudo nft 'add chain ip {NFT_TABLE} out {{ type filter hook output priority 0; }}'")
            run(f"sudo nft add rule ip {NFT_TABLE} out ip saddr {rb.FANOUT_IP} meta l4proto udp "
                f"@th,72,8 200-207 counter drop")
            self.nft = True
            run(f"sudo ip route replace {rb.RCV_PREFIX}.0.0/16 dev {rb.ETH}")
            for i in range(min(200, k * p)):
                ip = rb.receiver_ip(i)
                run(f"sudo ip neigh replace {ip} lladdr {rb.TREX_MAC} dev {rb.ETH} nud permanent")
                self.neighs.append(ip)
            cmd = (f"env SFU_LISTEN={rb.FANOUT_IP} SFU_PORT={sb.SFU_PORT} SFU_MEETINGS={conf} "
                   f"taskset -c {rb.SOCK_CPU} node {sb.MS_JS}")
            proc = rb.bench.launch_program(cmd, "", ready_timeout=600)
            if proc is None:
                raise RuntimeError(f"failed to start: {cmd}")
            self.procs.append(proc)
            return
        conf = os.path.join(self.workdir, "streams.conf")
        with open(conf, "w") as f:
            for m in range(k):
                for j in range(p):
                    f.write(f"stream 20.0.0.1 1234 {SSRC_BASE + m * p + j:#x}\n")
                    for q in range(p):
                        if q != j:
                            ip, port = addr(m * p + q)
                            f.write(f"rcv {ip} {port} {rb.TREX_MAC} nosvc\n")
        proc = rb.bench.launch_program(
            f"sudo {sb.SFUCTL} {rb.ETH} -o {BIG[sb.build_of(self.name)]} -c {conf} "
            f"-s {rb.FANOUT_IP}:{sb.SFU_PORT} -d 12", "", ready_timeout=120)
        if proc is None:
            raise RuntimeError(f"sfuctl failed for {self.name}")
        self.procs.append(proc)

    def stop(self, snap):
        super().stop(snap)
        if getattr(self, "nft", False):
            out = run(f"sudo nft list table ip {NFT_TABLE}", check=False).stdout
            dropped = [l.strip() for l in out.splitlines() if "counter" in l]
            log(f"   RTCP dropped on the way out: {dropped[0] if dropped else '?'}")
            run(f"sudo nft delete table ip {NFT_TABLE}", check=False)
            self.nft = False


def meetings_cfg(vname, p):
    if vname != sb.MS:
        return MAX_STREAMS // p
    est = single_stream_frames(vname, p - 1) / (p * (p - 1) * PPS_PER_SENDER)
    return max(1, math.ceil(MS_HEADROOM * est))


def gate(trex_sfu, variants, snap, out):
    """sfubench's gate on the objects this bench loads: one stream, N=4, the
    fan-out at 10 kpps and the frames on the wire (receivers, headers, payload,
    sequence). sfu-hi-inline has not been through it before."""
    passed = []
    saved = dict(sb.SFU_OBJS)
    sb.SFU_OBJS.update(BIG)
    try:
        for vname in variants:
            rb.cur.clear()
            rb.cur.update(frame=1200, n=4, variant=vname, rep=0, n_eff=4.0)
            v = sb.SfuVariant(vname, 4, os.path.join(out, "conf", f"gate-{vname}"))
            try:
                v.start()
                sb.calibrate(trex_sfu, 1200, 4.0, True)
                if vname != sb.MS:
                    ok, detail = sb.wire_check_sfu(trex_sfu, vname, 4, 1200)
                    log(f"  gate {vname}: wire {'OK' if ok else 'FAIL'}: {detail}")
                    if not ok:
                        raise RuntimeError("wire check")
                log(f"  gate {vname}: OK")
                passed.append(vname)
            except Exception as e:
                log(f"  gate {vname}: FAIL {e!r}")
            finally:
                v.stop(snap)
    finally:
        sb.SFU_OBJS.clear()
        sb.SFU_OBJS.update(saved)
    return passed


def main():
    rb.restore_on_signals()
    ap = argparse.ArgumentParser()
    ap.add_argument("--participants", type=int, nargs="+", default=[2, 3, 5, 10, 20, 30, 40, 66])
    ap.add_argument("--variants", nargs="+",
                    default=["sfu-hi-gather", "sfu-hi-inline", "sfu-hi", "sfu-hi-bcast", "ms"])
    ap.add_argument("--out", required=True)
    ap.add_argument("--no-gate", action="store_true")
    ap.add_argument("--no-cpu", action="store_true")
    args = ap.parse_args()
    frame = 1200
    if max(args.participants) - 1 > 65:
        sys.exit("at most 65 receivers per stream: the original and 64 copies")

    os.makedirs(args.out, exist_ok=True)
    os.environ["ETH"] = rb.ETH
    rb.bench.check_nic(rb.ETH, need_inline=True)
    rb.wait_for_free_testbed()
    snap = rb.nicstate.snapshot(rb.ETH)
    rb.nicstate.save(os.path.join(args.out, "nic_before.json"), snap)
    trex = MeetTrex()
    trex.core_mask = trex.c.CORE_MASK_SINGLE
    trex_sfu = sb.SfuTrex.__new__(sb.SfuTrex)    # the gate's single-stream profile,
    trex_sfu.c, trex_sfu.version = trex.c, trex.version   # on the same connection
    meta = {"started": time.strftime("%F %T"), "args": vars(args), "objects": BIG,
            "pps_per_sender": PPS_PER_SENDER, "max_streams": MAX_STREAMS,
            **rb.provenance(snap, trex)}
    with open(os.path.join(args.out, "meta.json"), "w") as f:
        json.dump(meta, f, indent=1)
    rb.bench.set_governor("performance")
    added = []
    rows_f = open(os.path.join(args.out, "windows.csv"), "a", newline="")
    keys = ["p", "meetings_cfg", "senders"] + rb.ROW_KEYS
    rows_w = csv.DictWriter(rows_f, fieldnames=keys, extrasaction="ignore")
    if rows_f.tell() == 0:
        rows_w.writeheader()

    def emit(row):
        rows_w.writerow({**rb.cur, "senders": getattr(trex, "senders", ""), **row})
        rows_f.flush()

    summary, cpu_rows = [], []
    rx_cap0 = rb.RX_CAP_PPS
    try:
        added = rb.nicstate.steer(rb.ETH, snap, rb.REP_CPU, [sb.SFU_PORT])
        variants = args.variants if args.no_gate else gate(trex_sfu, args.variants, snap, args.out)
        if not variants:
            log("GATE FAILED for every variant")
            return 2
        for p in args.participants:
            n = p - 1
            for vname in variants:
                rb.wait_for_free_testbed()
                k = meetings_cfg(vname, p)
                trex.max_senders = k * p
                # find_ndr's ceiling: the link, and the senders the map holds.
                rb.RX_CAP_PPS = min(rx_cap0, k * p * PPS_PER_SENDER * n)
                est = single_stream_frames(vname, n) / (p * n * PPS_PER_SENDER)
                rb.cur.clear()
                rb.cur.update(frame=frame, n=n, p=p, variant=vname, rep=0, meetings_cfg=k)
                log(f"== P {p} {vname}: {k} meetings in the map ({k * p} streams), "
                    f"single-stream estimate {est:.1f} meetings")
                v = MeetVariant(vname, p, k, os.path.join(args.out, "conf", f"{vname}-{p}"))
                t0 = time.time()
                try:
                    v.start()
                    log(f"   up in {time.time() - t0:.0f} s")
                    start = max(PPS_PER_SENDER, 0.5 * est * p * PPS_PER_SENDER)
                    # 10 kpps in is 290 kframes/s out at P=30, more than mediasoup
                    # forwards (26-11: P 30, 40, 66 failed here on loss, not on a
                    # wrong fan-out); calibrate below the search's starting point.
                    sb.calibrate(trex, frame, float(n), True, pps=min(10_000, start))
                    ndr, capped = rb.find_ndr(trex, frame, float(n), start, emit)
                    conf = []
                    for rep in range(1, rb.CONFIRM_REPS + 1 if ndr > 0 else 1):
                        rb.cur["rep"] = rep
                        trex.load(frame, ndr)
                        row = trex.window(n, rb.MEASURE)
                        row.update(phase="confirm", offered_pps=ndr,
                                   ok=int(row["delivery"] >= rb.NDR_DELIVERED))
                        emit(row)
                        conf.append(row)
                    tx = sorted(r["tx_pps"] for r in conf)[len(conf) // 2] if conf else 0.0
                    s = {"p": p, "n": n, "variant": vname, "meetings_cfg": k,
                         "ndr_in_pps": ndr, "tx_in_pps": tx, "capped": int(capped),
                         "trex_short": int(bool(conf) and tx < 0.97 * ndr),
                         "meetings": tx / (p * PPS_PER_SENDER),
                         "frames_out_pps": tx * n,
                         "estimate_single_stream": est,
                         "confirm_ok": sum(r["ok"] for r in conf),
                         "cpu_rep_at_ndr": sorted(r["cpu_rep"] for r in conf)[len(conf) // 2] if conf else "",
                         "cpu_sock_at_ndr": sorted(r["cpu_sock"] for r in conf)[len(conf) // 2] if conf else "",
                         "elapsed_s": round(time.time() - t0)}
                    summary.append(s)
                    log(f"   NDR {ndr/1e3:.1f} kpps in (sent {tx/1e3:.1f}) = {s['meetings']:.1f} meetings, "
                        f"{tx * n / 1e6:.3f} Mfps out, confirm {s['confirm_ok']}/{len(conf)}"
                        f"{', TRex short' if s['trex_short'] else ''}{', at the cap' if capped else ''}")
                    if not args.no_cpu and ndr > 0:
                        for frac in CPU_FRACS:
                            rb.cur["rep"] = 1
                            trex.load(frame, frac * ndr)
                            row = trex.window(n, rb.MEASURE)
                            row.update(phase=f"cpu{int(frac * 100)}", offered_pps=frac * ndr,
                                       ok=int(row["delivery"] >= rb.NDR_DELIVERED))
                            emit(row)
                            cpu_rows.append({"p": p, "variant": vname, "frac": frac,
                                             "meetings": row["tx_pps"] / (p * PPS_PER_SENDER),
                                             "delivery": row["delivery"], "cpu_rep": row["cpu_rep"],
                                             "cpu_sock": row["cpu_sock"]})
                        for r in conf:
                            cpu_rows.append({"p": p, "variant": vname, "frac": 1.0,
                                             "meetings": r["tx_pps"] / (p * PPS_PER_SENDER),
                                             "delivery": r["delivery"], "cpu_rep": r["cpu_rep"],
                                             "cpu_sock": r["cpu_sock"]})
                    for name, rows in (("summary.csv", summary), ("cpu.csv", cpu_rows)):
                        if rows:
                            with open(os.path.join(args.out, name), "w", newline="") as f:
                                w = csv.DictWriter(f, fieldnames=list(rows[0]))
                                w.writeheader()
                                w.writerows(rows)
                except Exception as e:
                    log(f"   ERROR at P {p} {vname}: {e!r}")
                finally:
                    v.stop(snap)
                    rb.RX_CAP_PPS = rx_cap0
        return 0
    finally:
        rows_f.close()
        try:
            trex.c.stop(ports=rb.PORTS)
            trex.c.release(ports=rb.PORTS)
            trex.c.disconnect()
        except Exception:
            pass
        run(f"sudo nft delete table ip {NFT_TABLE} 2>/dev/null", check=False)
        problems = rb.nicstate.restore(rb.ETH, snap, added)
        rb.bench.set_governor(snap["governor"])
        log("NIC restored" + ("" if not problems else " WITH PROBLEMS: " + "; ".join(problems)))
        log("done")


if __name__ == "__main__":
    sys.exit(main())
