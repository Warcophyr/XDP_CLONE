#!/usr/bin/env python3
"""Simplest TRex latency test.

TRex (port 0) sends flow-latency-tagged UDP packets to the DUT; the DUT reflects
them (sudo xdp-bench tx -p swap-macs <iface>, MAC swap + XDP_TX) and TRex
measures the round trip in its latency histogram.

    sudo xdp-bench tx -p swap-macs enp52s0f1np1 &     # on the DUT
    python3 trex-simple-lat.py [--pps 10000] [--secs 5] [--bytes 64]
"""
import argparse, os, sys, time
sys.path.append("/trex/v3.08/automation/trex_control_plane/interactive")
from trex.stl.api import (STLClient, STLStream, STLPktBuilder, STLTXCont,
                          STLFlowLatencyStats, Ether, IP, UDP, Raw)

ap = argparse.ArgumentParser()
ap.add_argument("--server", default=os.environ.get("TREX_SERVER", "100.78.72.16"))
ap.add_argument("--dut-mac", default="58:a2:e1:d0:69:cf")
ap.add_argument("--pps", type=int, default=10000)
ap.add_argument("--secs", type=int, default=5)
ap.add_argument("--bytes", type=int, default=64)
a = ap.parse_args()

pad = max(0, a.bytes - 4 - 14 - 20 - 8)
pkt = Ether(dst=a.dut_mac) / IP(src="10.0.0.1", dst="10.0.0.2") / UDP(sport=1000, dport=2000) / Raw(b"x" * pad)
stream = STLStream(packet=STLPktBuilder(pkt=pkt), mode=STLTXCont(pps=a.pps),
                   flow_stats=STLFlowLatencyStats(pg_id=1))

c = STLClient(server=a.server)
c.connect()
try:
    c.acquire(ports=[0], force=True)
    c.reset(ports=[0])
    c.add_streams(stream, ports=[0])
    c.clear_stats()
    c.start(ports=[0])
    time.sleep(a.secs)
    c.stop(ports=[0])
    time.sleep(0.5)
    st = c.get_stats()
    fl = st["flow_stats"][1]
    lat = st["latency"][1]["latency"]
    tx = fl["tx_pkts"][0]; rx = fl["rx_pkts"][0]
    print(f"tx={tx} rx={rx} lost={tx - rx}")
    print(f"latency us: avg={lat['average']:.2f} min={lat['total_min']} max={lat['total_max']} jitter={lat['jitter']}")
    h = lat["histogram"]
    n = sum(h.values()); acc = 0
    for k in sorted(h):
        acc += h[k]
        print(f"  <= {k:>6} us : {h[k]:>8}  ({100*acc/n:5.1f}% cum)")
finally:
    c.disconnect()
