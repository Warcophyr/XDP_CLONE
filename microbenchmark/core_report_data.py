"""Merge the NDR and latency rows of results/core_sweep_summary.csv into one
JSON list, one record per (cores, application, size, copies)."""
import csv, json, sys
import bench_common as bench

rows = {}
for r in csv.DictReader(open(bench.result("core_sweep_summary.csv"))):
    k = (int(r["cores"]), r["application"], int(r["size"]), int(r["configured_copies"]))
    d = rows.setdefault(k, {"cores": k[0], "app": k[1], "size": k[2], "copies": k[3]})
    for f, v in r.items():
        if v != "" and f not in ("cores", "application", "size", "configured_copies"):
            d[f] = v if f == "ndr_capped" else float(v)
out = sorted(rows.values(), key=lambda d: (d["app"], d["size"], d["copies"], d["cores"]))
json.dump(out, sys.stdout, indent=0)
