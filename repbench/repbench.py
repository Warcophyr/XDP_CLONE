#!/usr/bin/env python3
"""Replicator bench: one packet in, N frames out, measured with TRex.

The node under test is the one Flexicast's FastClick router and Jasper's proxy
VMs stand for: it receives one datagram addressed to it and sends N, differing
only in the Ethernet/IP/UDP header. Three variants, on maestrale:

  base   the kernel's way: flexicast/bpf/fcrep only routes, the datagram goes
         up to repbench/sockproxy (recvmmsg, one sendmmsg to all N)
  tc     fcrep routes, the TC ingress hook clones (flexicast/bpf/fc_tc)
  xdp    fcrep replicates with XDP_CLONE_TX, a page per copy
         (flexicast/bpf/fc_replicator.bpf.o)

The inline build is left out of this campaign on purpose.

TRex on grecale sends one flow to 192.168.101.1:4433 and gets the N frames back
on the same port (every receiver's MAC is TRex's); a small probe to 4.3.2.1 is
only routed back, on the same queue and core as the load (nicstate.py), and
carries the latency histogram. Latency is read through
bench_common.latency_sample(), the conext-branch copy (a119111) whose
corrected_histogram() rebuilds TRex's broken sub-10-us bucket.

Delivery is counted on the TRex *port* counters minus the probe's, as the
conext no-drop-throughput.py does, not on the load's pg_id: TRex's flow stats
recognise a packet by its IP ID, which the XDP and TC copies keep and the
socket baseline's fresh datagrams do not -- every baseline window would read as
total loss.

    python3 repbench.py --gate --out results/gate
    python3 repbench.py --out results/run1      # defaults: 466 1300 B, N 1..64, base tc xdp
"""
import argparse
import csv
import glob
import hashlib
import json
import os
import re
import signal
import subprocess as sp
import sys
import threading
import time

sys.path.append("/trex/v3.08/automation/trex_control_plane/interactive")
from trex.stl.api import STLClient, STLProfile  # noqa: E402

import bench_common as bench  # noqa: E402  verbatim conext a119111
import nicstate  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
ETH = os.environ.get("ETH", "enp52s0f1np1")
FCREP = os.path.join(ROOT, "flexicast/bpf/fcrep")
OBJ_XDP = os.path.join(ROOT, "flexicast/bpf/fc_replicator.bpf.o")
OBJ_TC = os.path.join(ROOT, "flexicast/bpf/fc_tc.bpf.o")
# The other XDP builds of the same replicator (flexicast/bpf/fc_replicator.bpf.c):
# the shared-page path with the header inline in the WQE or by gather (both need
# the clone driver, the gather one at mellanox-clone-xdp 132296b or later, and
# xdp_tx_mpwqe off), and the stock kernel's BPF_F_BROADCAST, which needs no
# patched driver at all.
XDP_OBJS = {
    "xdp": OBJ_XDP,
    "xdp-inline": os.path.join(ROOT, "flexicast/bpf/fc_replicator_inline.bpf.o"),
    "xdp-gather": os.path.join(ROOT, "flexicast/bpf/fc_replicator_gather.bpf.o"),
    "xdp-bcast": os.path.join(ROOT, "flexicast/bpf/fc_replicator_bcast.bpf.o"),
}
NEEDS_CLONE_DRIVER = ("xdp", "xdp-inline", "xdp-gather")
NEEDS_NO_MPWQE = ("xdp-inline", "xdp-gather")
SOCKPROXY = os.path.join(HERE, "sockproxy/sockproxy")
# FastClick, the paper's replicator, as a baseline: stock elements standing in
# for their private FlexiCast element (flexicast/scripts/fastclick-conf.sh says
# how). It runs on the DPDK mlx5 PMD, i.e. on the distribution driver with
# mlx5_ib, never on the clone build; and it busy-polls, so its CPU columns
# mean nothing -- the cores it holds are what it costs.
CLICK = os.path.join(ROOT, "flexicast/build/fastclick/bin/click")
FC_CONF = os.path.join(ROOT, "flexicast/scripts/fastclick-conf.sh")
DUT_PCI = os.environ.get("DUT_PCI", "0000:34:00.1")
# name -> (replication groups, DPDK lcores). fastclick1 replicates on the
# receiving thread, one core like the XDP point; fastclick follows the paper's
# structure, a Pipeliner per group on a core of its own (4 + the receiving one).
FASTCLICK = {"fastclick1": (0, "8"), "fastclick": (4, "8-12")}
PROFILE = os.path.join(HERE, "profiles/repbench.py")
OUR_KO = os.path.join(ROOT, "mellanox-clone-xdp/mellanox-out-of-tree-clone/mlx5/core/mlx5_core.ko")
MARCO_KO = "/home/marco/conext/XDP_CLONE/mellanox-clone-xdp/mellanox-out-of-tree-clone/mlx5/core/mlx5_core.ko"

