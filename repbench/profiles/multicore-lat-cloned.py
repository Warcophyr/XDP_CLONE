"""The core sweep's latency profile (microbenchmark/profiles/multicore-lat.py
on the conext branch) with one change: the probe goes to the load's port, 8901,
so the application clones it like the load, and TRex gets copies + 1 timestamped
frames for each probe it sends -- every copy's latency in the histogram (the
duplicates counted as such). repbench/clonedlat.py uses it.

The microbenchmark README is why the probe was taken off the cloned port: on
the cloned stream TRex reported a step from ~9 to ~43 us between two and three
copies, the same for every application and at 100 pps, gone when only one frame
reached the wire -- the generator absorbing a burst, not the datapath.

Original docstring follows.

Latency profile for the core sweep: a load that RSS can spread, and a probe.

clonlat.py sends the load as one flow, so every packet lands on one queue and
more cores change nothing. This one cycles the source address of the load over
FLOWS values, so the NIC's hash spreads it over every queue, and keeps the
uncloned probe (UDP 8902, pg_id 1) as a single flow. Rates and sizes come from
the environment, as in clonlat.py.
"""

import os

from trex_stl_lib.api import *

PORT_LOAD = 8901
PORT_PROBE = 8902

LOAD_PPS = int(os.environ.get("MCL_LOAD_PPS", 100000))
PROBE_PPS = int(os.environ.get("MCL_PROBE_PPS", 1000))
SIZE = int(os.environ.get("MCL_SIZE", 64))
PROBE_SIZE = int(os.environ.get("MCL_PROBE_SIZE", SIZE))
FLOWS = int(os.environ.get("MCL_FLOWS", 1024))

# The ids of the two streams. TRex keeps a latency histogram per id that no
# reset of the streams clears, so a caller that wants a fresh one gives fresh ids.
PG_PROBE = int(os.environ.get("MCL_PG_PROBE", 1))
PG_LOAD = int(os.environ.get("MCL_PG_LOAD", 2))


class STLS1(object):
    def _pkt(self, dport, size):
        base = (Ether(dst="00:00:00:00:00:01")
                / IP(src="20.0.0.1", dst="4.3.2.1")
                / UDP(sport=1234, dport=dport))
        return base / (b"\x00" * max(0, size - len(base)))

    def create_streams(self):
        streams = [
            STLStream(
                packet=STLPktBuilder(pkt=self._pkt(PORT_LOAD, PROBE_SIZE)),
                mode=STLTXCont(pps=PROBE_PPS),
                flow_stats=STLFlowLatencyStats(pg_id=PG_PROBE),
            )
        ]
        if LOAD_PPS > 0:
            vm = STLVM()
            vm.var(name="src", min_value="10.1.0.1", max_value="10.1.255.254",
                   size=4, op="random")
            vm.var(name="sport", min_value=1024, max_value=65000, size=2, op="random")
            vm.write(fv_name="src", pkt_offset="IP.src")
            vm.write(fv_name="sport", pkt_offset="UDP.sport")
            vm.fix_chksum()
            streams.append(
                STLStream(
                    packet=STLPktBuilder(pkt=self._pkt(PORT_LOAD, SIZE), vm=vm),
                    mode=STLTXCont(pps=LOAD_PPS),
                    flow_stats=STLFlowStats(pg_id=PG_LOAD),
                )
            )
        return streams

    def get_streams(self, tunables, **kwargs):
        return self.create_streams()


def register():
    return STLS1()
