import os

from trex_stl_lib.api import *

# One AV1 video stream for the SFU bench (repbench/sfubench.py): RTP with a
# one-byte header extension holding the dependency descriptor (id 12, scallop's
# model default), to the SFU's media port.
#
# Frame layout (IPv4 without options):
#   42  RTP: 0x90 (V=2, X=1), PT 45, seq @44, ts @46, SSRC @50
#   54  extension header 0xBEDE, length 1 word
#   58  element header (12 << 4) | 2, then the descriptor:
#   59    start|end|template id   (start and end both set: one packet per frame)
#   60    frame number
#   62  payload
#
# The field engine moves, per packet, the sequence number, the template id
# through all 64 values (so every class of L1T3's `% 5` rule comes round) and
# the frame number -- what the data plane's drop decision and rewriter act on.
# seq and frame are split_to_cores (each TRex core its own slice), so a
# multi-core stream interleaves slices: some packets reach the rewriter "from
# the past", which only exercises more of its branches. tid is not split.
#
# UDP checksum 0, IPv4's "none": the field engine changes payload bytes.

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
    }


class RtpDD(object):
    def get_streams(self, tunables=None, **kwargs):
        p = _env()
        rtp = bytes([0x90, 45, 0, 0, 0, 0, 0, 0]) + p["ssrc"].to_bytes(4, "big")
        ext = bytes([0xBE, 0xDE, 0x00, 0x01, (12 << 4) | 2, 0xC0, 0x00, 0x02])
        pad = max(0, p["frame"] - HDRS - len(rtp) - len(ext))
        pkt = (Ether(dst=p["dut_mac"]) / IP(src="20.0.0.1", dst=p["sfu_ip"])
               / UDP(sport=1234, dport=p["sfu_port"], chksum=0)
               / (rtp + ext + b"\x55" * pad))
        vm = STLScVmRaw([
            STLVmFlowVar(name="seq", min_value=0, max_value=65535, size=2, op="inc"),
            STLVmWrFlowVar(fv_name="seq", pkt_offset=44),
            # Not split: a 64-value cycle cut into 30 cores' slices leaves the
            # overall tid%5 mix off the 13/13/13/13/12 the expected fan-out of
            # sfu-ra is computed from. Each core runs the whole cycle instead.
            STLVmFlowVar(name="tid", min_value=0xC0, max_value=0xFF, size=1, op="inc",
                         split_to_cores=False),
            STLVmWrFlowVar(fv_name="tid", pkt_offset=59),
            STLVmFlowVar(name="frm", min_value=2, max_value=65535, size=2, op="inc"),
            STLVmWrFlowVar(fv_name="frm", pkt_offset=60),
        ])
        # REPBENCH_RTP_LATENCY=1: the media stream itself carries TRex's latency
        # signature (pg_id 1), for the forwarding latency of a two-party call
        # (sfubench.py --fwd-lat): every SFU forwards the payload untouched.
        if os.environ.get("REPBENCH_RTP_LATENCY") == "1":
            stats = STLFlowLatencyStats(pg_id=1)
        else:
            stats = STLFlowStats(pg_id=2)
        return [STLStream(packet=STLPktBuilder(pkt=pkt, vm=vm),
                          mode=STLTXCont(pps=p["pps"]), flow_stats=stats)]


def register():
    return RtpDD()