TREX_SERVER = os.environ.get("TREX_SERVER", "100.78.72.16")
PORTS = [0]
FANOUT_IP = "192.168.101.1"
FANOUT_PORT = 4433
PROBE_IP = "4.3.2.1"
PROBE_PORT = 8902
RCV_PREFIX = "10.200"            # receiver i is 10.200.<i/250>.<i%250+1>
TREX_MAC = "00:00:00:00:00:01"   # TRex takes every frame on its port
DUT_MAC = "58:a2:e1:d0:69:cf"

REP_CPU = 5    # queue 0's interrupt, alone on an idle physical core
SOCK_CPU = 6   # the socket baseline's thread, on another one

WARMUP = 2.0
MEASURE = 4.0
LAT_MEASURE = 10.0
DRAIN = 1.0
NDR_DELIVERED = 0.999        # 99.9 % of the N frames (conext no-drop uses 99 %)
NDR_REL_STEP = 0.03          # stop the search when high/low is within 3 %
CONFIRM_REPS = 3
LAT_REPS = 3
COMMON_LOAD_FPS = 200_000    # frames/s on the wire for the common-load latency
PROBE_PPS = 1000
RX_CAP_PPS = 30e6            # the microbenchmark's TRex receive ceiling

COLLEAGUE_RE = r"core-sweep\.py|python3 (lat|no-drop-throughput|throughput|cycles|run_tests)\.py|scripts/(run|sweep)\.sh"


def log(msg):
    print(time.strftime("%H:%M:%S"), msg, flush=True)


def run(cmd, check=True):
    return sp.run(cmd, shell=True, check=check, capture_output=True, text=True)


def attached():
    """What is on the port: (xdp?, ingress filters text)."""
    xdp = " id " in run(f"sudo bpftool net show dev {ETH}", check=False).stdout.split("tc:")[0]
    filt = run(f"sudo tc filter show dev {ETH} ingress", check=False).stdout.strip()
    return xdp, filt


def wait_for_free_testbed():
    """Do not force-acquire over a colleague's live run."""
    waited = False
    while True:
        busy = run(f"pgrep -u cizzo -f '{COLLEAGUE_RE}'", check=False).returncode == 0
        xdp, filt = attached()
        if not busy and not xdp and not filt:
            if waited:
                log("testbed free again, resuming")
            return
        if not waited:
            log(f"testbed busy (colleague={busy} xdp={xdp} tc={bool(filt)}), waiting")
            waited = True
        time.sleep(60)


# ---------------------------------------------------------------- variants --
def receiver_ip(i):
    return f"{RCV_PREFIX}.{i // 250}.{i % 250 + 1}"


def write_confs(n, workdir):
    os.makedirs(workdir, exist_ok=True)
    rcv = os.path.join(workdir, "receivers.conf")
    hosts = os.path.join(workdir, "hosts.conf")
    with open(rcv, "w") as f:
        for i in range(n):
            f.write(f"{receiver_ip(i)} {TREX_MAC}\n")
    with open(hosts, "w") as f:
        f.write(f"{PROBE_IP} {TREX_MAC}\n")
    return rcv, hosts


