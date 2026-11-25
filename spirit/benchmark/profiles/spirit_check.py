"""TRex profile for check_dscp.py: one flow, a fixed number of packets.

Each packet carries a 32-bit sequence number right after the UDP header, so
the capture can group the copies of one packet together and check that each
packet, not just the total, produced the paths it should have.

Tunables: count, pps, size (L2 bytes without FCS), dst (IPv4), dport, tos.
The MACs are the ones the Zipf profile uses (generator -> DUT).
"""

from trex_stl_lib.api import (
    IP, UDP, Ether, Raw, STLPktBuilder, STLScVmRaw, STLStream,
    STLTXSingleBurst, STLVmFlowVar, STLVmWrFlowVar,
)

SEQ_OFFSET = 14 + 20 + 8  # Ethernet + IPv4 (no options) + UDP


class SpiritCheck:
    def get_streams(self, direction=0, **kw):
        count = int(kw.get("count", 1000))
        pps = float(kw.get("pps", 1000))
        size = int(kw.get("size", 1514))
        dst = kw.get("dst", "48.0.0.1")
        dport = int(kw.get("dport", 9000))
        tos = int(kw.get("tos", 0x01))  # an ECN bit, which must survive

        base = (
            Ether(src="e8:eb:d3:78:95:8d", dst="58:a2:e1:d0:69:ce")
            / IP(src="16.0.0.1", dst=dst, tos=tos, id=7)
            / UDP(sport=1025, dport=dport, chksum=0)
        )
        pad = max(4, size - len(base))
        pkt = base / Raw(b"\x00" * 4 + bytes(i & 0xFF for i in range(pad - 4)))

        vm = STLScVmRaw([
            STLVmFlowVar(name="seq", min_value=0, max_value=0xFFFFFFFF,
                         size=4, op="inc"),
            STLVmWrFlowVar(fv_name="seq", pkt_offset=SEQ_OFFSET),
        ])
        return [STLStream(
            packet=STLPktBuilder(pkt=pkt, vm=vm),
            mode=STLTXSingleBurst(total_pkts=count, pps=pps),
        )]


def register():
    return SpiritCheck()
