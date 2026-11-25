"""Figures out of results/size_sweep_summary.csv (size-sweep.py).

Two figures, into results/figures/ as .png and .pdf, each one panel per copy
count (small multiples on a shared x axis, never two y scales on one panel):

  size-cpu   unhalted DUT cycles per frame emitted (perf), at the fixed frame rate,
             against the frame size. The figure the sweep exists for: a
             mechanism that copies the frame climbs with the size, one that
             does not stays flat. A hollow marker is a point where the fixed
             load was lossy, so its CPU is that of a saturated datapath rather
             than the cost of the load.
  size-ndr   no-drop egress in Gbit/s against the frame size, with the link's
             line rate drawn as a dashed reference. Where every line reaches the
             dashed one the NDR no longer separates the mechanisms, and only
             size-cpu does.

Colours are the first slots of plot_cycles.py's palette, run through the
palette validator as a four-series set (passes; worst adjacent CVD dE 9.2). One
of them sits under 3:1 against the surface, so every line also carries its own
marker shape and a direct label at its right end -- identity is never colour
alone.
"""

import argparse
import collections
import csv
import os

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt

import bench_common as bench

# Next to the CSVs (results/gather/ under BENCH_GATHER), see plot_cycles.py.
FIGURES_DIR = os.environ.get('FIG_DIR', os.path.join(os.path.dirname(bench.result('figures')), 'figures'))
SUMMARY_CSV = bench.result("size_sweep_summary.csv")
WIRE_OVERHEAD = 24

# Fixed order, colour follows the application everywhere.
STYLE = {
    "xdp-clone": ("#2a78d6", "o"),
    "inline-xdp-clone": ("#1baf7a", "s"),
    "tc-clone": ("#eb6834", "^"),
    "xdp-bpf-f-broadcast": ("#4a3aa7", "D"),
}

SURFACE = "#fcfcfb"
INK = "#0b0b0b"
INK_SECONDARY = "#52514e"
INK_MUTED = "#898781"
GRID = "#e1e0d9"
BASELINE = "#c3c2b7"


def _float(text):
    try:
        return float(text)
    except (TypeError, ValueError):
        return None


