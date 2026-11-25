#!/usr/bin/env python3
"""Figures out of `spirit_bench.py size`: results/size_sweep_summary.csv.

One figure per frame size, two panels side by side (never a shared/dual axis):
  left   NDR, Mframes/s received, against the copy count; the dashed line is
         the link's line rate for that size, where the NDR stops saying
         anything about the CPU
  right  CPU cycles per frame on the wire at the fixed load, which still
         separates the variants once the link is the limit
Hollow markers are points that were not loss-free.

    python3 plot_spirit.py [--csv results/size_sweep_summary.csv] [--out results/figures]
"""

import argparse
import collections
import csv
import os

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))

# Fixed categorical order (validated default palette, slots 1-4); colour
# follows the variant, plus a distinct marker so identity is not colour-only.
STYLE = {
    "v0-xdp-clone": ("#2a78d6", "o", "V0 XDP_CLONE, no marking"),
    "v1-tc": ("#eb6834", "^", "V1 TC clone_redirect"),
    "v2-xdp-clone": ("#1baf7a", "s", "V2 XDP_CLONE + DSCP"),
    "v3-devmap": ("#eda100", "D", "V3 devmap broadcast"),
}
INK, MUTED, GRID = "#1f1f1e", "#6b6a64", "#e4e3de"


def num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def load(path):
    with open(path, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def style_axes(ax, title, ylabel):
    ax.set_title(title, color=INK, fontsize=11, loc="left")
    ax.set_xlabel("copies (paths - 1)", color=MUTED)
    ax.set_ylabel(ylabel, color=MUTED)
    ax.grid(axis="y", color=GRID, linewidth=0.8)
    ax.set_axisbelow(True)
    for side in ("top", "right"):
        ax.spines[side].set_visible(False)
    for side in ("left", "bottom"):
        ax.spines[side].set_color(GRID)
    ax.tick_params(colors=MUTED)


def plot_size(size, rows, out_dir):
    fig, (ndr_ax, cyc_ax) = plt.subplots(1, 2, figsize=(11, 4.2))
    by_app = collections.defaultdict(list)
    for r in rows:
        by_app[r["application"]].append(r)

    line_rate = None
    for app, (colour, marker, label) in STYLE.items():
        pts = sorted(by_app.get(app, []), key=lambda r: int(r["configured_copies"]))
        if not pts:
            continue
        xs = [int(r["configured_copies"]) for r in pts]
        line_rate = line_rate or num(pts[0]["line_rate_rx_mpps"])

        ndr = [num(r["ndr_rx_mpps"]) for r in pts]
        if any(v is not None for v in ndr):
            ndr_ax.plot(xs, ndr, color=colour, marker=marker, linewidth=2,
                        markersize=8, label=label)

        cyc = [num(r["fixed_cpu_cycles_per_frame"]) for r in pts]
        err = [num(r["fixed_cpu_cycles_per_frame_stddev"]) or 0 for r in pts]
        if any(v is not None for v in cyc):
            cyc_ax.errorbar(xs, cyc, yerr=err, color=colour, linewidth=2,
                            capsize=3, label=label)
            for x, y, r in zip(xs, cyc, pts):
                lossy = r.get("fixed_lossy") in ("True", "true", "1")
                cyc_ax.plot([x], [y], marker=marker, markersize=8, color=colour,
                            markerfacecolor="white" if lossy else colour)

    if line_rate:
        ndr_ax.axhline(line_rate, color=MUTED, linestyle="--", linewidth=1)
        ndr_ax.annotate("line rate", (ndr_ax.get_xlim()[1], line_rate),
                        xytext=(-4, 4), textcoords="offset points", ha="right",
                        color=MUTED, fontsize=9)

    style_axes(ndr_ax, f"NDR, {size} B frames", "Mframes/s received")
    style_axes(cyc_ax, f"CPU cost at fixed load, {size} B", "cycles per frame on the wire")
    for ax in (ndr_ax, cyc_ax):
        ax.set_ylim(bottom=0)
        ax.set_xticks(sorted({int(r["configured_copies"]) for r in rows}))
    handles, labels = ndr_ax.get_legend_handles_labels()
    if not handles:
        handles, labels = cyc_ax.get_legend_handles_labels()
    fig.legend(handles, labels, loc="lower center", ncol=4, frameon=False,
               fontsize=9, labelcolor=INK)
    fig.tight_layout(rect=(0, 0.08, 1, 1))
    path = os.path.join(out_dir, f"spirit_size_{size}.png")
    fig.savefig(path, dpi=150, facecolor="white")
    plt.close(fig)
    return path


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--csv", default=os.path.join(HERE, "results", "size_sweep_summary.csv"))
    ap.add_argument("--out", default=os.path.join(HERE, "results", "figures"))
    args = ap.parse_args()
    os.makedirs(args.out, exist_ok=True)

    rows = load(args.csv)
    by_size = collections.defaultdict(list)
    for r in rows:
        by_size[int(r["size"])].append(r)
    for size in sorted(by_size):
        print(plot_size(size, by_size[size], args.out))


if __name__ == "__main__":
    main()
