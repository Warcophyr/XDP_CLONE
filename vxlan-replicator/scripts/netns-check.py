#!/usr/bin/env python3
"""Functional check of the two baselines on a veth pair: no NIC, no TRex.

The XDP_CLONE builds are checked by bpf/selftest (BPF_PROG_TEST_RUN). That
cannot cover the TC program, whose copies come out of bpf_clone_redirect(), the
devmap broadcast, whose copies are made and rewritten after the program returns,
or the stock-Linux replicator, which is not a program at all. Here they run for real,
on the same frames trex-vxlan.py sends:

    [host] veth-t  <---->  veth-r [netns vrep-check]  replicator 192.168.101.1

Frames go in on veth-t. The replicator's copies come back out of veth-r, because
every VTEP's next hop is veth-t's MAC, and are captured on veth-t. For each mode
this checks: the number of copies, which VTEPs got one (split horizon included),
the outer header of each (MACs, IP checksum, UDP port, VNI), and that the inner
frame is byte for byte the one sent.

    sudo python3 scripts/netns-check.py            # all three modes
    sudo python3 scripts/netns-check.py --modes tc

A few dozen frames in total, so it is safe to run next to a benchmark.
"""

import argparse
import os
import struct
import subprocess as sp
import sys
import tempfile
import time

from scapy.all import AsyncSniffer, Ether, IP, UDP, Raw, sendp  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
LOADER = os.path.join(ROOT, "bpf", "vrep")
LINUX = os.path.join(HERE, "linux-vxlan.sh")

NS = "vrep-check"
OBJECTS = {"tc": "vrep_tc.bpf.o", "bcast": "vrep_bcast.bpf.o"}
VT, VR = "veth-t", "veth-r"
SELF_IP = "192.168.101.1"
VNI = 100
N_VTEPS = 5
FRAMES = 5


def sh(cmd, check=True):
    r = sp.run(cmd, shell=True, text=True, capture_output=True)
    if check and r.returncode:
        raise RuntimeError(f"{cmd}: {r.stderr.strip()}")
    return r.stdout


def nsx(cmd, check=True):
    return sh(f"ip netns exec {NS} {cmd}", check)


def mac_of(dev, ns=False):
    return (nsx if ns else sh)(f"cat /sys/class/net/{dev}/address").strip()


def setup():
    teardown()
    sh(f"ip netns add {NS}")
    sh(f"ip link add {VT} type veth peer name {VR} netns {NS}")
    sh(f"ip link set {VT} up")
    sh(f"sysctl -qw net.ipv6.conf.{VT}.disable_ipv6=1")
    nsx(f"ip link set lo up")
    nsx(f"ip link set {VR} up")
    nsx(f"ip addr add {SELF_IP}/24 dev {VR}")
    # veth computes no checksums on its own: let the stack do them in software.
    nsx(f"ethtool -K {VR} tx off rx off", check=False)
    sh(f"ethtool -K {VT} tx off rx off", check=False)
    # XDP_REDIRECT out of veth-r lands on veth-t only if veth-t runs NAPI,
    # which GRO turns on without an XDP program of its own.
    sh(f"ethtool -K {VT} gro on", check=False)


def teardown():
    sh(f"ip netns del {NS}", check=False)
    sh(f"ip link del {VT}", check=False)


def vtep(i):
    return f"10.200.0.{i}"


def frame(leaf, t_mac, r_mac, seq):
    vx = struct.pack("!BBBBI", 0x08, 0, 0, 0, VNI << 8)
    inner = (Ether(src="02:00:00:00:00:01", dst="02:00:00:00:99:99")
             / IP(src="172.16.0.1", dst="172.16.0.2") / UDP(sport=1234, dport=5678)
             / Raw(struct.pack("!I", seq) + b"\x42" * 400))
    outer = (Ether(src=t_mac, dst=r_mac) / IP(src=leaf, dst=SELF_IP, ttl=64)
             / UDP(sport=49152, dport=4789, chksum=0) / Raw(vx) / inner)
    return outer, bytes(inner)


def ip_csum_ok(raw_ip):
    s = sum(struct.unpack("!10H", raw_ip[:20]))
    while s >> 16:
        s = (s & 0xFFFF) + (s >> 16)
    return s == 0xFFFF


