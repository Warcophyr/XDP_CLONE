#!/usr/bin/env python3
"""Functional smoke test of V1 (tc-clone-dscp) and V3 (devmap-dscp) on a veth
pair between two network namespaces -- no NIC, no TRex.

V2 cannot run here: XDP_CLONE_TX is implemented only in the patched mlx5
driver, veth treats it as an unknown action. V2's logic is covered offline by
test_run; on the wire, by benchmark/check_dscp.py.

    spirit_gen: gen0  <--veth-->  dut0 :spirit_dut   (app under test on dut0)

K UDP packets go out of gen0; the app bounces them, marked, out of dut0; a
capture on gen0 counts the frames per DSCP, and checks the IPv4 checksum and
that the copies are byte-identical to what was sent apart from tos/check.

    sudo python3 veth_smoke.py            # every variant and mask
    sudo python3 veth_smoke.py --keep     # leave the namespaces up
"""

import argparse
import collections
import os
import subprocess as sp
import sys
import tempfile
import time

from scapy.all import IP, UDP, Ether, Raw, rdpcap

HERE = os.path.dirname(os.path.abspath(__file__))
APPS = os.path.join(HERE, "..", "apps")
NS_GEN, NS_DUT = "spirit_gen", "spirit_dut"
GEN_IF, DUT_IF = "gen0", "dut0"
DST_IP, SRC_IP = "48.0.0.1", "16.0.0.1"
K = 200

DEVMAP = os.path.join(APPS, "devmap-dscp", "devmap_dscp")
VARIANTS = {
    "v1-tc": [os.path.join(APPS, "tc-clone-dscp", "tc_clone_dscp")],
    "v3-devmap": [DEVMAP],
}
# Not run by default (--variants): they show why V3 needs the rotating egress
# program. per-slot native marks every copy with the lowest path (one bulk
# queue per device, first frame's egress program); generic mode marks every
# copy with the last path (skb clones share the data).
LIMITS = {
    "v3-perslot-native": [DEVMAP, "--per-slot"],
    "v3-perslot-generic": [DEVMAP, "--per-slot", "--skb"],
    "v3-rotate-generic": [DEVMAP, "--skb"],
}
# Native XDP_TX out of a veth does not reach the peer in this setup (the
# frames show up as rx_queue_0_xdp_tx / xdp_tx_errors and never in the
# capture), for any XDP program, stock ones included -- a veth matter, mlx5
# does XDP_TX in hardware. Single-path masks are pure XDP_TX in the XDP
# variants, so they are skipped there.
XDP_TX_ONLY = {0x01, 0x00}

# mask -> expected DSCP values, one frame each per packet sent
CASES = {
    0x1F: [1, 2, 3, 4, 5],
    0x15: [1, 3, 5],
    0x06: [2, 3],
    0x01: [1],
    0x00: [0],  # off: unmarked
}


def sh(cmd, check=True, **kw):
    return sp.run(cmd, shell=True, check=check, text=True, capture_output=True, **kw)


def ns(name, cmd, **kw):
    return sh(f"ip netns exec {name} {cmd}", **kw)


def setup():
    teardown()
    sh(f"ip netns add {NS_GEN}")
    sh(f"ip netns add {NS_DUT}")
    sh(f"ip link add {GEN_IF} netns {NS_GEN} type veth peer name {DUT_IF} netns {NS_DUT}")
    for n, i in ((NS_GEN, GEN_IF), (NS_DUT, DUT_IF)):
        ns(n, f"ip link set {i} up")
        # veth hands XDP frames to the peer through NAPI, which GRO turns on
        ns(n, f"ethtool -K {i} gro on", check=False)
    time.sleep(0.5)


def teardown():
    for n in (NS_GEN, NS_DUT):
        sh(f"ip netns del {n}", check=False)


def dut_mac():
    out = ns(NS_DUT, f"cat /sys/class/net/{DUT_IF}/address").stdout.strip()
    return out


def start_app(cmd, mask):
    full = ["ip", "netns", "exec", NS_DUT] + cmd + [DUT_IF, "--mask", hex(mask)]
    p = sp.Popen(full, stdout=sp.PIPE, stderr=sp.STDOUT, text=True)
    deadline = time.time() + 10
    while time.time() < deadline:
        line = p.stdout.readline()
        if not line:
            break
        if "bpf program attached" in line.lower():
            return p, line.strip()
    p.kill()
    out = p.stdout.read() if p.stdout else ""
    raise RuntimeError(f"app did not attach: {' '.join(full)}\n{out}")


