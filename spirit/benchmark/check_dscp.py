#!/usr/bin/env python3
"""Correctness of the SPIRIT variants on the wire (idea.md section 6).

Runs on the DUT, like the microbenchmark scripts, and drives TRex the same
way. For each variant and case: start the app, put TRex's port in service mode
and capture what comes back, send K sequence-numbered packets of one flow at a
low rate, then check from the capture that

  * every packet came back with exactly the DSCP set its mask asks for
    (grouped by the sequence number, not just counted in total);
  * every IPv4 checksum is valid and the ECN bits survived;
  * apart from tos and the IP checksum, every copy is byte-identical to the
    first one of its packet;
  * the app's own stats map agrees with what was captured.

tcpdump cannot do this: TRex owns its port through DPDK, and XDP_TX skips the
DUT's taps.

V2 marks every copy absolutely, so its output is the same whether the driver
copies a clone's page before or after the original was marked. The
copy-semantics case (V2 only) runs it with --no-copy-mark to see which one the
loaded mlx5 module does: copies carrying DSCP 1 mean after (the en_rx.c
source says so), DSCP 0 -- the generator's tos -- mean before. It is a report,
not a pass/fail.

The dynamic case changes dup_policy[dst] with bpftool while traffic runs
(0x03 -> 0x07 -> 0x00 -> 0x1f): every packet must match one of those masks and
none may go missing. Not for V3, which only honours its default mask.

    export ETH=enp52s0f1np1
    sudo ethtool --set-priv-flags $ETH rx_striding_rq off
    sudo ethtool --set-priv-flags $ETH xdp_tx_mpwqe off
    python3 check_dscp.py                    # every variant, every case
    python3 check_dscp.py --variants v2-xdp-clone --count 5000 --keep-pcaps
"""

import argparse
import collections
import ipaddress
import json
import os
import subprocess as sp
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
SPIRIT_DIR = os.path.dirname(HERE)
MICRO = os.path.abspath(os.path.join(SPIRIT_DIR, "..", "microbenchmark"))
TREX_CLIENT = os.environ.get(
    "TREX_CLIENT", "/trex/v3.08/automation/trex_control_plane/interactive")
sys.path.insert(0, MICRO)
try:
    import trex.stl.api  # noqa: F401
except ImportError:
    sys.path.append(TREX_CLIENT)

import bench_common as bench  # noqa: E402
# TRex first: it puts its own scapy on the path, and both must use that one.
from trex.stl.api import STLClient, STLProfile  # noqa: E402
from scapy.all import IP, rdpcap  # noqa: E402

TREX_SERVER = "100.78.72.16"
PORTS = [0]
PROFILE = os.path.join(HERE, "profiles", "spirit_check.py")
DST = "48.0.0.1"
SEQ_OFFSET = 14 + 20 + 8
RESULTS = os.path.join(HERE, "results", "check")


def app_cmd(directory, binary):
    return ["sudo", os.path.join(SPIRIT_DIR, "apps", directory, binary)]


# variant -> (command, name of its main BPF program, as bpftool shows it)
VARIANTS = {
    "v1-tc": (app_cmd("tc-clone-dscp", "tc_clone_dscp"), "tc_clone_dscp"),
    "v2-xdp-clone": (app_cmd("xdp-clone-dscp", "xdp_clone_dscp"), "xdp_clone_dscp"),
    "v3-devmap": (app_cmd("devmap-dscp", "devmap_dscp"), "devmap_dscp"),
}


def paths_of(mask):
    """DSCP set a packet must produce under @mask (off -> unmarked, DSCP 0)."""
    if mask in (0x00, 0xFF):
        return frozenset({0})
    return frozenset(b + 1 for b in range(8) if (mask >> b) & 1)


# name -> (app --mask, dup_policy entry for DST or None)
STATIC_CASES = {
    "mask-0x1f": (0x1F, None),
    "holes-0x15": (0x15, None),
    "no-path1-0x06": (0x06, None),
    "n0-0x01": (0x01, None),
    "off-0x00": (0x00, None),
    "policy-entry-0x15": (0x03, 0x15),  # hash hit overrides the default
}
DYNAMIC_MASKS = [0x03, 0x07, 0x00, 0x1F]


# ---------------------------------------------------------------------------
# DUT side
# ---------------------------------------------------------------------------
def bpftool(*args):
    out = sp.run(["sudo", "bpftool", "-j", *args], check=True, text=True,
                 capture_output=True).stdout
    return json.loads(out) if out.strip() else None


def app_maps(prog_name):
    """{map name: id} of the most recently loaded program called @prog_name.
    Going through the program's own map_ids means a same-named map of some
    other program (stats is a common name) is never picked."""
    progs = [p for p in bpftool("prog", "show") if p.get("name") == prog_name]
    if not progs:
        raise RuntimeError(f"program {prog_name} not loaded")
    ids = set(max(progs, key=lambda p: p["id"]).get("map_ids", []))
    return {m["name"]: m["id"] for m in bpftool("map", "show") if m["id"] in ids}


