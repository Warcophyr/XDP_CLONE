#!/usr/bin/env python3
"""Figures out of a repbench run directory (summary.csv + windows.csv).

    python3 plot.py results/run1        -> results/run1/fig_*.png
    python3 plot.py --out DIR RUN[:variant,...] RUN[:variant,...] ...

The second form draws several runs on the same axes, each limited to the
variants named after its colon (all of them without one): the night's base
and tc beside a later run's XDP modes, say. The runs must not overlap on a
(frame, N, variant).

One figure per quantity, one panel per frame size, one line per variant:
no-drop rate in frames out, the same in input packets, latency (p50 and p99)
at the common load and at half the variant's own no-drop rate, and the busy
fraction of the core that serves the replicated flow. Points whose no-drop
search hit the generator/link cap are drawn hollow: "no loss up to here", not
"this is the maximum".
"""
import os
import sys

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
import pandas as pd  # noqa: E402

COLORS = {"base": "#7f7f7f", "tc": "#1f77b4", "xdp": "#d62728", "xdp-gather": "#9467bd",
          "xdp-inline": "#2ca02c", "xdp-bcast": "#ff7f0e"}
LABELS = {"base": "baseline (socket proxy)", "tc": "TC clone", "xdp": "XDP_CLONE_TX",
          "xdp-gather": "XDP_CLONE_TX gather", "xdp-inline": "XDP_CLONE_TX inline",
          "xdp-bcast": "XDP BPF_F_BROADCAST"}


def panels(df, ycol, ylabel, title, fname, outdir, logy=False, scale=1.0, hollow_col=None):
    frames = sorted(df["frame"].unique())
    fig, axes = plt.subplots(1, len(frames), figsize=(5.2 * len(frames), 3.8), squeeze=False)
    for ax, frame in zip(axes[0], frames):
        d = df[df["frame"] == frame]
        for v in [v for v in COLORS if v in d["variant"].unique()]:
            dv = d[d["variant"] == v].sort_values("n")
            if dv[ycol].isna().all():
                continue
            ax.plot(dv["n"], dv[ycol] * scale, "-", color=COLORS[v], label=LABELS[v])
            if hollow_col and hollow_col in dv:
                full = dv[dv[hollow_col] == 0]
                cap = dv[dv[hollow_col] == 1]
                ax.plot(full["n"], full[ycol] * scale, "o", color=COLORS[v])
                ax.plot(cap["n"], cap[ycol] * scale, "o", mfc="white", color=COLORS[v])
            else:
                ax.plot(dv["n"], dv[ycol] * scale, "o", color=COLORS[v])
        ax.set_xscale("log", base=2)
        ax.set_xticks(sorted(d["n"].unique()))
        ax.get_xaxis().set_major_formatter(matplotlib.ticker.ScalarFormatter())
        if logy:
            ax.set_yscale("log")
        ax.set_xlabel("receivers per packet (N)")
        ax.set_ylabel(ylabel)
        ax.set_title(f"{title} — {frame} B frames")
        ax.grid(True, alpha=0.3)
    axes[0][0].legend(fontsize=8)
    fig.tight_layout()
    path = os.path.join(outdir, fname)
    fig.savefig(path, dpi=140)
    plt.close(fig)
    return path


def load(spec):
    """summary.csv with the conservative NDR, for RUN or RUN:variant,..."""
    run, _, only = spec.partition(":")
    s = pd.read_csv(os.path.join(run, "summary.csv"))
    wpath = os.path.join(run, "windows.csv")
    if os.path.exists(wpath):
        # report.conservative: the search's rate where all three confirmations
        # passed, else the highest lower rate a search window delivered at.
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        from report import conservative
        s = conservative(s, pd.read_csv(wpath))
    else:
        s["ndr_cons_frames_pps"], s["ndr_cons_pps"] = s["ndr_frames_pps"], s["ndr_pps"]
    if only:
        s = s[s["variant"].isin(only.split(","))]
    return s


def main():
    args = sys.argv[1:]
    run = None
    if "--out" in args:
        i = args.index("--out")
        run = args[i + 1]
        del args[i:i + 2]
        os.makedirs(run, exist_ok=True)
    run = run or args[0].partition(":")[0]
    s = pd.concat([load(a) for a in args], ignore_index=True)
    dup = s.duplicated(["frame", "n", "variant"])
    if dup.any():
        sys.exit(f"the runs overlap on {s[dup][['frame', 'n', 'variant']].values.tolist()}")
    out = []
    out.append(panels(s, "ndr_cons_frames_pps", "no-drop rate (Mframes/s out)", "No-drop rate",
                      "fig_ndr_frames.png", run, scale=1e-6, hollow_col="ndr_capped"))
    out.append(panels(s, "ndr_cons_pps", "no-drop rate (kpackets/s in)", "No-drop input rate",
                      "fig_ndr_input.png", run, logy=True, scale=1e-3, hollow_col="ndr_capped"))
    for phase, name in (("latC", "common load"), ("latH", "half own NDR"), ("lat0", "no load")):
        for pct in ("p50", "p99"):
            col = f"{phase}_lat_{pct}"
            if col in s:
                out.append(panels(s, col, f"probe latency {pct} (us)", f"Latency {pct}, {name}",
                                  f"fig_{phase}_{pct}.png", run))
    # No CPU figures: /proc/stat as busy/total misses softirq time on idle
    # cores on this kernel (see latcpu.py, which measures it properly).
    for p in out:
        print(p)


if __name__ == "__main__":
    main()