class Variant:
    """The processes and kernel state of one variant at one N."""

    def __init__(self, name, n, workdir):
        self.name, self.n, self.workdir = name, n, workdir
        self.procs = []
        self.neighs = []

    def _launch(self, cmd):
        p = bench.launch_program(cmd, "")
        if p is None:
            raise RuntimeError(f"failed to start: {cmd}")
        self.procs.append(p)

    def _launch_click(self, cmd, timeout=90):
        """FastClick prints FASTCLICK READY (a Script element) once its port is up."""
        log(f"  {cmd}")
        p = sp.Popen(cmd, shell=True, stdout=sp.PIPE, stderr=sp.STDOUT, text=True, bufsize=1)
        tail, ready = [], threading.Event()

        def read():
            for line in p.stdout:
                tail.append(line.rstrip())
                del tail[:-30]
                if "FASTCLICK READY" in line:
                    ready.set()
        threading.Thread(target=read, daemon=True).start()
        if not ready.wait(timeout):
            bench.stop_program(p)
            raise RuntimeError("FastClick not ready:\n  " + "\n  ".join(tail))
        self.procs.append(p)

    def start(self):
        rcv, hosts = write_confs(self.n, self.workdir)
        if self.name in FASTCLICK:
            groups, lcores = FASTCLICK[self.name]
            conf = os.path.join(self.workdir, "replicator.click")
            with open(f"/sys/class/net/{ETH}/address") as f:
                mac = f.read().strip()
            run(f"env SELF_MAC={mac} PCI={DUT_PCI} NGROUPS={groups} FANOUT_IP={FANOUT_IP} "
                f"FC_PORT={FANOUT_PORT} bash {FC_CONF} {rcv} {hosts} > {conf}")
            # LD_LIBRARY_PATH out: maestrale's login environment points it at
            # another project's DPDK 20.11 (~/dpdk_patched).
            self._launch_click(f"sudo env -u LD_LIBRARY_PATH {CLICK} --dpdk -l {lcores} "
                               f"-a {DUT_PCI} -- {conf}")
            return
        base = (f"sudo {FCREP} xdp {ETH} -o {OBJ_XDP} -r {rcv} -x {hosts} "
                f"-f {FANOUT_IP} -p {FANOUT_PORT}")
        if self.name in XDP_OBJS:
            self._launch(f"sudo {FCREP} xdp {ETH} -o {XDP_OBJS[self.name]} -r {rcv} -x {hosts} "
                         f"-f {FANOUT_IP} -p {FANOUT_PORT} -R")
        elif self.name == "tc":
            self._launch(base)
            self._launch(f"sudo {FCREP} tc {ETH} ingress -o {OBJ_TC} -r {rcv} "
                         f"-f {FANOUT_IP} -p {FANOUT_PORT}")
        elif self.name == "base":
            self._launch(base)
            # The kernel must reach every receiver without ARP: they do not
            # exist, TRex takes the frames whatever their address.
            run(f"sudo ip route replace {RCV_PREFIX}.0.0/16 dev {ETH}")
            for i in range(self.n):
                ip = receiver_ip(i)
                run(f"sudo ip neigh replace {ip} lladdr {TREX_MAC} dev {ETH} nud permanent")
                self.neighs.append(ip)
            self._launch(f"taskset -c {SOCK_CPU} {SOCKPROXY} -c {rcv} -a {FANOUT_IP} "
                         f"-p {FANOUT_PORT} -t 1")
        else:
            raise ValueError(self.name)

    def stop(self, snap):
        for p in reversed(self.procs):
            bench.stop_program(p)
        self.procs = []
        for ip in self.neighs:
            run(f"sudo ip neigh del {ip} dev {ETH}", check=False)
        if self.neighs:
            run(f"sudo ip route del {RCV_PREFIX}.0.0/16 dev {ETH}", check=False)
        self.neighs = []
        # Nothing of ours may survive into the next variant: a stray TC filter
        # would double-clone without anything complaining. Only what was not
        # there before we started is ours to remove.
        xdp, filt = attached()
        if xdp and not snap["xdp_attached"]:
            log("  leftover XDP program, detaching")
            run(f"sudo ip link set {ETH} xdp off", check=False)
        if filt and not snap["ingress_filters"]:
            log("  leftover TC ingress filter, deleting")
            run(f"sudo tc filter del dev {ETH} ingress", check=False)


# ------------------------------------------------------------- measuring --
# Memory guard. The clone driver's copy path leaked a page for every copy not
# transmitted (dropped, passed up, aborted): an SFU bench whose copies drop for
# rate-adapted receivers took maestrale from 111 GB free to 1.4 GB in minutes
# on 24-11-2026, and the gate -- which checks the fan-out, not memory -- let it
# through. Every window now refuses to start once the kernel memory no
# /proc/meminfo category accounts for -- what a driver takes from the page
# allocator directly, page-pool pages included, which is where the leaked pages
# went -- has grown more than MEM_GUARD_GB past its first reading, or once
# MemAvailable is below MEM_FLOOR_GB in absolute terms. Not MemAvailable for
# the growth: on 25-11-2026 it moved by several GB with the editor processes
# on this machine and nothing leaking. The margin covers what an attach takes
# while it lasts: ~400 MB of XDP send queues, and on the shared-page gather path
# at N=16 1.5 GB more, which tripped a 1.5 GB margin on 25-11-2026 and came back
# at the detach (no leak). The leak this is for took 110 GB in 40 s.
MEM_GUARD_GB = 4.0
MEM_FLOOR_GB = 8.0
_unacc_start = None


def _meminfo():
    with open("/proc/meminfo") as f:
        return {p[0].rstrip(":"): int(p[1]) for p in (line.split() for line in f)}


def mem_available_gb():
    return _meminfo().get("MemAvailable", float("nan")) / 1024 / 1024


def unaccounted_gb():
    m = _meminfo()
    taken = sum(m.get(k, 0) for k in ("MemFree", "Buffers", "Cached", "SwapCached", "AnonPages",
                                       "Slab", "KernelStack", "PageTables", "Percpu", "VmallocUsed"))
    return (m["MemTotal"] - taken) / 1024 / 1024


def mem_guard_check():
    global _unacc_start
    avail, unacc = mem_available_gb(), unaccounted_gb()
    if _unacc_start is None:
        _unacc_start = unacc
    if avail < MEM_FLOOR_GB or unacc - _unacc_start > MEM_GUARD_GB:
        raise SystemExit(f"memory guard: unaccounted kernel memory {unacc:.2f} GB (was "
                         f"{_unacc_start:.2f} GB at the first window), MemAvailable {avail:.1f} GB: "
                         f"stopping before the machine runs out")


