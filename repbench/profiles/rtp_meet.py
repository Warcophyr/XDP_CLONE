import os

from trex_stl_lib.api import *

# Many concurrent meetings for repbench/meetbench.py: the packets of
# profiles/rtp_dd.py (AV1 RTP, 1200 B, the dependency descriptor in extension
# 12), but from REPBENCH_SENDERS senders, one SSRC each, every sender at the
# same rate: the SSRC steps on every packet and wraps, so the senders take
# turns, and each sender's packets are REPBENCH_SENDERS packets apart.
#
# Every sender's stream is continuous, as a real one is: the sequence number
# steps only when the SSRC wraps (next_var), so each SSRC sees seq 0, 1, 2...
# A sequence that jumped by the number of senders would be a loss of thousands
# of packets per packet to an SFU that tracks it (mediasoup does), and would
# make it do work no real stream asks for. The frame number is the sequence
# number (one packet per frame) and the template id its low six bits, so each
# stream cycles through the 64 template ids on its own.
#
# This only holds on one TRex core: with the stream split over cores, each
# core runs its own copy of the variables. meetbench.py starts it with
# CORE_MASK_SINGLE, and reports where one core is not enough.
#
# Same source address and port for every sender, as a single transport from
# one client would be: the XDP SFU keys a stream on (source, port, SSRC),
# mediasoup's plain transport demultiplexes producers by SSRC. Frame layout as
# in rtp_dd.py: seq @44, SSRC @50, template id @59, frame number @60.

HDRS = 14 + 20 + 8


def _env():
    e = os.environ
    return {
        "dut_mac": e.get("REPBENCH_DUT_MAC", "58:a2:e1:d0:69:cf"),
        "sfu_ip": e.get("REPBENCH_FANOUT_IP", "192.168.101.1"),
        "sfu_port": int(e.get("REPBENCH_FANOUT_PORT", 3000)),
        "frame": int(e.get("REPBENCH_FRAME", 1200)),
        "pps": int(e.get("REPBENCH_LOAD_PPS", 100000)),
        "ssrc": int(e.get("REPBENCH_SSRC", 0x11223344)),
        "senders": int(e.get("REPBENCH_SENDERS", 1)),
    }


class RtpMeet(object):
    def get_streams(self, tunables=None, **kwargs):
        p = _env()
        rtp = bytes([0x90, 45, 0, 0, 0, 0, 0, 0]) + p["ssrc"].to_bytes(4, "big")
        ext = bytes([0xBE, 0xDE, 0x00, 0x01, (12 << 4) | 2, 0xC0, 0x00, 0x02])
        pad = max(0, p["frame"] - HDRS - len(rtp) - len(ext))
        pkt = (Ether(dst=p["dut_mac"]) / IP(src="20.0.0.1", dst=p["sfu_ip"])
               / UDP(sport=1234, dport=p["sfu_port"], chksum=0)
               / (rtp + ext + b"\x55" * pad))
        # One sender: no SSRC variable. With min == max it never steps, so it
        # never wrapped into seq either (26-11: P 66, mediasoup at 10 % of its
        # rate, one sender, nothing delivered -- every packet the same seq).
        ssrc = [STLVmFlowVar(name="ssrc", min_value=p["ssrc"], max_value=p["ssrc"] + p["senders"] - 1,
                             size=4, op="inc", split_to_cores=False, next_var="seq"),
                STLVmWrFlowVar(fv_name="ssrc", pkt_offset=50)] if p["senders"] > 1 else []
        vm = STLScVmRaw(ssrc[:1] + [
            STLVmFlowVar(name="seq", min_value=0, max_value=65535, size=2, op="inc",
                         split_to_cores=False),
        ] + ssrc[1:] + [
            STLVmWrFlowVar(fv_name="seq", pkt_offset=44),
            STLVmWrFlowVar(fv_name="seq", pkt_offset=60),
            STLVmWrMaskFlowVar(fv_name="seq", pkt_offset=59, pkt_cast_size=1, mask=0x3F),
        ])
        return [STLStream(packet=STLPktBuilder(pkt=pkt, vm=vm),
                          mode=STLTXCont(pps=p["pps"]), flow_stats=STLFlowStats(pg_id=2))]


def register():
    return RtpMeet()
