#!/usr/bin/env python3
"""Build docs/vxlan-replicator.html from the sweep CSVs (data embedded as JSON)."""
import csv, json, os, sys

RES = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "results")
OUT = sys.argv[1] if len(sys.argv) > 1 else os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "docs", "vxlan-replicator.html")
TPL = os.path.join(os.path.dirname(os.path.abspath(__file__)), "report_tpl.html")


def f(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def load_summary(path, modes=None):
    out = []
    for r in csv.DictReader(open(path)):
        if modes and r["mode"] not in modes:
            continue
        mpps, ghz = f(r["ndr_out_mpps"]), f(r["ndr_core_ghz"])
        out.append({
            "mode": r["mode"], "vteps": int(r["vteps"]), "frame": int(r["frame"]), "vnis": int(r["vnis"]),
            "ndr_in": f(r["ndr_in_fps"]), "ndr_mpps": mpps, "ndr_gbps": f(r["ndr_out_gbps_wire"]),
            "capped": r["ndr_capped"] == "True", "core_ghz": ghz,
            "sat": ghz * 1e3 / mpps if ghz and mpps else None,
            "fixed_core": f(r["fixed_cycles_per_out_core"]), "fixed_all": f(r["fixed_cycles_per_out_all"]),
            "lossy": r["fixed_lossy"] == "True",
            "p50": f(r["lat_p50"]), "p99": f(r["lat_p99"]),
        })
    return out


def overload(probes_path, summary, modes, vteps, frame):
    """(offered / NDR input, output / output at NDR) for every NDR probe of a point."""
    rows = list(csv.DictReader(open(probes_path)))
    curves = {}
    for s in summary:
        if s["mode"] not in modes or s["vteps"] != vteps or s["frame"] != frame:
            continue
        ndr_in, ndr_out = s["ndr_in"], s["ndr_mpps"]
        pts = []
        for p in rows:
            if (p["mode"], int(p["vteps"]), int(p["frame"])) != (s["mode"], vteps, frame) or p["phase"] != "ndr":
                continue
            ratio = float(p["in_fps"]) / ndr_in
            if 0.45 <= ratio <= 2.05:
                pts.append([round(ratio, 3), round(float(p["out_mpps"]) / ndr_out, 3),
                            round(float(p["delivered"]) * 100, 1)])
        curves[s["mode"]] = sorted(pts)
    return curves


xdp = load_summary(f"{RES}/vxlan_summary_xdp.csv", {"xdp", "xdp-inline"})
base = load_summary(f"{RES}/vxlan_summary_base.csv", {"tc", "linux"})
bc_path = f"{RES}/vxlan_summary_bcast.csv"
bcast = load_summary(bc_path, {"xdp-bcast"}) if os.path.exists(bc_path) else []
data = {"vni1": xdp + base + bcast}
ov = {}
for (v, fr) in ((64, 512), (8, 1514)):
    c = overload(f"{RES}/vxlan_probes_xdp.csv", xdp, {"xdp", "xdp-inline"}, v, fr)
    c.update(overload(f"{RES}/vxlan_probes_base.csv", base, {"tc", "linux"}, v, fr))
    if bcast:
        c.update(overload(f"{RES}/vxlan_probes_bcast.csv", bcast, {"xdp-bcast"}, v, fr))
    ov[f"{v}-{fr}"] = c
data["overload"] = ov
p256 = f"{RES}/vxlan_summary_vni256.csv"
data["vni256"] = load_summary(p256) if os.path.exists(p256) else []
p256b = f"{RES}/vxlan_summary_bcast_vni256.csv"
if os.path.exists(p256b):
    data["vni256"] += load_summary(p256b)

cyc_path = f"{RES}/vxlan_cycles_phases.csv"
data["cycles"] = []
if os.path.exists(cyc_path):
    for r in csv.DictReader(open(cyc_path)):
        data["cycles"].append({"mode": r["mode"], "vteps": int(r["vteps"]), "frame": int(r["frame"]),
                               "phase": r["phase"], "cpo": float(r["cycles_per_out"])})
cyc_sum = f"{RES}/vxlan_cycles_summary.csv"
data["cycles_summary"] = list(csv.DictReader(open(cyc_sum))) if os.path.exists(cyc_sum) else []

html = open(TPL).read().replace("/*DATA*/null", json.dumps(data, separators=(",", ":")))
open(OUT, "w").write(html)
print("wrote", OUT, len(html), "bytes;", len(data["vni1"]), "points at 1 VNI,", len(data["vni256"]), "at 256")
