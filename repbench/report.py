#!/usr/bin/env python3
"""Markdown tables out of one or more repbench passes.

    python3 report.py results/night-X/pass1 [results/night-X/pass2 ...] > tables.md

Per frame size: the no-drop rate of every variant at every N (in frames out per
second, and as ratios xdp/tc and xdp/base), latency p50/p99 at the common load
and at half each variant's own no-drop rate, and the busy fraction of the core
the replicated flow is steered to. With several passes, values are the mean and
the spread (max-min) is given next to the no-drop rate, so a difference smaller
than the spread is visibly not one.
"""
import os
import sys

import pandas as pd

VARIANTS = ["base", "tc", "xdp"]


def fmt(v, digits=2):
    if pd.isna(v):
        return "—"
    return f"{v:.{digits}f}"


def conservative(s, w):
    """The no-drop rate, discounted where its confirmations failed.

    A search ends on the highest rate one window delivered at; when the three
    confirmation windows at that rate do not all deliver too, the point is at
    a knee where delivery fluctuates, and the honest number is the highest
    lower rate the search saw delivered. That is `ndr_cons_pps`; equal to the
    NDR when all three confirmations passed.
    """
    out = []
    for _, r in s.iterrows():
        cons = r["ndr_pps"]
        if r.get("confirm_ok", 3) < 3:
            sel = w[(w["frame"] == r["frame"]) & (w["n"] == r["n"]) & (w["variant"] == r["variant"])
                    & (w["phase"] == "search") & (w["ok"] == 1)
                    & (w["offered_pps"] < r["ndr_pps"] * 0.999)]
            # Nothing lower was ever tried and delivered (the search started on
            # the knee): keep the search's rate, marked, rather than invent 0.
            cons = sel["offered_pps"].max() if len(sel) else r["ndr_pps"] * 0.9999
        out.append(cons)
    s = s.copy()
    s["ndr_unconfirmed"] = (s["confirm_ok"] < 3).astype(int) if "confirm_ok" in s else 0
    s["ndr_cons_pps"] = out
    s["ndr_cons_frames_pps"] = s["ndr_cons_pps"] * s["n"]
    return s


def main():
    frames = []
    for i, d in enumerate(sys.argv[1:], 1):
        s = pd.read_csv(os.path.join(d, "summary.csv"))
        s["pass"] = i
        s = conservative(s, pd.read_csv(os.path.join(d, "windows.csv")))
        frames.append(s)
    s = pd.concat(frames)
    npass = s["pass"].nunique()
    print(f"_{npass} pass(es): {', '.join(sys.argv[1:])}_\n")

    for frame in sorted(s["frame"].unique()):
        d = s[s["frame"] == frame]
        g = d.groupby(["n", "variant"])
        mean = g.mean(numeric_only=True)
        spread = g.max(numeric_only=True) - g.min(numeric_only=True)
        ns = sorted(d["n"].unique())
        vs = [v for v in VARIANTS if v in d["variant"].unique()]

        print(f"### {frame} B frames\n")
        print("No-drop rate, Mframes/s out (99.9 % delivered)"
              + (", mean ± range over passes" if npass > 1 else "")
              + "; `*` = no loss up to the generator/link cap; "
              "`‡` = the three confirmations at the search's rate did not all pass, "
              "so the value is the highest lower rate a single search window delivered at "
              "(or the search's own rate if it never tried lower)\n")
        print("| N | " + " | ".join(vs) + " | xdp/tc | xdp/base |")
        print("|---|" + "---|" * (len(vs) + 2))
        for n in ns:
            cells = []
            vals = {}
            for v in vs:
                if (n, v) not in mean.index:
                    cells.append("—")
                    continue
                m = mean.loc[(n, v), "ndr_cons_frames_pps"] / 1e6
                vals[v] = m
                cap = "*" if mean.loc[(n, v), "ndr_capped"] > 0 else ""
                if mean.loc[(n, v), "ndr_unconfirmed"] > 0:
                    cap += "‡"
                rng = (f" ± {spread.loc[(n, v), 'ndr_cons_frames_pps'] / 2e6:.2f}" if npass > 1 else "")
                cells.append(f"{m:.2f}{rng}{cap}")
            r1 = vals["xdp"] / vals["tc"] if vals.get("tc") else float("nan")
            r2 = vals["xdp"] / vals["base"] if vals.get("base") else float("nan")
            print(f"| {n} | " + " | ".join(cells) + f" | {fmt(r1)} | {fmt(r2)} |")
        print()

        for phase, name in (("latC", "common load (200 kframes/s out)"),
                            ("latH", "half the variant's own no-drop rate"),
                            ("lat0", "no load")):
            if f"{phase}_lat_p50" not in mean:
                continue
            print(f"Probe latency, {name}: p50 / p99 µs\n")
            print("| N | " + " | ".join(vs) + " |")
            print("|---|" + "---|" * len(vs))
            for n in ns:
                cells = []
                for v in vs:
                    if (n, v) not in mean.index:
                        cells.append("—")
                        continue
                    p50 = mean.loc[(n, v), f"{phase}_lat_p50"]
                    p99 = mean.loc[(n, v), f"{phase}_lat_p99"]
                    ok = mean.loc[(n, v), f"{phase}_ok"] if f"{phase}_ok" in mean else None
                    flag = "" if ok is None or phase == "lat0" or ok >= 3 else " (loss)"
                    cells.append(f"{fmt(p50, 1)} / {fmt(p99, 1)}{flag}")
                print(f"| {n} | " + " | ".join(cells) + " |")
            print()

        # No CPU tables: passes 1 and 2 read /proc/stat as busy/total, which on
        # this kernel drops softirq time on otherwise idle cores and understates
        # exactly the tc and baseline costs being compared. latcpu.py measures
        # CPU properly (1 - idle/wall-clock, and perf ref-cycles).


if __name__ == "__main__":
    main()