USER_HZ = os.sysconf("SC_CLK_TCK")


def cpu_times():
    """Per-cpu (idle jiffies, wall-clock seconds) at one instant."""
    t = {}
    now = time.monotonic()
    with open("/proc/stat") as f:
        for line in f:
            if line.startswith("cpu") and line[3].isdigit():
                p = line.split()
                vals = list(map(int, p[1:]))
                t[int(p[0][3:])] = (vals[3] + vals[4], now)
    return t


def cpu_busy(before, after):
    """Busy fraction per cpu: 1 - idle / wall-clock.

    Not (total - idle) / total from the same file: this kernel has no
    CONFIG_IRQ_TIME_ACCOUNTING and idles tickless, so time spent in a hardirq
    and the softirq after it while the cpu was otherwise idle lands in none of
    /proc/stat's columns. The sum of the columns then shrinks with it, and a
    core doing TC's clones at 844 kpps read as 11 % busy. The idle column comes
    from the nohz idle clock, which stops at irq entry, so it is right; the
    complement over wall-clock time is what the cpu actually spent working.
    """
    busy = {}
    for c in after:
        wall = (after[c][1] - before[c][1]) * USER_HZ
        idle = after[c][0] - before[c][0]
        busy[c] = min(1.0, max(0.0, 1.0 - idle / wall)) if wall > 0 else 0.0
    return busy


# tx_xdp_* is the redirect SQ (ndo_xdp_xmit): where BPF_F_BROADCAST's copies go.
NIC_KEYS = ("rx_xdp_tx_full", "rx_xdp_drop", "rx_xdp_tx_xmit", "rx_packets",
            "tx_packets", "rx_out_of_buffer", "tx_queue_dropped", "rx_xdp_redirect",
            "tx_xdp_xmit", "tx_xdp_full", "tx_xdp_err")


def nic_counters():
    c = {}
    for line in run(f"ethtool -S {ETH}", check=False).stdout.splitlines():
        k, _, v = line.strip().partition(":")
        if k in NIC_KEYS:
            try:
                c[k] = int(v)
            except ValueError:
                pass
    return c


def _csum16(b):
    if len(b) % 2:
        b += b"\0"
    s = sum(int.from_bytes(b[i:i + 2], "big") for i in range(0, len(b), 2))
    while s >> 16:
        s = (s & 0xffff) + (s >> 16)
    return s


def wire_check(trex, n, frame=466, groups=4, pps=20):
    """What the copies look like on the wire, not just how many there are.

    TRex counts every frame on its port whatever its header (every receiver has
    TRex's MAC), so a fan-out of N passes a gate even when every copy goes to the
    first receiver, or when the driver ignores the descriptor of the inline and
    gather builds and sends the original header -- neither is loud. Here TRex
    captures `groups` packets' worth of frames at a low rate and each group of N
    consecutive frames must hold exactly the N receivers, every frame with valid
    IP and UDP checksums (the UDP one in full), the generator's source address
    and ports, both MACs right and the payload as sent.
    Returns (ok, detail).
    """
    c = trex.c
    trex.load(frame, pps, 0)
    cap = c.start_capture(rx_ports=PORTS, limit=groups * n, mode="fixed",
                          bpf_filter=f"udp and dst port {FANOUT_PORT}")
    c.start(ports=PORTS, force=True)
    time.sleep(groups / pps + 1.0)
    c.stop(ports=PORTS)
    time.sleep(0.5)
    pkts = []
    c.stop_capture(cap["id"], output=pkts)
    pkts.sort(key=lambda p: p["index"])
    return check_groups([p["binary"] for p in pkts], n, frame, groups)


def check_groups(frames, n, frame, groups):
    """wire_check's verdict on captured frames, in capture order."""
    if len(frames) < groups * n:
        return False, f"captured {len(frames)} frames, expected {groups * n}"
    want = {receiver_ip(i) for i in range(n)}
    dut = bytes.fromhex(DUT_MAC.replace(":", ""))
    trex_mac = bytes.fromhex(TREX_MAC.replace(":", ""))
    for g in range(groups):
        seen = set()
        for k in range(n):
            b = frames[g * n + k]
            where = f"group {g} frame {k}"
            if len(b) < frame - 4 or b[12:14] != b"\x08\x00":
                return False, f"{where}: not an IPv4 frame of {frame} B ({len(b)} B)"
            ip, udp = b[14:34], b[34:42]
            if b[0:6] != trex_mac or b[6:12] != dut:
                return False, f"{where}: MACs {b[0:6].hex()} <- {b[6:12].hex()}"
            if ip[0] != 0x45 or _csum16(ip) != 0xffff:
                return False, f"{where}: IP header or checksum"
            src, dst = ".".join(map(str, ip[12:16])), ".".join(map(str, ip[16:20]))
            if src != "20.0.0.1":
                return False, f"{where}: source {src}"
            sport, dport, ulen, ucs = (int.from_bytes(udp[i:i + 2], "big") for i in (0, 2, 4, 6))
            if (sport, dport) != (1234, FANOUT_PORT):
                return False, f"{where}: ports {sport}->{dport}"
            body = b[34:34 + ulen]
            if ucs:
                pseudo = ip[12:20] + b"\0\x11" + ulen.to_bytes(2, "big")
                if _csum16(pseudo + body) != 0xffff:
                    return False, f"{where}: UDP checksum {ucs:#06x} to {dst}"
            if any(body[8:]):
                return False, f"{where}: payload changed"
            seen.add(dst)
        if seen != want:
            return False, (f"group {g}: {len(seen)} distinct receivers of {n}, "
                           f"missing {sorted(want - seen)[:3]}, extra {sorted(seen - want)[:3]}")
    return True, f"{groups} x {n} frames, headers and checksums right"


