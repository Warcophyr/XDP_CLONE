#!/usr/bin/env python3
"""Reduce one run's receiver CSVs to the numbers the row needs. Runs on grecale,
next to the files, because they are too big to move: one line per message per
logical receiver, ~47 B, so N=64 at 175 000/s for 5 s is 2.6 GB.

    stats.py <stats dir> <receivers> <messages sent> [cdf.csv]

Prints key=value lines. Latency is Onyx's own: the receiver's clock at
recv() minus root_send_time, both on grecale, in microseconds. The delivery
window is their metric: for each message, the last receiver's release time
minus the first's -- over the messages every receiver got, so that a loss does
not read as a narrow window. Holding is off (HOLDRELEASE_MODE NONE), so the
release time is the receive time.

OML is theirs too (overall multicast latency): per message, the latency of the
last receiver to get it, over the messages every receiver got. With a fourth
argument the per-message distributions are written there as a percentile grid
(metric,pct,value; 0..100 in steps of 1, plus 99.5 and 99.9), what the CDFs of
their Figures 5-7 are drawn from.
"""
import glob
import os
import sys

import numpy as np


def load(path):
    """One receiver's rows as an int64 array (n, 6). The file can hold more than
    one HEADER block if it was appended to; the directory is wiped before every
    run, so more than one is an error here."""
    with open(path, "rb") as f:
        text = f.read()
    if text.count(b"HEADER:") != 1:
        sys.exit(f"{path}: {text.count(b'HEADER:')} header lines, want 1")
    body = text.split(b"\n", 1)[1].strip()
    if not body:
        return np.zeros((0, 6), dtype=np.int64)
    # numpy's text parser, not split(): 875 000 rows a file at N=64 would be
    # five million Python objects.
    a = np.fromstring(body.replace(b"\n", b","), dtype=np.int64, sep=",")
    return a.reshape(-1, 6)


def pct(a, q):
    return int(np.percentile(a, q)) if len(a) else -1


def main():
    d, n, sent = sys.argv[1], int(sys.argv[2]), int(sys.argv[3])
    files = sorted(glob.glob(os.path.join(d, "*.csv")),
                   key=lambda p: int(os.path.basename(p)[:-4]))
    print(f"csv_files={len(files)}")
    if len(files) != n or sent <= 0:
        print(f"messages_sent={sent}")
        return 1

    rel = np.full((n, sent), -1, dtype=np.int64)
    lm = np.full((n, sent), -1, dtype=np.int64)
    lats, got, dups, outside = [], [], 0, 0
    for i, p in enumerate(files):
        a = load(p)
        ids = a[:, 0]
        ok = (ids >= 0) & (ids < sent)
        outside += int((~ok).sum())
        a = a[ok]
        uniq, first = np.unique(a[:, 0], return_index=True)
        dups += len(a) - len(uniq)
        got.append(len(uniq))
        rel[i, uniq] = a[first, 4]
        lm[i, uniq] = a[first, 1]
        lats.append(a[first, 1])

    lat = np.concatenate(lats) if lats else np.zeros(0, dtype=np.int64)
    every = (rel >= 0).all(axis=0)
    w = rel[:, every].max(axis=0) - rel[:, every].min(axis=0) if every.any() else np.zeros(0)
    print(f"messages_sent={sent}")
    print(f"recv_min={min(got)}")
    print(f"recv_max={max(got)}")
    print(f"recv_sum={sum(got)}")
    print(f"lost_sum={n * sent - sum(got)}")
    print(f"dups={dups}")
    print(f"ids_outside={outside}")
    print(f"msgs_at_all={int(every.sum())}")
    for q, k in ((50, "p50"), (90, "p90"), (99, "p99"), (99.9, "p999")):
        print(f"lat_{k}_us={pct(lat, q)}")
    print(f"lat_max_us={int(lat.max()) if len(lat) else -1}")
    print(f"lat_mean_us={float(lat.mean()) if len(lat) else -1:.2f}")
    for q, k in ((50, "p50"), (90, "p90"), (99, "p99"), (99.9, "p999")):
        print(f"win_{k}_us={pct(w, q)}")
    print(f"win_max_us={int(w.max()) if len(w) else -1}")
    print(f"win_mean_us={float(w.mean()) if len(w) else -1:.2f}")
    # First release to last, over every receiver: a proxy that falls behind
    # stretches it past the length of the run.
    s = rel[rel >= 0]
    print(f"deliver_span_us={int(s.max() - s.min()) if len(s) else -1}")
    oml = lm[:, every].max(axis=0) if every.any() else np.zeros(0)
    for q, k in ((50, "p50"), (90, "p90"), (99, "p99"), (99.9, "p999")):
        print(f"oml_{k}_us={pct(oml, q)}")
    if len(sys.argv) > 4:
        grid = list(range(0, 101)) + [99.5, 99.9]
        with open(sys.argv[4], "w") as f:
            f.write("metric,pct,value\n")
            for name, arr in (("oml", oml), ("dws", w), ("lat", lat)):
                if len(arr):
                    for q, v in zip(grid, np.percentile(arr, grid)):
                        f.write(f"{name},{q},{v:.1f}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
