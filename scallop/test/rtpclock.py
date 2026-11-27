#!/usr/bin/env python3
"""One-way latency of an RTP stream through an SFU, sender and receiver on the
same host (grecale, two network namespaces), so on the same clock:

    rtpclock.py send <dst ip> <dst port> <pps> <seconds> [src port [frame bytes]]
    rtpclock.py recv <port> <seconds> [grid.csv]
    rtpclock.py recvn <first port> <n> <seconds> [grid prefix]

The sender sends the bench's packets (repbench/profiles/rtp_dd.py: 1200 B, RTP
PT 45, SSRC 0x11223344, the dependency descriptor in extension id 12) with its
send time (CLOCK_REALTIME, ns) and a sequence number at the start of the
payload, which every SFU forwards untouched. The receiver takes the kernel's
receive timestamp (SO_TIMESTAMPNS) and prints key=value lines: count, lost,
latency percentiles in us; with a third argument, the percentile grid
(pct,value: 0..100 and 99.5, 99.9) for the CDF.

recvn is the same for a meeting: n receivers, one socket per port (the SFU
sends receiver i to <first port> + i), each copy keyed on (port, sequence) so
that no copy hides another. Per packet: the first copy, the last (Onyx's
overall multicast latency, over the packets every receiver got) and the gap
between them; and every copy's latency.

TRex cannot do this for mediasoup: it recognises its latency packets by the IP
ID, which a kernel that sends a new packet rewrites.
"""
import socket
import struct
import sys
import time

SO_TIMESTAMPNS = getattr(socket, "SO_TIMESTAMPNS", 35)


def packet(i, now_ns, frame=1200):
    """frame: the Ethernet frame's bytes without FCS; 74 is the least that
    holds the RTP header, the extension and the timestamp."""
    rtp = struct.pack("!BBHII", 0x90, 45, i & 0xFFFF, (i * 3000) & 0xFFFFFFFF, 0x11223344)
    ext = bytes([0xBE, 0xDE, 0x00, 0x01, (12 << 4) | 2, 0xC0 | (i % 64)]) + struct.pack("!H", (i + 2) & 0xFFFF)
    body = struct.pack("!QI", now_ns, i)
    return rtp + ext + body + b"\x55" * max(0, frame - 42 - len(rtp) - len(ext) - len(body))


def send(dst, port, pps, secs, sport=1234, frame=1200):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind(("0.0.0.0", sport))
    gap = 1.0 / pps
    t0 = time.monotonic()
    n = int(pps * secs)
    for i in range(n):
        while time.monotonic() < t0 + i * gap:
            pass
        s.sendto(packet(i, time.time_ns(), frame), (dst, port))
    print(f"sent={n}")


def recv(port, secs, grid_path=None):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, SO_TIMESTAMPNS, 1)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 8 << 20)
    s.bind(("0.0.0.0", port))
    s.settimeout(0.5)
    lat, seen = [], set()
    end = time.monotonic() + secs
    while time.monotonic() < end:
        try:
            data, anc, _, _ = s.recvmsg(2048, 64)
        except socket.timeout:
            continue
        rx = None
        for level, typ, cdata in anc:
            if level == socket.SOL_SOCKET and typ == SO_TIMESTAMPNS:
                sec, nsec = struct.unpack("qq", cdata[:16])
                rx = sec * 10**9 + nsec
        # RTP only: an SFU that terminates RTCP (mediasoup) sends its reports to
        # the same port, and read as RTP they give nonsense latencies. The
        # second byte tells them apart (RFC 5761: 192-223 is RTCP); the payload
        # type itself cannot, mediasoup renumbers it.
        if rx is None or len(data) < 32 or data[0] >> 6 != 2 or 192 <= data[1] <= 223:
            continue
        # The payload starts after the RTP header and its extension block,
        # whatever the SFU did to the extensions in between.
        cc = data[0] & 0x0F
        off = 12 + 4 * cc
        if data[0] & 0x10:
            off += 4 + 4 * struct.unpack("!H", data[off + 2:off + 4])[0]
        tx, seq = struct.unpack("!QI", data[off:off + 12])
        if seq in seen:
            continue
        seen.add(seq)
        lat.append((rx - tx) / 1000.0)
    lat.sort()
    n = len(lat)
    print(f"received={n}")
    if not n:
        return

    def pct(q):
        return lat[min(n - 1, int(q / 100.0 * (n - 1) + 0.5))]
    for q, k in ((50, "p50"), (90, "p90"), (99, "p99"), (99.9, "p999")):
        print(f"lat_{k}_us={pct(q):.1f}")
    print(f"lat_min_us={lat[0]:.1f}")
    print(f"lat_max_us={lat[-1]:.1f}")
    if grid_path:
        with open(grid_path, "w") as f:
            f.write("pct,value\n")
            for q in list(range(0, 101)) + [99.5, 99.9]:
                f.write(f"{q},{pct(q):.1f}\n")


