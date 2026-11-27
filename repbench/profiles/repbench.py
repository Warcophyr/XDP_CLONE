import os

from trex_stl_lib.api import *

# Two streams, the shape of the microbenchmark's clonlat.py:
#
#   load   one flow to the replicator's address and port, the packet every
#          variant turns into N frames (pg_id 2: counted, so rx/tx is the
#          fan-out that really happened)
#   probe  a small packet to a host the replicator only routes back (pg_id 1:
#          the latency histogram). Never replicated: latency measured on a
#          cloned stream reports how the generator absorbs a burst of N frames,
#          not what the node costs (microbenchmark/profiles/clonlat.py).
#
# One flow on purpose: a flexicast source or a Jasper parent is one 5-tuple, so
# it lands on one RX queue and one core, and that core is the thing measured.
#
# Both are addressed to the DUT's own MAC. The socket baseline needs it: the
# kernel drops a frame for another host (PACKET_OTHERHOST) before the IP layer,
# so with the microbenchmark's 00:00:00:00:00:01 it would never see the load.
#
# Everything is read from the environment inside get_streams(), not at import:
# repbench.py reloads the profile for every window with new rates.

PROBE_PORT = 8902
SRC_IP = "20.0.0.1"
PG_PROBE = 1
PG_LOAD = 2
HDRS = 14 + 20 + 8


def _env():
    e = os.environ
    return {
        "dut_mac": e.get("REPBENCH_DUT_MAC", "58:a2:e1:d0:69:cf"),
        "fanout_ip": e.get("REPBENCH_FANOUT_IP", "192.168.101.1"),
        "fanout_port": int(e.get("REPBENCH_FANOUT_PORT", 4433)),
        "probe_ip": e.get("REPBENCH_PROBE_IP", "4.3.2.1"),
        "frame": int(e.get("REPBENCH_FRAME", 466)),
        "load_pps": int(e.get("REPBENCH_LOAD_PPS", 100000)),
        "probe_pps": int(e.get("REPBENCH_PROBE_PPS", 0)),
    }


class Repbench(object):
    def _pkt(self, mac, dst_ip, dport, frame):
        return (
            Ether(dst=mac)
            / IP(src=SRC_IP, dst=dst_ip)
            / UDP(sport=1234, dport=dport)
            / (b"\x00" * max(0, frame - HDRS))
        )

    def get_streams(self, tunables=None, **kwargs):
        p = _env()
        streams = []
        if p["probe_pps"] > 0:
            streams.append(
                STLStream(
                    packet=STLPktBuilder(pkt=self._pkt(p["dut_mac"], p["probe_ip"], PROBE_PORT, 64)),
                    mode=STLTXCont(pps=p["probe_pps"]),
                    flow_stats=STLFlowLatencyStats(pg_id=PG_PROBE),
                )
            )
        if p["load_pps"] > 0:
            streams.append(
                STLStream(
                    packet=STLPktBuilder(pkt=self._pkt(p["dut_mac"], p["fanout_ip"],
                                                       p["fanout_port"], p["frame"])),
                    mode=STLTXCont(pps=p["load_pps"]),
                    flow_stats=STLFlowStats(pg_id=PG_LOAD),
                )
            )
        return streams


def register():
    return Repbench()