def port_counters(client):
    s = client.get_stats(ports=PORTS)
    p = s.get(PORTS[0], s.get(str(PORTS[0])))
    return float(p["opackets"]), float(p["ipackets"])


class Trex:
    def __init__(self):
        self.c = STLClient(server=TREX_SERVER)
        self.c.connect()
        self.c.acquire(ports=PORTS, force=True)
        self.c.reset(ports=PORTS)
        try:
            self.version = self.c.get_server_version()
        except Exception:
            self.version = None

    def load(self, frame, load_pps, probe_pps):
        os.environ.update({
            "REPBENCH_FRAME": str(frame), "REPBENCH_LOAD_PPS": str(int(load_pps)),
            "REPBENCH_PROBE_PPS": str(int(probe_pps)), "REPBENCH_DUT_MAC": DUT_MAC,
            "REPBENCH_FANOUT_IP": FANOUT_IP, "REPBENCH_FANOUT_PORT": str(FANOUT_PORT),
            "REPBENCH_PROBE_IP": PROBE_IP})
        streams = STLProfile.load_py(PROFILE, direction=0, port_id=0).get_streams()
        self.c.reset(ports=PORTS)
        self.c.add_streams(streams, ports=PORTS)
        self.probe = probe_pps > 0

    def window(self, n, measure):
        """Run, measure one window, stop, drain, read. Returns a dict."""
        c = self.c
        mem_guard_check()
        # core_mask: None is TRex's default (the stream split over every core);
        # meetbench.py pins one core, so each sender's sequence stays in order.
        c.start(ports=PORTS, force=True, core_mask=getattr(self, "core_mask", None))
        time.sleep(WARMUP)
        c.clear_pgid_stats(clear_flow_stats=True, clear_latency_stats=True)
        tx0, rx0 = port_counters(c)
        nic0, cpu0, t0 = nic_counters(), cpu_times(), time.time()
        time.sleep(measure)
        lat = bench.latency_sample(c, pg_id=1) if self.probe else None
        cpu1, t1 = cpu_times(), time.time()
        c.stop(ports=PORTS)
        time.sleep(DRAIN)
        tx1, rx1 = port_counters(c)
        nic1 = nic_counters()
        ptx = prx = 0.0
        if self.probe:
            try:
                ptx, prx = bench.flow_counters(c, 1)
            except RuntimeError:
                pass
        try:
            ltx_pg, lrx_pg = bench.flow_counters(c, 2)
        except RuntimeError:
            ltx_pg, lrx_pg = float("nan"), float("nan")
        # The load is everything on the port minus the probe; tx stops with the
        # window, rx also covers the drain, which is the point.
        tx = (tx1 - tx0) - ptx
        rx = (rx1 - rx0) - prx
        row = {"window_s": t1 - t0, "tx_pkts": tx, "rx_pkts": rx,
               "tx_pps": tx / measure, "rx_pps": rx / measure,
               "delivery": (rx / (tx * n)) if tx > 0 else float("nan"),
               "fanout": (rx / tx) if tx > 0 else float("nan"),
               "probe_tx": ptx, "probe_rx": prx,
               "pg2_tx": ltx_pg, "pg2_rx": lrx_pg}
        busy = cpu_busy(cpu0, cpu1)
        row["cpu_rep"] = busy.get(REP_CPU, float("nan"))
        row["cpu_sock"] = busy.get(SOCK_CPU, float("nan"))
        row["cpu_total_cores"] = sum(busy.values())
        row["cpu_busiest"] = max(busy, key=lambda k: busy[k])
        row["cpu_busiest_pct"] = busy[row["cpu_busiest"]]
        for k in nic1:
            row["nic_" + k] = nic1[k] - nic0.get(k, 0)
        if lat:
            row.update(lat)
        return row


def link_cap_pps(frame, n):
    # 100 Gb/s; 24 bytes of FCS+preamble+IFG on top of the frame; N frames out.
    return 100e9 / ((frame + 24) * 8) / n


