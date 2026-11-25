#!/usr/bin/env python3
"""Figures out of results/vxlan_summary.csv (trex-vxlan.py).

Three figures, into results/figures/ as .png and .pdf. Each is small multiples
on a shared x axis, one y scale per panel:

  vxlan-cpu   unhalted kernel cycles (all CPUs, idle subtracted; or with
              --metric core the receive core alone) per *output* frame
              at the fixed output rate, against the number of VTEPs, one panel
              per frame size. Log y: the skb paths cost several times what the
              XDP ones do, and on a linear axis the two XDP lines would merge.
  vxlan-size  the same metric against the frame size, one panel per VTEP
              count. The figure for the shared-page claim: flat in size.
  vxlan-sat   receive-core cycles per output frame at the no-drop rate
              (hollow: line rate reached, core not saturated).
  vxlan-ndr   no-drop output in Gbit/s on the wire against the number of
              VTEPs, one panel per frame size, with line rate dashed.

A hollow marker is a point whose fixed load was lossy: its cycles are those of
a saturated path, not the cost of the load.

Colours and markers are the four-series set of
microbenchmark/plot_size_sweep.py, in the same slot order (validated there),
plus magenta for xdp-bcast in fifth place (validated with the dataviz checker:
adjacent pairs pass in light and dark).
Each mode also has its own marker and a direct label, so identity never rests
on colour alone.

    python3 scripts/plot_vxlan.py [--csv results/vxlan_summary.csv] [--vnis 1]
"""

import argparse
import collections
import csv
import os

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
from matplotlib.ticker import FuncFormatter, LogLocator, NullLocator  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
RESULTS = os.path.join(ROOT, "results")
FIGURES_DIR = os.environ.get("FIG_DIR", os.path.join(RESULTS, "figures"))
WIRE_OVERHEAD = 24

STYLE = {  # fixed order; colour follows the mode everywhere
    "xdp": ("#2a78d6", "o", "XDP copy path"),
    "xdp-inline": ("#1baf7a", "s", "XDP shared page"),
    "tc": ("#eb6834", "^", "TC clone_redirect"),
    "linux": ("#4a3aa7", "D", "Linux vxlan+bridge"),
    "xdp-bcast": ("#e87ba4", "v", "XDP BPF_F_BROADCAST"),
}
SURFACE = "#fcfcfb"
INK = "#0b0b0b"
INK_SECONDARY = "#52514e"
INK_MUTED = "#898781"
GRID = "#e1e0d9"
BASELINE = "#c3c2b7"


def _f(text):
    try:
        return float(text)
    except (TypeError, ValueError):
        return None


def load(path, vnis):
    rows = []
    with open(path, newline="", encoding="utf-8") as f:
        for r in csv.DictReader(f):
            for k in ("vteps", "frame", "vnis"):
                r[k] = int(r[k])
            # Cost per copy at the no-drop point: receive-core cycles over the
            # frames out. Where the core saturates this is the replication cost
            # with no interrupt overhead in it; at line rate (capped) the core
            # has slack and it is the cost at that load.
            ghz, mpps = _f(r.get("ndr_core_ghz")), _f(r.get("ndr_out_mpps"))
            r["ndr_cycles_per_out_core"] = ghz * 1e3 / mpps if ghz and mpps else None
            rows.append(r)
    if vnis is None:
        vnis = min(r["vnis"] for r in rows)
    return [r for r in rows if r["vnis"] == vnis], vnis


def style_axes(ax):
    ax.set_facecolor(SURFACE)
    ax.grid(axis="y", color=GRID, linewidth=0.8, which="major")
    ax.set_axisbelow(True)
    for side in ("top", "right"):
        ax.spines[side].set_visible(False)
    for side in ("left", "bottom"):
        ax.spines[side].set_color(BASELINE)
    ax.tick_params(colors=INK_SECONDARY, labelsize=9)


