#!/usr/bin/env python3
"""Does TRex's latency histogram count every latency packet it received?
Per run: tx/rx pkts (flow_stats), sum of histogram, total_pkts, err counters.
Modes: 'clear' = lat.py style (clear_pgid_stats, sleep, read once);
       'fresh' = reset+clear_stats then read at the end."""
import argparse, os, sys, time
sys.path.append("/trex/v3.08/automation/trex_control_plane/interactive")
from trex.stl.api import (STLClient, STLStream, STLPktBuilder, STLTXCont,
                          STLFlowLatencyStats, Ether, IP, UDP, Raw)
ap = argparse.ArgumentParser()
ap.add_argument("--server", default="100.78.72.16")
ap.add_argument("--dut-mac", default="58:a2:e1:d0:69:cf")
ap.add_argument("--pps", type=int, nargs="+", default=[10000])
ap.add_argument("--secs", type=int, default=5)
ap.add_argument("--runs", type=int, default=3)
ap.add_argument("--mode", default="clear")
ap.add_argument("--pg", type=int, default=1)
a = ap.parse_args()
pkt = Ether(dst=a.dut_mac)/IP(src="10.0.0.1", dst="10.0.0.2")/UDP(sport=1000, dport=2000)/Raw(b"x"*18)
c = STLClient(server=a.server); c.connect()
try:
    c.acquire(ports=[0], force=True)
    for pps in a.pps:
        for r in range(a.runs):
            c.reset(ports=[0])
            c.add_streams(STLStream(packet=STLPktBuilder(pkt=pkt), mode=STLTXCont(pps=pps),
                          flow_stats=STLFlowLatencyStats(pg_id=a.pg)), ports=[0])
            if a.mode == "clear":
                c.start(ports=[0]); time.sleep(2)
                c.clear_pgid_stats(clear_flow_stats=True, clear_latency_stats=True)
                time.sleep(a.secs)
                st = c.get_pgid_stats([a.pg])
                c.stop(ports=[0])
            else:
                c.clear_stats(); c.start(ports=[0]); time.sleep(a.secs); c.stop(ports=[0]); time.sleep(1)
                st = c.get_pgid_stats([a.pg])
            fl = st["flow_stats"][a.pg]; l = st["latency"][a.pg]
            h = l["latency"]["histogram"]
            tx = fl["tx_pkts"]["total"]; rx = fl["rx_pkts"]["total"]; hs = sum(h.values())
            print(f"pps={pps} run={r} tx={tx} rx={rx} hist={hs} hist/rx={hs/max(rx,1):.3f} "
                  f"total_pkts={l.get('total_pkts')} err={l['err_cntrs']}")
finally:
    c.disconnect()