def find_ndr(trex, frame, n, start_pps, emit):
    cap = min(RX_CAP_PPS / n, link_cap_pps(frame, n) * 0.98)
    rate = min(start_pps, cap)
    low, high = 0.0, None

    def probe(r):
        trex.load(frame, r, 0)
        row = trex.window(n, MEASURE)
        ok = row["delivery"] >= NDR_DELIVERED
        row.update(phase="search", offered_pps=r, ok=int(ok))
        emit(row)
        log(f"    search {r/1e3:9.1f} kpps -> tx {row['tx_pps']/1e3:9.1f} "
            f"rx {row['rx_pps']/1e3:9.1f} kfps fanout {row['fanout']:.3f}/{n} "
            f"deliv {row['delivery']*100:7.3f}% {'OK' if ok else 'LOSS'} "
            f"rep-cpu {row['cpu_rep']*100:5.1f}%")
        return ok

    if probe(rate):
        low = rate
        while rate < cap:
            nxt = min(rate * 2, cap)
            if probe(nxt):
                low = rate = nxt
            else:
                high = nxt
                break
        if high is None:
            return low, True                 # no loss up to the cap
    else:
        high = rate
        while True:
            nxt = rate / 4
            if nxt < 500:
                return 0.0, False
            if probe(nxt):
                low = nxt
                break
            high = rate = nxt
    while high / low > 1 + NDR_REL_STEP:
        mid = (low + high) / 2
        if probe(mid):
            low = mid
        else:
            high = mid
    return low, False


ROW_KEYS = ["frame", "n", "variant", "phase", "rep", "offered_pps", "ok",
            "tx_pps", "rx_pps", "delivery", "fanout", "cpu_rep", "cpu_sock",
            "cpu_total_cores", "cpu_busiest", "cpu_busiest_pct",
            "lat_min", "lat_avg", "lat_p50", "lat_p90", "lat_p95", "lat_p99",
            "lat_max", "lat_dup", "lat_seq_err", "probe_tx", "probe_rx",
            "pg2_tx", "pg2_rx"] + ["nic_" + k for k in NIC_KEYS] + \
           ["tx_pkts", "rx_pkts", "window_s"]


def provenance(snap, trex):
    h = hashlib.sha256()
    files = sorted(glob.glob(os.path.join(ROOT, "flexicast/bpf/*.[ch]")) +
                   glob.glob(os.path.join(HERE, "sockproxy/*.c")) +
                   glob.glob(os.path.join(HERE, "*.py")) +
                   glob.glob(os.path.join(HERE, "profiles/*.py")) +
                   list(XDP_OBJS.values()) + [OBJ_TC, FCREP, SOCKPROXY])
    for f in files:
        with open(f, "rb") as fh:
            h.update(f.encode() + b"\0" + fh.read())
    loaded = open("/sys/module/mlx5_core/srcversion").read().strip()

    def srcv(ko):
        r = run(f"modinfo -F srcversion {ko}", check=False)
        return r.stdout.strip() if r.returncode == 0 else None

    return {"sources_sha256": h.hexdigest(), "files": [os.path.relpath(f, ROOT) for f in files],
            "kernel": os.uname().release, "driver_loaded": loaded,
            "driver_ours": srcv(OUR_KO), "driver_marco": srcv(MARCO_KO),
            "trex_version": trex.version if trex else None,
            "git_head": run(f"git -C {ROOT} rev-parse HEAD", check=False).stdout.strip()}


def gate(trex, emit, snap, outdir, variants=("base", "tc", "xdp")):
    """One window per variant at 466 B, N=4, 10 kpps: fan-out, probe, cleanup,
    and the copies' headers on the wire. Returns the variants that passed: one
    that fails is left out of the pass rather than taking the others with it."""
    passed = []
    for vname in variants:
        good = False
        cur.update(frame=466, n=4, variant=vname, rep=0)
        v = Variant(vname, 4, os.path.join(outdir, "conf", f"gate-{vname}"))
        try:
            v.start()
            trex.load(466, 10_000, PROBE_PPS)
            row = trex.window(4, 5.0)
            row.update(phase="gate", offered_pps=10_000, ok=0)
            good = (abs(row["fanout"] - 4.0) <= 0.01 and row["probe_rx"] > 0
                    and row.get("lat_p50") is not None)
            if vname != "base":
                # The socket proxy sends datagrams of its own (new source
                # address and port); every other variant rewrites headers.
                wok, wdetail = wire_check(trex, 4)
                log(f"  gate {vname}: wire {'OK' if wok else 'FAIL'}: {wdetail}")
                good &= wok
            row["ok"] = int(good)
            emit(row)
            log(f"  gate {vname}: fanout {row['fanout']:.4f} probe {row['probe_rx']:.0f}/"
                f"{row['probe_tx']:.0f} p50 {row.get('lat_p50')} pg2 {row['pg2_rx']:.0f}/"
                f"{row['pg2_tx']:.0f} -> {'OK' if good else 'FAIL'}")
        except Exception as e:
            log(f"  gate {vname}: ERROR {e!r}")
            good = False
        finally:
            v.stop(snap)
        xdp, filt = attached()
        if (xdp and not snap["xdp_attached"]) or (filt and not snap["ingress_filters"]):
            log(f"  gate {vname}: something still attached after stop -> FAIL")
            good = False
        if good:
            passed.append(vname)
    return passed