def end_labels(ax, ends, log_y):
    """Labels at each line's right end, pushed apart where lines end close."""
    lo, hi = ax.get_ylim()
    def to_ax(y):
        import math
        return (math.log10(y) - math.log10(lo)) / (math.log10(hi) - math.log10(lo)) if log_y \
            else (y - lo) / (hi - lo)
    def from_ax(a):
        return 10 ** (a * (__import__("math").log10(hi) - __import__("math").log10(lo))
                      + __import__("math").log10(lo)) if log_y else lo + a * (hi - lo)
    prev = None
    for y, x, name in sorted(ends, reverse=True):
        a = to_ax(y)
        if prev is not None:
            a = min(a, prev - 0.08)
        ax.annotate(name, (x, y), xytext=(x, from_ax(a)), textcoords="data",
                    color=INK_SECONDARY, fontsize=8, va="center", annotation_clip=False)
        ax.texts[-1].set_position((x * 1.1, from_ax(a)))
        prev = a


def panels(rows, metric, x_key, panel_key, ylabel, xlabel, title, panel_title,
           log_y=False, reference=None, hollow_if=None):
    keys = sorted({r[panel_key] for r in rows})
    fig, axes = plt.subplots(1, len(keys), figsize=(4.2 * len(keys), 3.6),
                             sharex=True, squeeze=False)
    fig.patch.set_facecolor(SURFACE)
    present = [m for m in STYLE if any(r["mode"] == m for r in rows)]
    xs_all = sorted({r[x_key] for r in rows})

    for ax, key in zip(axes[0], keys):
        style_axes(ax)
        if reference:
            ax.plot(xs_all, [reference(key, x) for x in xs_all], linestyle="--",
                    color=INK_MUTED, linewidth=1.2, zorder=1)
            ax.annotate("line rate", (xs_all[0], reference(key, xs_all[0])),
                        xytext=(2, -4), textcoords="offset points",
                        color=INK_MUTED, fontsize=8, va="top")
        series = collections.defaultdict(list)
        for r in rows:
            if r[panel_key] == key:
                series[r["mode"]].append(r)
        ends = []
        for mode in present:
            pts = [(r[x_key], r[metric] if isinstance(r.get(metric), float) else _f(r.get(metric)), r)
                   for r in sorted(series.get(mode, []), key=lambda r: r[x_key])]
            pts = [p for p in pts if p[1] is not None and (not log_y or p[1] > 0)]
            if not pts:
                continue
            colour, marker, label = STYLE[mode]
            ax.plot([p[0] for p in pts], [p[1] for p in pts], color=colour,
                    linewidth=2, zorder=3)
            for x, y, r in pts:
                hollow = hollow_if and hollow_if(r)
                ax.plot(x, y, marker=marker, markersize=6, zorder=4, color=colour,
                        markerfacecolor=SURFACE if hollow else colour,
                        markeredgecolor=colour if hollow else SURFACE, markeredgewidth=1.5)
            ends.append((pts[-1][1], pts[-1][0], label))

        if log_y:
            ax.set_yscale("log")
            # 1-2-5 ticks with plain numbers: one "10^3" per panel says nothing.
            ax.yaxis.set_major_locator(LogLocator(base=10, subs=(1, 2, 5)))
            ax.yaxis.set_major_formatter(FuncFormatter(lambda v, _: f"{v:,.0f}"))
            ax.yaxis.set_minor_locator(NullLocator())
            # Start the axis on a 1-2-5 step under the lowest point, so the
            # cheapest line always has a labelled tick below it.
            ys = [y for line in ax.get_lines() for y in line.get_ydata() if y > 0]
            if ys:
                lo = min(ys) * 0.95
                step = max(m * 10 ** e for e in range(0, 8) for m in (1, 2, 5)
                           if m * 10 ** e <= lo) if lo >= 1 else lo
                ax.set_ylim(bottom=step)
        else:
            ax.set_ylim(bottom=0)
        ax.set_xscale("log", base=2)
        ax.set_xticks(xs_all)
        ax.set_xticklabels([str(x) for x in xs_all])
        ax.minorticks_off()
        ax.margins(x=0.03)
        end_labels(ax, ends, log_y)
        ax.set_title(panel_title(key), color=INK, fontsize=10, loc="left")
        ax.set_xlabel(xlabel, color=INK_SECONDARY, fontsize=9)

    axes[0][0].set_ylabel(ylabel, color=INK_SECONDARY, fontsize=9)
    handles = [plt.Line2D([], [], color=STYLE[m][0], marker=STYLE[m][1], linewidth=2,
                          markeredgecolor=SURFACE) for m in present]
    fig.legend(handles, [STYLE[m][2] for m in present], loc="upper center",
               ncol=len(present), frameon=False, fontsize=9, labelcolor=INK_SECONDARY,
               bbox_to_anchor=(0.5, 1.0))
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
    ap = argparse.ArgumentParser(description="Plot trex-vxlan.py's summary.")
    ap.add_argument("--csv", default=os.path.join(RESULTS, "vxlan_summary.csv"))
    ap.add_argument("--vnis", type=int, default=None,
                    help="which --vnis run to plot (default: the smallest present)")
    ap.add_argument("--speed-gbps", type=float, default=100.0)
    ap.add_argument("--metric", choices=("all", "core"), default="all",
                    help="cycles over all CPUs minus idle, or the receive core alone")
    ap.add_argument("--size-vteps", default="8,32,64",
                    help="VTEP counts to give a panel in vxlan-size")
    args = ap.parse_args()
    rows, vnis = load(args.csv, args.vnis)
    suffix = "" if vnis == 1 else f"-vni{vnis}"
    lossy = lambda r: r.get("fixed_lossy") == "True"  # noqa: E731
    vni_note = "" if vnis == 1 else f", {vnis} VNIs"

    metric = f"fixed_cycles_per_out_{args.metric}"
    ylab = "kernel cycles per output frame" + (" (all CPUs)" if args.metric == "all"
                                               else " (receive core)")
    msuffix = suffix + ("-core" if args.metric == "core" else "")
    if any(_f(r.get(metric)) for r in rows):
        save(panels(rows, metric, "vteps", "frame",
                    ylab, "VTEPs per VNI",
                    f"CPU cost of replication vs fan-out{vni_note}",
                    lambda k: f"{k} B frames", log_y=True, hollow_if=lossy),
             f"vxlan-cpu{msuffix}")
        want = {int(x) for x in args.size_vteps.split(",") if x}
        sub = [r for r in rows if r["vteps"] in want]
        if sub and len({r["frame"] for r in sub}) > 1:
            save(panels(sub, metric, "frame", "vteps",
                        ylab, "outer frame (bytes, L2)",
                        f"CPU cost of replication vs frame size{vni_note}",
                        lambda k: f"{k} VTEPs", log_y=True, hollow_if=lossy),
                 f"vxlan-size{msuffix}")

    capped = lambda r: r.get("ndr_capped") == "True"  # noqa: E731
    if any(r.get("ndr_cycles_per_out_core") for r in rows):
        save(panels(rows, "ndr_cycles_per_out_core", "vteps", "frame",
                    "receive-core cycles per output frame", "VTEPs per VNI",
                    f"Cost per copy at the no-drop rate{vni_note}",
                    lambda k: f"{k} B frames", log_y=True, hollow_if=capped),
             f"vxlan-sat{suffix}")

    if any(_f(r.get("ndr_out_gbps_wire")) for r in rows):
        save(panels(rows, "ndr_out_gbps_wire", "vteps", "frame",
                    "no-drop output (Gbit/s, on the wire)", "VTEPs per VNI",
                    f"No-drop replication throughput, one core{vni_note}",
                    lambda k: f"{k} B frames",
                    reference=lambda k, x: args.speed_gbps),
             f"vxlan-ndr{suffix}")


if __name__ == "__main__":
    main()