def load(path):
    rows = []
    with open(path, newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            row["size"] = int(row["size"])
            row["configured_copies"] = int(row["configured_copies"])
            rows.append(row)
    return rows


def style_axes(ax):
    ax.set_facecolor(SURFACE)
    ax.grid(axis="y", color=GRID, linewidth=0.8)
    ax.set_axisbelow(True)
    for side in ("top", "right"):
        ax.spines[side].set_visible(False)
    for side in ("left", "bottom"):
        ax.spines[side].set_color(BASELINE)
    ax.tick_params(colors=INK_SECONDARY, labelsize=9)


def place_end_labels(ax, ends):
    """Direct labels at the right end of each line, pushed apart vertically
    when lines finish close together -- at line rate they all end on the same
    value, and labels drawn at their own y would sit on top of each other."""
    if not ends:
        return
    top = ax.get_ylim()[1]
    gap = 0.075 * top
    previous = None
    for y, x, name in sorted(ends, reverse=True):
        label_y = y if previous is None else min(y, previous - gap)
        ax.annotate(name, (x, y), xytext=(x, label_y), textcoords="data",
                    color=INK_SECONDARY, fontsize=8, va="center",
                    annotation_clip=False,
                    xycoords="data").set_position((x * 1.08, label_y))
        previous = label_y


def panels(rows, metric, ylabel, title, reference=None, hollow_if=None):
    copies = sorted({r["configured_copies"] for r in rows})
    fig, axes = plt.subplots(1, len(copies), figsize=(4.2 * len(copies), 3.6),
                             sharex=True, squeeze=False)
    fig.patch.set_facecolor(SURFACE)
    present = [a for a in STYLE if any(r["application"] == a for r in rows)]

    for ax, n in zip(axes[0], copies):
        style_axes(ax)
        series = collections.defaultdict(list)
        for r in rows:
            if r["configured_copies"] == n:
                series[r["application"]].append(r)

        if reference:
            sizes = sorted({r["size"] for r in rows})
            ax.plot(sizes, [reference(s) for s in sizes], linestyle="--",
                    color=INK_MUTED, linewidth=1.2, zorder=1)
            ax.annotate("line rate", (sizes[0], reference(sizes[0])),
                        xytext=(2, -4), textcoords="offset points",
                        color=INK_MUTED, fontsize=8, va="top")

        ends = []
        for app_name in present:
            pts = sorted(series.get(app_name, []), key=lambda r: r["size"])
            pts = [(r["size"], _float(r.get(metric)), r) for r in pts]
            pts = [p for p in pts if p[1] is not None]
            if not pts:
                continue
            colour, marker = STYLE[app_name]
            xs, ys = [p[0] for p in pts], [p[1] for p in pts]
            ax.plot(xs, ys, color=colour, linewidth=2, zorder=3)
            for x, y, r in pts:
                hollow = hollow_if and hollow_if(r)
                ax.plot(x, y, marker=marker, markersize=6, zorder=4,
                        color=colour, markerfacecolor=SURFACE if hollow else colour,
                        markeredgecolor=colour if hollow else SURFACE,
                        markeredgewidth=1.5)
            ends.append((ys[-1], xs[-1], app_name))

        ax.set_ylim(bottom=0)
        place_end_labels(ax, ends)
        ax.set_xscale("log", base=2)
        sizes = sorted({r["size"] for r in rows})
        ax.set_xticks(sizes)
        # Label a tick only when it is far enough from the last labelled one
        # on the log axis; 3072 and 3512 would otherwise print over each other.
        labels, last = [], None
        for x in sizes:
            show = last is None or x / last >= 1.3
            labels.append(str(x) if show else "")
            last = x if show else last
        ax.set_xticklabels(labels, rotation=45, ha="right")
        ax.minorticks_off()

        ax.set_title(f"{n} cop{'y' if n == 1 else 'ies'}", color=INK, fontsize=10, loc="left")
        ax.set_xlabel("frame size (bytes, L2)", color=INK_SECONDARY, fontsize=9)
        ax.set_ylim(bottom=0)
        ax.margins(x=0.02)

    axes[0][0].set_ylabel(ylabel, color=INK_SECONDARY, fontsize=9)
    handles = [plt.Line2D([], [], color=STYLE[a][0], marker=STYLE[a][1], linewidth=2,
                          markeredgecolor=SURFACE) for a in present]
    fig.legend(handles, present, loc="upper center", ncol=len(present), frameon=False,
               fontsize=9, labelcolor=INK_SECONDARY, bbox_to_anchor=(0.5, 1.0))
    fig.suptitle(title, color=INK, fontsize=11, x=0.01, y=1.07, ha="left")
    fig.tight_layout()
    return fig


def save(fig, name):
    os.makedirs(FIGURES_DIR, exist_ok=True)
    for ext in ("png", "pdf"):
        path = os.path.join(FIGURES_DIR, f"{name}.{ext}")
        fig.savefig(path, dpi=200, bbox_inches="tight", facecolor=SURFACE)
        print("wrote", path)
    plt.close(fig)


def main():
    p = argparse.ArgumentParser(description="Plot size-sweep.py's summary.")
    p.add_argument("--csv", default=SUMMARY_CSV)
    p.add_argument("--speed-gbps", type=float, default=100.0,
                   help="link speed for the line-rate reference")
    args = p.parse_args()
    rows = load(args.csv)

    if any(_float(r.get("fixed_cpu_cycles_per_frame")) is not None for r in rows):
        load_fps = next(r["fixed_load_fps"] for r in rows if r.get("fixed_load_fps"))
        save(panels(rows, "fixed_cpu_cycles_per_frame", "DUT cycles per emitted frame",
                    f"CPU cost of a copy vs frame size, at {int(load_fps):,} frames/s",
                    hollow_if=lambda r: r.get("fixed_lossy") == "True"),
             "size-cpu")

    if any(_float(r.get("ndr_rx_wire_gbps")) is not None for r in rows):
        save(panels(rows, "ndr_rx_wire_gbps", "no-drop egress (Gbit/s, on the wire)",
                    "No-drop egress vs frame size",
                    reference=lambda s: args.speed_gbps),
             "size-ndr")


if __name__ == "__main__":
    main()