def recvn(port0, n, secs, prefix=None):
    import selectors
    sel = selectors.DefaultSelector()
    for i in range(n):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.setsockopt(socket.SOL_SOCKET, SO_TIMESTAMPNS, 1)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 8 << 20)
        s.bind(("0.0.0.0", port0 + i))
        s.setblocking(False)
        sel.register(s, selectors.EVENT_READ, i)
    per_seq, everyone = {}, []
    end = time.monotonic() + secs
    while time.monotonic() < end:
        for key, _ in sel.select(timeout=0.5):
            s, i = key.fileobj, key.data
            while True:
                try:
                    data, anc, _, _ = s.recvmsg(2048, 64)
                except BlockingIOError:
                    break
                rx = None
                for level, typ, cdata in anc:
                    if level == socket.SOL_SOCKET and typ == SO_TIMESTAMPNS:
                        sec, nsec = struct.unpack("qq", cdata[:16])
                        rx = sec * 10**9 + nsec
                if rx is None or len(data) < 32 or data[0] >> 6 != 2 or 192 <= data[1] <= 223:
                    continue
                cc = data[0] & 0x0F
                off = 12 + 4 * cc
                if data[0] & 0x10:
                    off += 4 + 4 * struct.unpack("!H", data[off + 2:off + 4])[0]
                tx, seq = struct.unpack("!QI", data[off:off + 12])
                got = per_seq.setdefault(seq, {})
                if i in got:
                    continue
                got[i] = (rx - tx) / 1000.0
                everyone.append(got[i])
    complete = [v for v in per_seq.values() if len(v) == n]
    last = sorted(max(v.values()) for v in complete)
    first = sorted(min(v.values()) for v in complete)
    window = sorted(max(v.values()) - min(v.values()) for v in complete)
    everyone.sort()
    print(f"received={len(everyone)}")
    print(f"packets={len(per_seq)}")
    print(f"complete={len(complete)}")

    def pct(xs, q):
        return xs[min(len(xs) - 1, int(q / 100.0 * (len(xs) - 1) + 0.5))] if xs else float("nan")
    for name, xs in (("oml", last), ("first", first), ("win", window), ("all", everyone)):
        for q, k in ((50, "p50"), (90, "p90"), (99, "p99"), (99.9, "p999")):
            print(f"{name}_{k}_us={pct(xs, q):.1f}")
        if prefix and xs:
            with open(f"{prefix}-{name}.csv", "w") as f:
                f.write("pct,value\n")
                for q in list(range(0, 101)) + [99.5, 99.9]:
                    f.write(f"{q},{pct(xs, q):.1f}\n")


if __name__ == "__main__":
    if sys.argv[1] == "send":
        send(sys.argv[2], int(sys.argv[3]), int(sys.argv[4]), float(sys.argv[5]),
             int(sys.argv[6]) if len(sys.argv) > 6 else 1234,
             int(sys.argv[7]) if len(sys.argv) > 7 else 1200)
    elif sys.argv[1] == "recvn":
        recvn(int(sys.argv[2]), int(sys.argv[3]), float(sys.argv[4]),
              sys.argv[5] if len(sys.argv) > 5 else None)
    else:
        recv(int(sys.argv[2]), float(sys.argv[3]), sys.argv[4] if len(sys.argv) > 4 else None)
