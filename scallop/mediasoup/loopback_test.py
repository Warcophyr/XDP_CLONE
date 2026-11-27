#!/usr/bin/env python3
"""Loopback check of sfu.js before TRex: does mediasoup forward the bench's
synthetic AV1 stream at all, and to every receiver?

    python3 loopback_test.py [N] [packets]

Sends the same packets as repbench/profiles/rtp_dd.py (1200 B, RTP PT 45,
SSRC 0x11223344, the dependency descriptor in extension id 12, template id
cycling through 64 values, frame number counting) to 127.0.0.1:3000 and counts
what each of N receivers on 127.0.0.1:40000+i gets.
"""
import os
import select
import signal
import socket
import struct
import subprocess
import sys
import time

N = int(sys.argv[1]) if len(sys.argv) > 1 else 3
PKTS = int(sys.argv[2]) if len(sys.argv) > 2 else 2000
HERE = os.path.dirname(os.path.abspath(__file__))


def packet(i):
    rtp = struct.pack("!BBHII", 0x90, 45, i & 0xFFFF, (i * 3000) & 0xFFFFFFFF, 0x11223344)
    tid = 0xC0 | (i % 64)
    ext = bytes([0xBE, 0xDE, 0x00, 0x01, (12 << 4) | 2, tid]) + struct.pack("!H", (i + 2) & 0xFFFF)
    return rtp + ext + b"\x55" * (1200 - 42 - len(rtp) - len(ext))


def main():
    rcv = []
    for i in range(N):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.bind(("127.0.0.1", 40000 + i))
        s.setblocking(False)
        rcv.append(s)
    env = dict(os.environ, SFU_LISTEN="127.0.0.1", SFU_PORT="3000",
               SFU_RECEIVERS=" ".join(f"127.0.0.1:{40000 + i}" for i in range(N)))
    sfu = subprocess.Popen(["node", os.path.join(HERE, "sfu.js")], env=env,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    line = sfu.stdout.readline()
    print("sfu:", line.strip())
    if "READY" not in line:
        print(sfu.stdout.read())
        return 1
    tx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    got = [0] * N
    for i in range(PKTS):
        tx.sendto(packet(i), ("127.0.0.1", 3000))
        if i % 50 == 0:
            time.sleep(0.005)
        for k, s in enumerate(rcv):
            try:
                while True:
                    s.recv(2048)
                    got[k] += 1
            except BlockingIOError:
                pass
    end = time.time() + 1.0
    while time.time() < end:
        r, _, _ = select.select(rcv, [], [], 0.1)
        for s in r:
            try:
                while True:
                    s.recv(2048)
                    got[rcv.index(s)] += 1
            except BlockingIOError:
                pass
    sfu.send_signal(signal.SIGINT)
    print(sfu.stdout.read().strip())
    print(f"sent {PKTS}, received per receiver {got}")
    return 0 if min(got) > 0.9 * PKTS else 1


if __name__ == "__main__":
    sys.exit(main())