def set_policy(mid, dst, mask):
    key = ipaddress.IPv4Address(dst).packed
    sp.run(["sudo", "bpftool", "map", "update", "id", str(mid),
            "key", "hex", *[f"{b:02x}" for b in key],
            "value", "hex", f"{mask:02x}"], check=True, capture_output=True)


def read_stats(mid):
    totals = collections.Counter()
    for entry in bpftool("map", "dump", "id", str(mid)):
        key = entry.get("key")
        slot = key if isinstance(key, int) else int.from_bytes(
            bytes(int(b, 16) for b in key), "little")
        for v in entry.get("values", []):
            val = v.get("value")
            totals[slot] += val if isinstance(val, int) else int.from_bytes(
                bytes(int(b, 16) for b in val), "little")
    return totals


def launch(cmd, mask, extra=()):
    iface = os.environ["ETH"]
    base = " ".join(cmd + [iface, "--mask", hex(mask), *extra])
    # launch_program appends the copy count; with --mask given it is unused
    # for the mask, but must still be a valid count.
    return bench.launch_program(base, 0)


# ---------------------------------------------------------------------------
# TRex side
# ---------------------------------------------------------------------------
def connect():
    c = STLClient(server=TREX_SERVER)
    c.connect()
    c.acquire(ports=PORTS, force=True)
    c.reset(ports=PORTS)
    c.set_service_mode(ports=PORTS, enabled=True)
    return c


def run_burst(client, count, pps, size, pcap, during=None):
    client.reset(ports=PORTS)
    client.set_service_mode(ports=PORTS, enabled=True)
    profile = STLProfile.load_py(PROFILE, count=count, pps=pps, size=size, dst=DST)
    client.add_streams(profile.get_streams(), ports=PORTS)
    cap = client.start_capture(rx_ports=PORTS, limit=count * 9 + 100,
                               bpf_filter="udp")
    client.start(ports=PORTS)
    if during:
        during()
    client.wait_on_traffic(ports=PORTS)
    time.sleep(1.0)  # copies still in flight
    client.stop_capture(cap["id"], output=pcap)


# ---------------------------------------------------------------------------
# Analysis
# ---------------------------------------------------------------------------
def analyse(pcap, count):
    per_seq = collections.defaultdict(list)
    bad_csum = bad_ecn = mismatched = foreign = 0
    for p in rdpcap(pcap):
        if IP not in p or p[IP].dst != DST:
            foreign += 1
            continue
        raw = bytes(p)
        seq = int.from_bytes(raw[SEQ_OFFSET:SEQ_OFFSET + 4], "big")
        ip = IP(raw[14:34])
        want = ip.chksum
        del ip.chksum
        if IP(bytes(ip)).chksum != want:
            bad_csum += 1
        if p[IP].tos & 0x3 != 0x1:
            bad_ecn += 1
        norm = bytearray(raw)
        norm[15] = 0
        norm[24:26] = b"\0\0"
        per_seq[seq].append((p[IP].tos >> 2, bytes(norm)))

    for frames in per_seq.values():
        first = frames[0][1]
        mismatched += sum(1 for _, b in frames if b != first)
    return {
        "per_seq": {s: collections.Counter(d for d, _ in f) for s, f in per_seq.items()},
        "missing": count - len(per_seq),
        "bad_csum": bad_csum,
        "bad_ecn": bad_ecn,
        "mismatched": mismatched,
        "foreign": foreign,
    }


def verdict_static(res, mask_effective, count):
    want = paths_of(mask_effective)
    wrong = sum(1 for c in res["per_seq"].values()
                if set(c) != want or any(v != 1 for v in c.values()))
    per_dscp = collections.Counter()
    for c in res["per_seq"].values():
        per_dscp.update(c)
    ok = (res["missing"] == 0 and wrong == 0 and res["bad_csum"] == 0
          and res["bad_ecn"] == 0 and res["mismatched"] == 0)
    detail = (f"per-DSCP {dict(sorted(per_dscp.items()))} want {sorted(want)} x {count}; "
              f"missing {res['missing']}, wrong-set {wrong}, bad csum {res['bad_csum']}, "
              f"bad ECN {res['bad_ecn']}, other bytes changed {res['mismatched']}")
    return ok, detail, per_dscp