cur = {}


def restore_on_signals():
    """Turn SIGINT and SIGTERM into KeyboardInterrupt, so that main()'s finally
    puts the NIC, the governor and TRex back. Started with `&` from a
    non-interactive shell a process inherits SIGINT ignored, and Python then
    leaves it ignored; SIGTERM would kill it outright. On 25-11-2026 a pass had to
    be stopped for a colleague, ignored SIGINT, and was restored by hand."""
    def interrupt(sig, _frame):
        raise KeyboardInterrupt(f"signal {sig}")
    signal.signal(signal.SIGINT, interrupt)
    signal.signal(signal.SIGTERM, interrupt)


def main():
    restore_on_signals()
    ap = argparse.ArgumentParser()
    ap.add_argument("--frames", type=int, nargs="+", default=[466, 1300])
    ap.add_argument("--fanouts", type=int, nargs="+", default=[1, 2, 4, 8, 16, 32, 64])
    ap.add_argument("--variants", nargs="+", default=["base", "tc", "xdp"])
    ap.add_argument("--out", required=True)
    ap.add_argument("--gate", action="store_true", help="only the pre-flight gate")
    ap.add_argument("--no-gate", action="store_true")
    ap.add_argument("--no-latency", action="store_true")
    args = ap.parse_args()

    os.makedirs(args.out, exist_ok=True)
    os.environ["ETH"] = ETH
    bench.check_nic(ETH, need_inline=any(v in NEEDS_NO_MPWQE for v in args.variants))
    wait_for_free_testbed()

    snap = nicstate.snapshot(ETH)
    nicstate.save(os.path.join(args.out, "nic_before.json"), snap)
    trex = Trex()
    meta = {"started": time.strftime("%F %T"), "args": vars(args), "eth": ETH,
            "trex": TREX_SERVER, "ndr_delivered": NDR_DELIVERED,
            "rep_cpu": REP_CPU, "sock_cpu": SOCK_CPU,
            "bench_common": "conext a119111 (verbatim copy)", **provenance(snap, trex)}
    if meta["driver_loaded"] not in (meta["driver_ours"], meta["driver_marco"]):
        drop = [v for v in args.variants if v in NEEDS_CLONE_DRIVER]
        if drop:
            log(f"loaded mlx5_core {meta['driver_loaded']} is neither clone build: dropping {drop}")
            args.variants = [v for v in args.variants if v not in drop]
    with open(os.path.join(args.out, "meta.json"), "w") as f:
        json.dump(meta, f, indent=1)

    bench.set_governor("performance")
    added = []
    rows_f = open(os.path.join(args.out, "windows.csv"), "a", newline="")
    rows_w = csv.DictWriter(rows_f, fieldnames=ROW_KEYS, extrasaction="ignore")
    if rows_f.tell() == 0:
        rows_w.writeheader()

    def emit(row):
        rows_w.writerow({**cur, **row})
        rows_f.flush()

    summary = []
    summary_path = os.path.join(args.out, "summary.csv")
    try:
        if all(v in FASTCLICK for v in args.variants):
            # The port is DPDK's: an ethtool ntuple rule in the kernel's
            # steering tables could pull the flow away from DPDK's queues.
            log("FastClick only: no kernel steering")
        else:
            added = nicstate.steer(ETH, snap, REP_CPU, [FANOUT_PORT, PROBE_PORT])
            log(f"steered udp/{FANOUT_PORT},{PROBE_PORT} -> queue 0 on cpu {REP_CPU} (rules {added})")
        if not args.no_gate:
            dm0 = len(run("sudo dmesg", check=False).stdout.splitlines())
            passed = gate(trex, emit, snap, args.out, args.variants)
            # The driver says so when it drops an inline or gather descriptor
            # (xdp_tx_mpwqe on, or an SQ without a header ring); the frame still
            # goes out with the original header, so this is the only trace.
            news = run("sudo dmesg", check=False).stdout.splitlines()[dm0:]
            bad = [l for l in news if re.search(r"descriptor ignored|gather", l, re.I)]
            if bad:
                log("  gate: driver complained:\n    " + "\n    ".join(bad[:5]))
                # Only the stamping builds hand the driver a descriptor.
                passed = [v for v in passed if v not in NEEDS_NO_MPWQE]
            failed = [v for v in args.variants if v not in passed]
            if not passed:
                log("GATE FAILED for every variant: not running the sweep")
                return 2
            if failed:
                log(f"GATE FAILED for {failed}: measuring only {passed}")
            else:
                log("gate passed")
            args.variants = passed
        if args.gate:
            return 0
        for frame in args.frames:
            for n in args.fanouts:
                for vname in args.variants:
                    wait_for_free_testbed()
                    cur.clear()
                    cur.update(frame=frame, n=n, variant=vname, rep=0)
                    log(f"== frame {frame} N {n} variant {vname}")
                    v = Variant(vname, n, os.path.join(args.out, "conf", f"{vname}-{n}"))
                    try:
                        v.start()
                        # The first probe of the search; the new modes (xdp-gather,
                        # xdp-bcast, xdp-inline) start where xdp does -- the table
                        # had only the first three, and they died on a KeyError.
                        start = {"base": 50e3, "tc": 250e3}.get(vname, 500e3)
                        ndr, capped = find_ndr(trex, frame, n, start, emit)
                        conf = []
                        for rep in range(1, CONFIRM_REPS + 1 if ndr > 0 else 1):
                            cur["rep"] = rep
                            trex.load(frame, ndr, 0)
                            row = trex.window(n, MEASURE)
                            row.update(phase="confirm", offered_pps=ndr,
                                       ok=int(row["delivery"] >= NDR_DELIVERED))
                            emit(row)
                            conf.append(row)
                        cur["rep"] = 0
                        s = {"frame": frame, "n": n, "variant": vname, "ndr_pps": ndr,
                             "ndr_capped": int(capped), "ndr_frames_pps": ndr * n,
                             "ndr_gbps": ndr * n * (frame + 4) * 8 / 1e9,
                             "confirm_ok": sum(r["ok"] for r in conf),
                             "confirm_delivery_min": min((r["delivery"] for r in conf), default=float("nan")),
                             "ndr_cpu_rep": (sum(r["cpu_rep"] for r in conf) / len(conf)) if conf else float("nan"),
                             "ndr_cpu_total": (sum(r["cpu_total_cores"] for r in conf) / len(conf)) if conf else float("nan")}
                        log(f"   NDR {ndr/1e3:.1f} kpps in = {ndr*n/1e6:.3f} Mfps out"
                            f"{' (capped)' if capped else ''}, confirm {s['confirm_ok']}/{len(conf)}")
                        if not args.no_latency:
                            plans = [("lat0", 0), ("latC", COMMON_LOAD_FPS / n)]
                            if ndr > 0:
                                plans.append(("latH", ndr / 2))
                            for phase, load in plans:
                                reps = 1 if phase == "lat0" else LAT_REPS
                                lats = []
                                for rep in range(1, reps + 1):
                                    cur["rep"] = rep
                                    trex.load(frame, load, PROBE_PPS)
                                    row = trex.window(n, LAT_MEASURE)
                                    row.update(phase=phase, offered_pps=load,
                                               ok=int(load == 0 or row["delivery"] >= NDR_DELIVERED))
                                    emit(row)
                                    lats.append(row)
                                for k in ("lat_p50", "lat_p99", "lat_avg"):
                                    vals = [r[k] for r in lats if r.get(k) is not None]
                                    s[f"{phase}_{k}"] = sum(vals) / len(vals) if vals else float("nan")
                                s[f"{phase}_ok"] = sum(r["ok"] for r in lats)
                                s[f"{phase}_cpu_rep"] = sum(r["cpu_rep"] for r in lats) / len(lats)
                                s[f"{phase}_cpu_total"] = sum(r["cpu_total_cores"] for r in lats) / len(lats)
                                log(f"   {phase}: p50 {s[f'{phase}_lat_p50']:.1f} us "
                                    f"p99 {s[f'{phase}_lat_p99']:.1f} us ok {s[f'{phase}_ok']}/{reps} "
                                    f"cpu-rep {s[f'{phase}_cpu_rep']*100:.1f}%")
                            cur["rep"] = 0
                        summary.append(s)
                        keys = sorted({k for r in summary for k in r},
                                      key=lambda k: (k not in ("frame", "n", "variant"), k))
                        with open(summary_path, "w", newline="") as f:
                            w = csv.DictWriter(f, fieldnames=keys)
                            w.writeheader()
                            w.writerows(summary)
                    except Exception as e:  # one broken point must not end the night
                        log(f"   ERROR at frame {frame} N {n} {vname}: {e!r}")
                    finally:
                        v.stop(snap)
        return 0
    finally:
        rows_f.close()
        try:
            trex.c.stop(ports=PORTS)
            trex.c.release(ports=PORTS)
            trex.c.disconnect()
        except Exception:
            pass
        problems = nicstate.restore(ETH, snap, added)
        bench.set_governor(snap["governor"])
        nicstate.save(os.path.join(args.out, "nic_after.json"), nicstate.snapshot(ETH))
        log("NIC restored" + ("" if not problems else " WITH PROBLEMS: " + "; ".join(problems)))
        log("done")


if __name__ == "__main__":
    sys.exit(main())
