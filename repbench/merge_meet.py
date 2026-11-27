#!/usr/bin/env python3
"""Join meetbench.py's runs into one directory for scallop/scripts/paper_figs.py.

    python3 merge_meet.py results/day-2026-11-26/meet-all meet meet-part2 meet-part3-ms ...

The inputs are relative to the output's parent. A (P, variant) present in a later
directory replaces it everywhere earlier, in summary.csv and cpu.csv alike, so a
point redone (day28.sh) wins over the run that lost it.
"""
import csv
import os
import sys

# cpu.csv windows left out: (P, variant, fraction of the rate). P 66 mediasoup at
# 10 % was one sender, and profiles/rtp_meet.py then never stepped the sequence
# number (fixed since): mediasoup dropped every packet as a repeat.
DROP_CPU = {("66", "ms", "0.1")}

out, ins = sys.argv[1], sys.argv[2:]
base = os.path.dirname(out.rstrip("/"))
os.makedirs(out, exist_ok=True)
for name in ("summary.csv", "cpu.csv"):
    rows, fields = {}, []
    for d in ins:
        p = os.path.join(base, d, name)
        if not os.path.exists(p):
            continue
        got = [r for r in csv.DictReader(open(p))
               if name != "cpu.csv" or (r["p"], r["variant"], r["frac"]) not in DROP_CPU]
        for k in {(r["p"], r["variant"]) for r in got}:
            rows.pop(k, None)
        for r in got:
            rows.setdefault((r["p"], r["variant"]), []).append({**r, "source": d})
        fields += [f for f in (got[0] if got else {}) if f not in fields]
    with open(os.path.join(out, name), "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields + ["source"])
        w.writeheader()
        for k in sorted(rows, key=lambda k: (int(k[0]), k[1])):
            w.writerows(rows[k])
    print(name, sum(map(len, rows.values())), "rows")