def verdict_dynamic(res):
    allowed = {paths_of(m) for m in DYNAMIC_MASKS}
    seen = collections.Counter()
    mixed = 0
    for c in res["per_seq"].values():
        s = frozenset(c)
        if s in allowed and all(v == 1 for v in c.values()):
            seen[s] += 1
        else:
            mixed += 1
    phases = sum(1 for a in allowed if seen[a])
    # A packet in flight across an update can see two masks (the copy re-reads
    # the policy); allow one per change, nothing else.
    ok = (res["missing"] == 0 and phases == len(allowed)
          and mixed <= len(DYNAMIC_MASKS) - 1 and res["bad_csum"] == 0)
    detail = (f"phases seen {phases}/{len(allowed)}, packets per mask "
              f"{ {tuple(sorted(k)): v for k, v in seen.items()} }, straddling {mixed}, "
              f"missing {res['missing']}, bad csum {res['bad_csum']}")
    return ok, detail


# ---------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--variants", default=",".join(VARIANTS))
    ap.add_argument("--cases", default=",".join(
        list(STATIC_CASES) + ["dynamic", "copy-semantics"]))
    ap.add_argument("--count", type=int, default=1000)
    ap.add_argument("--pps", type=float, default=1000)
    ap.add_argument("--size", type=int, default=1514)
    ap.add_argument("--keep-pcaps", action="store_true")
    args = ap.parse_args()

    if "ETH" not in os.environ:
        sys.exit("ETH is not set; export ETH=<ifname>")
    bench.check_nic()
    os.makedirs(RESULTS, exist_ok=True)

    client = connect()
    failed = []
    try:
        for vname in args.variants.split(","):
            cmd, prog_name = VARIANTS[vname]
            print(f"\n== {vname} ==")
            for case in args.cases.split(","):
                if case == "dynamic" and vname == "v3-devmap":
                    print("  [SKIP] dynamic: V3 only honours its default mask")
                    continue
                if case == "policy-entry-0x15" and vname == "v3-devmap":
                    print("  [SKIP] policy-entry: V3 only honours its default mask")
                    continue
                if case == "copy-semantics" and vname != "v2-xdp-clone":
                    continue
                pcap = os.path.join(RESULTS, f"{vname}-{case}.pcap")
                if case == "copy-semantics":
                    app_mask, entry = 0x1F, None
                else:
                    app_mask, entry = STATIC_CASES.get(case, (DYNAMIC_MASKS[0], None))
                extra = ("--no-copy-mark",) if case == "copy-semantics" else ()
                proc = launch(cmd, app_mask, extra)
                if proc is None:
                    failed.append((vname, case))
                    continue
                try:
                    time.sleep(0.5)
                    maps = app_maps(prog_name)
                    pol, stats = maps["dup_policy"], maps["stats"]
                    if case == "copy-semantics":
                        run_burst(client, args.count, args.pps, args.size, pcap)
                        res = analyse(pcap, args.count)
                        copies = collections.Counter()
                        for c in res["per_seq"].values():
                            c = c.copy()
                            c[1] -= 1  # the original, marked with path 1
                            copies.update(+c)
                        verdict = ("AFTER the verdict (copies carry the original's DSCP 1)"
                                   if set(copies) == {1} else
                                   "BEFORE the verdict (copies carry the generator's tos)"
                                   if set(copies) == {0} else "unclear")
                        print(f"  [INFO] copy-semantics: copies by DSCP {dict(copies)} "
                              f"-> driver copies the page {verdict}")
                        os.remove(pcap) if not args.keep_pcaps else None
                        continue
                    if case == "dynamic":
                        count = max(args.count, int(args.pps * 4))
                        step = count / args.pps / len(DYNAMIC_MASKS)
                        set_policy(pol, DST, DYNAMIC_MASKS[0])

                        def flip():
                            for m in DYNAMIC_MASKS[1:]:
                                time.sleep(step)
                                set_policy(pol, DST, m)

                        t = threading.Thread(target=flip)
                        run_burst(client, count, args.pps, args.size, pcap,
                                  during=t.start)
                        t.join()
                        ok, detail = verdict_dynamic(analyse(pcap, count))
                    else:
                        if entry is not None:
                            set_policy(pol, DST, entry)
                        run_burst(client, args.count, args.pps, args.size, pcap)
                        res = analyse(pcap, args.count)
                        eff = entry if entry is not None else app_mask
                        ok, detail, per_dscp = verdict_static(res, eff, args.count)
                        counters = read_stats(stats)
                        if eff not in (0x00, 0xFF):
                            prog = {d: counters.get(d, 0) for d in paths_of(eff)}
                            if prog != {d: per_dscp.get(d, 0) for d in paths_of(eff)}:
                                ok = False
                                detail += f"; stats map {prog} != capture"
                    print(f"  [{'PASS' if ok else 'FAIL'}] {case}: {detail}")
                    if not ok:
                        failed.append((vname, case))
                    elif not args.keep_pcaps:
                        os.remove(pcap)
                finally:
                    bench.stop_program(proc)
    finally:
        client.set_service_mode(ports=PORTS, enabled=False)
        client.release(ports=PORTS)
        client.disconnect()

    print("\nall passed" if not failed else f"\n{len(failed)} failed: {failed}")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
