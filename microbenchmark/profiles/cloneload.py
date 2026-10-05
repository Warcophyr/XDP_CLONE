"""One stream, cloned, at a rate cycles.py sets from the environment.

clonlat.py carries a second, uncloned stream because latency has to be measured
on a frame that travelled alone. A cycle profile has no such need -- it reads no
histogram -- and the probe would only be one more thing the datapath under
measurement has to do, so this profile is the load alone.

The flow_stats are still here, and for the same reason as in clonlat.py: the
rx/tx ratio of the stream that gets cloned is what says whether the fan-out
really happened, so a driver that stopped cloning shows up as a fan-out of 1
instead of being assumed away.
"""

import os

from trex_stl_lib.api import *

# Same port as clonlat.py's load stream, so the applications treat this traffic
# exactly as they treat the load there.
PORT_LOAD = 8901

# The rate comes from the environment because TRex exec's this file from its own
# loader; see cycles.py's set_load(). Its default is only what a bare
# STLProfile.load_py() of this file would get.
LOAD_PPS = int(os.environ.get("CLONELOAD_PPS", 100000))

PG_LOAD = 2


class STLS1(object):
    def _pkt(self):
        return (
            Ether(dst="00:00:00:00:00:01")
            / IP(src="20.0.0.1", dst="4.3.2.1")
            / UDP(sport=1234, dport=PORT_LOAD)
            / (b"\x00" * 10)
        )

    def create_streams(self):
        return [
            STLStream(
                packet=STLPktBuilder(pkt=self._pkt()),
                mode=STLTXCont(pps=LOAD_PPS),
                flow_stats=STLFlowStats(pg_id=PG_LOAD),
            )
        ]

    def get_streams(self, tunables, **kwargs):
        return self.create_streams()


def register():
    return STLS1()