def stop_app(p):
    p.terminate()
    try:
        p.wait(timeout=5)
    except sp.TimeoutExpired:
        p.kill()


def send(mac):
    code = (
        "from scapy.all import *;"
        f"p=Ether(dst='{mac}')/IP(src='{SRC_IP}',dst='{DST_IP}',tos=1,id=7)/"
        f"UDP(sport=1025,dport=9000)/Raw(bytes(range(256))*4);"
        f"sendp([p]*{K},iface='{GEN_IF}',verbose=0,inter=0.0005)"
    )
    ns(NS_GEN, f'python3 -c "{code}"')
    return bytes(
        Ether(dst=mac) / IP(src=SRC_IP, dst=DST_IP, tos=1, id=7)
        / UDP(sport=1025, dport=9000) / Raw(bytes(range(256)) * 4)
    )


def normalised(frame):
    """IP header and payload with tos and checksum zeroed (the only fields
    marked). Ethernet is left out: the reference frame is built here, where
    scapy fills in a source MAC that is not gen0's."""
    b = bytearray(frame[14:])
    b[1] = 0
    b[10:12] = b"\0\0"
    return bytes(b)


def capture_case(cmd, mask, mac, pcap):
    tcpd = sp.Popen(
        ["ip", "netns", "exec", NS_GEN, "tcpdump", "-i", GEN_IF, "-Q", "in",
         "-w", pcap, "-U", "udp"],
        stdout=sp.DEVNULL, stderr=sp.DEVNULL,
    )
    time.sleep(1.0)
    app, banner = start_app(cmd, mask)
    try:
        sent = send(mac)
        time.sleep(1.0)
    finally:
        stop_app(app)
        tcpd.terminate()
        tcpd.wait()
    return banner, sent


def check_case(name, cmd, mask, expect, mac, tmp):
    pcap = os.path.join(tmp, f"{name}-{mask:02x}.pcap")
    banner, sent = capture_case(cmd, mask, mac, pcap)
    pkts = rdpcap(pcap) if os.path.getsize(pcap) > 24 else []
    per_dscp = collections.Counter()
    bad_csum = mismatched = 0
    ref = normalised(sent)
    for p in pkts:
        if IP not in p or p[IP].dst != DST_IP:
            continue
        per_dscp[p[IP].tos >> 2] += 1
        raw = bytes(p)
        chk = IP(raw[14:34])
        orig = chk.chksum
        del chk.chksum
        if IP(bytes(chk)).chksum != orig:
            bad_csum += 1
        if (p[IP].tos & 3) != 1 or normalised(raw) != ref:
            mismatched += 1

    want = {d: K for d in expect}
    ok = dict(per_dscp) == want and bad_csum == 0 and mismatched == 0
    status = "PASS" if ok else "FAIL"
    print(f"  [{status}] mask 0x{mask:02x}: per-DSCP {dict(sorted(per_dscp.items()))} "
          f"(want {want}), bad csum {bad_csum}, other bytes changed {mismatched}")
    if not ok:
        print(f"         {banner}")
    return ok


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--variants", default=",".join(VARIANTS),
                    help=f"any of {', '.join(list(VARIANTS) + list(LIMITS))}")
    ap.add_argument("--keep", action="store_true")
    args = ap.parse_args()
    if os.geteuid() != 0:
        sys.exit("run as root")

    setup()
    mac = dut_mac()
    failed = []
    try:
        with tempfile.TemporaryDirectory() as tmp:
            os.chmod(tmp, 0o777)
            table = {**VARIANTS, **LIMITS}
            for name in args.variants.split(","):
                print(f"{name}:")
                for mask, expect in CASES.items():
                    if name != "v1-tc" and mask in XDP_TX_ONLY:
                        print(f"  [SKIP] mask 0x{mask:02x}: XDP_TX only, see XDP_TX_ONLY")
                        continue
                    try:
                        if not check_case(name, table[name], mask, expect, mac, tmp):
                            failed.append((name, mask))
                    except Exception as exc:  # noqa: BLE001
                        print(f"  [ERROR] mask 0x{mask:02x}: {exc}")
                        failed.append((name, mask))
    finally:
        if not args.keep:
            teardown()

    print("all passed" if not failed else f"{len(failed)} failed: {failed}")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