def run_mode(mode, t_mac, r_mac):
    """Returns a list of failure strings for @mode."""
    fails = []
    if mode in OBJECTS:
        # Leaf on its own flood list: split horizon has to drop it.
        leaf, listed = vtep(3), [vtep(i) for i in range(1, N_VTEPS + 1)]
    else:
        # The stock bridge does not know which VTEP the frame came from, so the
        # leaf is kept off the list (as trex-vxlan.py does for every mode).
        leaf, listed = "10.200.1.1", [vtep(i) for i in range(1, N_VTEPS + 1)]
    want = sorted(a for a in listed if a != leaf)

    proc = None
    conf = None
    if mode in OBJECTS:
        conf = tempfile.NamedTemporaryFile("w", suffix=".conf", delete=False)
        for a in listed:
            conf.write(f"{VNI} {a} {t_mac}\n")
        conf.close()
        proc = sp.Popen(["ip", "netns", "exec", NS, LOADER, VR, "-o",
                         os.path.join(ROOT, "bpf", OBJECTS[mode]), "-c", conf.name,
                         "-s", SELF_IP], stdout=sp.PIPE, stderr=sp.STDOUT, text=True)
        for line in proc.stdout:
            if line.startswith("ready"):
                break
        else:
            return [f"{mode}: loader did not start"]
    else:
        nsx(f"{LINUX} up {VR} {VNI} 1 {N_VTEPS} {t_mac} {SELF_IP}")
        nsx(f"ip route replace 10.200.1.0/24 dev {VR}")
        # The stock path routes the copies: they need ARP-free next hops.
        time.sleep(0.5)

    sniffer = AsyncSniffer(iface=VT, filter="udp port 4789 and dst net 10.200.0.0/16",
                           store=True)
    sniffer.start()
    time.sleep(0.5)
    inners = {}
    for seq in range(FRAMES):
        pkt, inner = frame(leaf, t_mac, r_mac, seq)
        inners[seq] = inner
        sendp(pkt, iface=VT, verbose=False)
    time.sleep(1.0)
    got = sniffer.stop()

    if proc:
        sp.run(["kill", "-INT", str(proc.pid)])
        out, _ = proc.communicate(timeout=5)
        stats = [l for l in out.splitlines() if l.startswith("frames=")]
        print(f"  [vrep] {stats[0] if stats else 'no stats'}")
        os.unlink(conf.name)
    else:
        nsx(f"{LINUX} down {VR} {VNI} 1 {N_VTEPS}")

    per_seq = {}
    for p in got:
        raw = bytes(p)
        e, ip, udp, vx, inner = raw[:14], raw[14:34], raw[34:42], raw[42:50], raw[50:]
        dst = ".".join(str(b) for b in ip[16:20])
        src = ".".join(str(b) for b in ip[12:16])
        if e[0:6] != bytes.fromhex(t_mac.replace(":", "")):
            fails.append(f"{mode}: copy to {dst} has next hop {e[0:6].hex(':')}")
        if e[6:12] != bytes.fromhex(r_mac.replace(":", "")):
            fails.append(f"{mode}: copy to {dst} has source MAC {e[6:12].hex(':')}")
        if not ip_csum_ok(ip):
            fails.append(f"{mode}: copy to {dst}: bad IP checksum")
        if struct.unpack("!H", udp[2:4])[0] != 4789:
            fails.append(f"{mode}: copy to {dst}: UDP port {struct.unpack('!H', udp[2:4])[0]}")
        if vx[0] != 0x08 or struct.unpack("!I", vx[4:8])[0] >> 8 != VNI:
            fails.append(f"{mode}: copy to {dst}: VXLAN header {vx.hex()}")
        seq = struct.unpack("!I", inner[42:46])[0] if len(inner) >= 46 else -1
        if seq not in inners or inner[:len(inners[seq])] != inners[seq]:
            fails.append(f"{mode}: copy to {dst}: inner frame differs from the one sent")
            continue
        per_seq.setdefault(seq, []).append((dst, src))

    srcs = sorted({s for v in per_seq.values() for _, s in v})
    for seq in range(FRAMES):
        dsts = sorted(d for d, _ in per_seq.get(seq, []))
        if dsts != want:
            fails.append(f"{mode}: frame {seq} went to {dsts}, want {want}")
    print(f"  {len(got)} copies of {FRAMES} frames (want {FRAMES * len(want)}), "
          f"to {sorted({d for v in per_seq.values() for d, _ in v})}, outer source {srcs}")
    return fails


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--modes", default="tc,bcast,linux")
    args = ap.parse_args()
    if os.geteuid():
        sys.exit("run as root")
    if not os.path.exists(LOADER):
        sys.exit("build first: make")

    setup()
    fails = []
    try:
        t_mac, r_mac = mac_of(VT), mac_of(VR, ns=True)
        for mode in args.modes.split(","):
            print(f"{mode}:")
            f = run_mode(mode, t_mac, r_mac)
            fails += f
            print("  " + ("OK" if not f else f"{len(f)} failures"))
    finally:
        teardown()
    for f in fails[:20]:
        print("FAIL:", f)
    print("all good" if not fails else f"{len(fails)} FAILED")
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
