"""Figures out of results/cycles_*.csv: where the cycles go, drawn.

Reads what cycles.py wrote and draws it; it measures nothing itself, so it can
be re-run after any measurement, and it is the one place the fourteen buckets of
cycles_phases.csv are folded into something a reader can hold at once.

Six figures, into results/figures/ as .png to look at and .pdf to put in a paper:

  stages-absolute       the nine points side by side, stacked by stage
  stages-xdp-zoom       the same for the two XDP applications alone, whose
                        difference the tc-clone column flattens out
  stages-share          the same as a share of each point's cycles
  stages-horizontal     the same absolute numbers as rows, with the values on
                        the segments
  functions             the eight hottest *functions* of each application,
                        which is the same data one level below the stages
  delta-8-to-32         what changed per stage between 8 and 32 copies

Two rules the figures follow, both from the palette they are drawn in: eight
colours at most, so the fourteen phases are grouped into eight stages and
everything else is one grey "other"; and the three lighter hues do not clear 3:1
against the surface, so every segment large enough to hold one carries its value
as a label rather than relying on its colour alone.

`--tex` additionally writes each figure as PGFPlots/TikZ, through tikzplotlib
(not installed by default -- pip install it before passing the flag). It reads
the same figures, so a legend that renders correctly in the .png renders
correctly in the .tex: see legend_for()'s docstring for the one thing that
took to get there.

The kernel symbols in functions.tex (`mlx5e_skb_from_cqe_linear`, `__memcpy`,
...) carry literal underscores that pgfplots' text nodes do not escape --
LaTeX reads `_` outside math mode as "Missing $ inserted" otherwise. Whatever
document includes these .tex files needs the `underscore` package *after*
`pgfplots` is loaded (before it, `underscore` renames a file pgfplots loads
internally and pgfplots fails to start). The other five figures have no underscores in
their text and compile without it.
"""

import argparse
import collections
import csv
import os

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt

import bench_common as bench

# Next to the CSVs this reads: results/figures, or results/gather/figures under
# BENCH_GATHER, so a gather run never overwrites the reference figures.
FIGURES_DIR = os.path.join(os.path.dirname(bench.result("figures")), "figures")
PHASES_CSV = bench.result("cycles_phases.csv")
SUMMARY_CSV = bench.result("cycles_summary.csv")
SYMBOLS_CSV = bench.result("cycles_symbols.csv")

APPS = ("xdp-clone", "inline-xdp-clone", "tc-clone", "xdp-bpf-f-broadcast")
# The applications without tc-clone, for the zoomed figure.
XDP_APPS = ("xdp-clone", "inline-xdp-clone", "xdp-bpf-f-broadcast")


def present(apps, points):
    """@apps that cycles.py actually wrote points for, in @apps' order.

    So a CSV from a run that predates an application, or skipped one, still
    draws: the figures below size themselves to what is there rather than to
    the APPS list.
    """
    have = {app_name for app_name, _copies in points}
    return tuple(app_name for app_name in apps if app_name in have)

# ---------------------------------------------------------------------------
# Stages: the fourteen phases of cycles_phases.csv, folded into eight and a grey
# ---------------------------------------------------------------------------
# Eight is not a taste: past eight categorical hues the adjacent pairs stop being
# separable under colour-vision deficiency, so the ninth slot is a neutral grey
# holding everything too small to name. The pairs that survive are the ones that
# say something different about the three mechanisms -- the page and the memcpy
# that the shared page removes, the locks that dominate tc-clone -- so the
# grouping is by what it costs, not by which file the symbol lives in.
STAGES = (
    ("irq + softirq", ("irq+softirq",)),
    ("driver RX", ("mlx5-rx", "dma-sync")),
    ("BPF program", ("bpf-prog",)),
    ("page + memcpy", ("page-pool", "memcpy")),
    ("skb + clone", ("skb+slab", "clone-helper")),
    ("net stack", ("net-stack",)),
    ("locks", ("locks",)),
    ("driver TX", ("mlx5-xdp-tx", "mlx5-tx")),
    ("other", ("other", "user")),
)

# The categorical slots, in the order they are stacked. The order is the
# colour-vision check: this sequence was run through the palette validator as an
# adjacent pairlist and passes (worst adjacent dE 9.1 under protanopia, 19.6 with
# normal vision). Re-order the stack and the check has to be re-run.
STAGE_COLOURS = {
    "irq + softirq": "#2a78d6",
    "driver RX": "#eb6834",
    "BPF program": "#1baf7a",
    "page + memcpy": "#eda100",
    "skb + clone": "#e87ba4",
    "net stack": "#008300",
    "locks": "#4a3aa7",
    "driver TX": "#e34948",
    "other": "#898781",
}
STAGE_ORDER = [name for name, _ in STAGES]

SURFACE = "#fcfcfb"
INK = "#0b0b0b"
INK_SECONDARY = "#52514e"
INK_MUTED = "#898781"
GRID = "#e1e0d9"
BASELINE = "#c3c2b7"
DIVERGING_UP = "#e34948"
DIVERGING_DOWN = "#2a78d6"

# A 2px gap in the surface colour is what separates one segment from the next --
# never a stroke around the mark, which would add ink that is not data.
SEGMENT_GAP = 1.2


def style():
    plt.rcParams.update(
        {
            "figure.facecolor": SURFACE,
            "axes.facecolor": SURFACE,
            "savefig.facecolor": SURFACE,
            "font.family": "sans-serif",
            "font.sans-serif": ["DejaVu Sans"],
            "font.size": 9,
            "axes.edgecolor": BASELINE,
            "axes.linewidth": 0.8,
            "axes.labelcolor": INK_SECONDARY,
            "xtick.color": INK_MUTED,
            "ytick.color": INK_MUTED,
            "xtick.labelcolor": INK_SECONDARY,
            "ytick.labelcolor": INK_SECONDARY,
            "xtick.major.size": 0,
            "ytick.major.size": 0,
            "grid.color": GRID,
            "grid.linewidth": 0.8,
            "legend.frameon": False,
        }
    )


def frame(ax, ylabel=None, xlabel=None, grid_axis="y"):
    """Recessive chrome: a hairline grid on one axis, no box around the data."""
    for side in ("top", "right", "left" if grid_axis == "y" else "bottom"):
        ax.spines[side].set_visible(False)
    ax.set_axisbelow(True)
    ax.grid(axis=grid_axis, linestyle="-")
    if ylabel:
        ax.set_ylabel(ylabel, color=INK_SECONDARY)
    if xlabel:
        ax.set_xlabel(xlabel, color=INK_SECONDARY)


def titles(fig, title, subtitle):
    fig.text(0.008, 0.975, title, ha="left", va="top", fontsize=13, color=INK)
    fig.text(
        0.008, 0.925, subtitle, ha="left", va="top", fontsize=9, color=INK_SECONDARY
    )


def footnote(fig, text):
    fig.text(0.008, 0.005, text, ha="left", va="bottom", fontsize=7.5, color=INK_MUTED)


def footnote_under(ax, text, y=-0.36):
    """A footnote placed below the legend, in the axes' own coordinates.

    Not fig.text(): savefig(bbox_inches="tight") crops to the artists, so a
    figure-relative y lands wherever the crop leaves it -- in the first version
    of these figures, on top of the application names.
    """
    ax.text(
        0.0,
        y,
        text,
        transform=ax.transAxes,
        ha="left",
        va="top",
        fontsize=7.5,
        color=INK_MUTED,
    )


# The two inline points taken while this machine was being used interactively
# carry ambient user-space work on the datapath CPU -- 92 and 84 cycles a frame
# in "other" against 18-37 elsewhere. Said on the figures that show it rather
# than left for whoever reads the bar.
USER_NOISE = (
    "inline-xdp-clone at 8 and 16 copies: part of \"other\" is ambient user-space "
    "work that landed on the datapath CPU (92 and 84 cycles a frame, against "
    "18-37 elsewhere)."
)


def copies_marker(ax):
    """The word 'copies' beside the tick row, not centred under it.

    Centred, it lands between the tick labels and the application names and
    reads as if it belonged to the middle application.
    """
    ax.text(
        -0.012,
        -0.045,
        "copies\nout",
        transform=ax.transAxes,
        ha="right",
        va="top",
        fontsize=8.5,
        color=INK_MUTED,
    )


def used_stages(points, keys):
    """The stages that actually carry something in this figure.

    A legend entry for a stage every bar has at zero is an invitation to look
    for it: the XDP applications never touch an skb.
    """
    return [
        stage
        for stage in STAGE_ORDER
        if any(points[key].get(stage, 0.0) > 0.05 for key in keys)
    ]


def readable_on(hex_colour):
    """White or ink on a fill, whichever clears contrast on it."""
    r, g, b = (int(hex_colour[i : i + 2], 16) / 255 for i in (1, 3, 5))
    luminance = 0.2126 * r + 0.7152 * g + 0.0722 * b
    return "#ffffff" if luminance < 0.55 else INK


def legend_for(ax, handles, labels, **kwargs):
    """A legend whose entries keep their real names and survive tikzplotlib.

    `handles` are the actual drawn patches, one per category -- not proxies.
    tikzplotlib matches a legend entry to a patch by the patch's own label
    (see tikzplotlib._patch._is_in_legend), so a Patch built only to stand in
    the legend and never drawn has nothing for it to match: exporting one of
    these figures as .tex produced a legend box with zero entries in it.
    Labelling the real patches fixes that and also sidesteps the reason the
    old proxy trick existed -- matplotlib drops an *auto-detected* label
    starting with an underscore, and half the kernel is called __memcpy or
    _raw_spin_lock, but that rule only applies when legend() goes looking for
    handles on its own; passing handles/labels here explicitly skips it.
    """
    for handle, label in zip(handles, labels):
        handle.set_label(label)
    return ax.legend(handles=list(handles), labels=list(labels), **kwargs)


# ---------------------------------------------------------------------------
# The numbers
# ---------------------------------------------------------------------------
def load_rates():
    """{(application, copies): (Mframes/s out, how busy the core was)}.

    Every point is now measured at its own no-drop rate, so the rate is part of
    the reading: a bar is not "the cost of this mechanism" but "the cost of this
    mechanism at the rate it can actually sustain", and the two differ by more
    than threefold across the applications.
    """
    rates = {}
    for row in csv.DictReader(open(SUMMARY_CSV)):
        key = (row["application"], int(row["configured_copies"]))
        rates[key] = (
            float(row["load_fps"]) / 1e6,
            float(row["datapath_util"]),
        )
    return rates


def load_stages(metric="cycles_per_frame"):
    """{(application, copies): {stage: cycles}} out of cycles_phases.csv."""
    to_stage = {
        phase: stage for stage, phases in STAGES for phase in phases
    }
    points = collections.defaultdict(lambda: collections.Counter())
    for row in csv.DictReader(open(PHASES_CSV)):
        phase = row["phase"]
        if phase == "idle":
            # Entering and leaving a C-state is real time on the core, and it is
            # the cost of the CPU having nothing to do rather than of the packet:
            # cycles.py keeps it out of the per-frame numbers, so it stays out
            # here too.
            continue
        stage = to_stage.get(phase, "other")
        key = (row["application"], int(row["configured_copies"]))
        points[key][stage] += float(row[metric])
    return points


def load_functions(application, top=8):
    """The @top hottest symbols of one application, and everything else folded."""
    rows = [
        row
        for row in csv.DictReader(open(SYMBOLS_CSV))
        if row["application"] == application and row["phase"] != "idle"
    ]
    total = collections.Counter()
    for row in rows:
        total[row["symbol"]] += float(row["cycles_per_frame"])
    hottest = [symbol for symbol, _ in total.most_common(top)]

    points = collections.defaultdict(lambda: collections.Counter())
    for row in rows:
        copies = int(row["configured_copies"])
        symbol = row["symbol"] if row["symbol"] in hottest else "everything else"
        points[copies][symbol] += float(row["cycles_per_frame"])
    return hottest + ["everything else"], points


def points_in_order(points, apps=APPS):
    out = []
    for app_name in apps:
        for copies in sorted(c for a, c in points if a == app_name):
            out.append((app_name, copies))
    return out


def grouped_positions(keys, group_gap=0.8):
    """x for each (application, copies), with a gap between applications."""
    positions = []
    x = 0.0
    previous = None
    for app_name, _copies in keys:
        if previous is not None and app_name != previous:
            x += group_gap
        positions.append(x)
        x += 1.0
        previous = app_name
    return positions


def group_spans(keys, positions):
    spans = collections.OrderedDict()
    for (app_name, _copies), x in zip(keys, positions):
        spans.setdefault(app_name, []).append(x)
    return spans


EMIT_TEX = False


def save(fig, name):
    os.makedirs(FIGURES_DIR, exist_ok=True)
    extensions = ["png", "pdf"]
    for extension in extensions:
        path = os.path.join(FIGURES_DIR, f"{name}.{extension}")
        fig.savefig(path, dpi=200, bbox_inches="tight")
    if EMIT_TEX:
        import tikzplotlib

        tikzplotlib.save(os.path.join(FIGURES_DIR, f"{name}.tex"), figure=fig)
        extensions.append("tex")
    plt.close(fig)
    print(f"  {os.path.join(FIGURES_DIR, name)}." + " / .".join(extensions))


# ---------------------------------------------------------------------------
# 1. the nine points, stacked, absolute
# ---------------------------------------------------------------------------
def figure_stages_absolute(points, apps=APPS, name="stages-absolute", zoom=False):
    keys = points_in_order(points, apps)
    positions = grouped_positions(keys)
    totals = [sum(points[key].values()) for key in keys]
    ceiling = max(totals)

    # 8.6 in. was sized for nine bars; wider as the bar count grows.
    width = max(6.4 if zoom else 8.6, 0.8 * len(keys) + 1.4)
    fig, ax = plt.subplots(figsize=(width, 5.0))
    frame(ax, ylabel="cycles per frame out")

    stages = used_stages(points, keys)
    bottoms = [0.0] * len(keys)
    legend_handles = []
    for stage in stages:
        values = [points[key].get(stage, 0.0) for key in keys]
        bars = ax.bar(
            positions,
            values,
            bottom=bottoms,
            width=0.62,
            color=STAGE_COLOURS[stage],
            edgecolor=SURFACE,
            linewidth=SEGMENT_GAP,
            zorder=2,
        )
        legend_handles.append(bars.patches[0])
        for x, value, bottom in zip(positions, values, bottoms):
            # A value only where the segment can hold it: a label bigger than
            # its own mark is worse than no label at all.
            if value >= 0.055 * ceiling:
                ax.text(
                    x,
                    bottom + value / 2,
                    f"{value:.0f}",
                    ha="center",
                    va="center",
                    fontsize=7.5,
                    color=readable_on(STAGE_COLOURS[stage]),
                    zorder=3,
                )
        bottoms = [b + v for b, v in zip(bottoms, values)]

    for x, total in zip(positions, totals):
        ax.text(
            x,
            total + ceiling * 0.015,
            f"{total:.0f}",
            ha="center",
            va="bottom",
            fontsize=9,
            color=INK,
            fontweight="bold",
        )

    rates = load_rates()
    ax.set_xticks(positions)
    ax.set_xticklabels(
        [f"{copies}\n{rates[key][0]:.1f} M" for key in keys for copies in [key[1]]],
        linespacing=1.5,
    )
    copies_marker(ax)
    ax.set_ylim(0, ceiling * 1.12)
    ax.set_xlim(min(positions) - 0.6, max(positions) + 0.6)

    # The application's name under its own three bars, so the axis carries two
    # levels without a second tick row.
    for app_name, xs in group_spans(keys, positions).items():
        ax.text(
            sum(xs) / len(xs),
            -0.115,
            app_name,
            transform=ax.get_xaxis_transform(),
            ha="center",
            va="top",
            fontsize=10,
            color=INK,
        )

    legend_for(
        ax,
        legend_handles,
        stages,
        loc="upper left",
        bbox_to_anchor=(0.0, -0.17),
        ncol=5,
        fontsize=8.5,
        handlelength=1.0,
        handleheight=1.0,
        columnspacing=1.4,
        labelcolor=INK_SECONDARY,
    )

    titles(
        fig,
        "Where a cloned frame's cycles go"
        if not zoom
        else "Where a cloned frame's cycles go, XDP only",
        "self cycles per frame leaving the machine, by stage of the path. Each "
        "point runs at its own no-drop rate -- the second line of the tick is "
        "the frames a second it sustained. Idle excluded."
        if not zoom
        else "the same numbers without tc-clone, whose column flattens these two. "
        "The second line of each tick is the frames a second that point sustained.",
    )
    fig.subplots_adjust(top=0.86)
    save(fig, name)


# ---------------------------------------------------------------------------
# 2. the same as a share of each point
# ---------------------------------------------------------------------------
def figure_stages_share(points):
    keys = points_in_order(points)
    positions = grouped_positions(keys)

    fig, ax = plt.subplots(figsize=(max(8.6, 0.8 * len(keys) + 1.4), 5.0))
    frame(ax, ylabel="share of the point's cycles")

    totals = [sum(points[key].values()) for key in keys]
    stages = used_stages(points, keys)
    bottoms = [0.0] * len(keys)
    legend_handles = []
    for stage in stages:
        values = [
            100.0 * points[key].get(stage, 0.0) / total
            for key, total in zip(keys, totals)
        ]
        bars = ax.bar(
            positions,
            values,
            bottom=bottoms,
            width=0.62,
            color=STAGE_COLOURS[stage],
            edgecolor=SURFACE,
            linewidth=SEGMENT_GAP,
            zorder=2,
        )
        legend_handles.append(bars.patches[0])
        for x, value, bottom in zip(positions, values, bottoms):
            if value >= 5.5:
                ax.text(
                    x,
                    bottom + value / 2,
                    f"{value:.0f}%",
                    ha="center",
                    va="center",
                    fontsize=7.5,
                    color=readable_on(STAGE_COLOURS[stage]),
                    zorder=3,
                )
        bottoms = [b + v for b, v in zip(bottoms, values)]

    for x, total in zip(positions, totals):
        ax.text(
            x, 101.5, f"{total:.0f} cyc", ha="center", va="bottom", fontsize=8, color=INK
        )

    rates = load_rates()
    ax.set_xticks(positions)
    ax.set_xticklabels(
        [f"{copies}\n{rates[key][0]:.1f} M" for key in keys for copies in [key[1]]],
        linespacing=1.5,
    )
    copies_marker(ax)
    ax.set_ylim(0, 108)
    ax.set_yticks([0, 25, 50, 75, 100])
    ax.set_yticklabels(["0", "25%", "50%", "75%", "100%"])
    ax.set_xlim(min(positions) - 0.6, max(positions) + 0.6)

    for app_name, xs in group_spans(keys, positions).items():
        ax.text(
            sum(xs) / len(xs),
            -0.115,
            app_name,
            transform=ax.get_xaxis_transform(),
            ha="center",
            va="top",
            fontsize=10,
            color=INK,
        )

    legend_for(
        ax,
        legend_handles,
        stages,
        loc="upper left",
        bbox_to_anchor=(0.0, -0.17),
        ncol=5,
        fontsize=8.5,
        handlelength=1.0,
        handleheight=1.0,
        columnspacing=1.4,
        labelcolor=INK_SECONDARY,
    )
    titles(
        fig,
        "What each mechanism spends its cycles on",
        "the same cycles as a share of each point, with the point's total above it; "
        "each point at its own no-drop rate",
    )
    fig.subplots_adjust(top=0.86)
    save(fig, "stages-share")


# ---------------------------------------------------------------------------
# 3. rows instead of columns
# ---------------------------------------------------------------------------
def figure_stages_horizontal(points):
    # barh counts upward from the bottom, so the positions are handed out in
    # reverse: the first application ends up at the top, in the order it has in
    # every other figure.
    keys = points_in_order(points)
    positions = list(reversed(grouped_positions(keys)))
    totals = [sum(points[key].values()) for key in keys]
    ceiling = max(totals)

    fig, ax = plt.subplots(figsize=(9.2, max(5.2, 0.45 * len(keys) + 1.2)))
    frame(ax, xlabel="cycles per frame out", grid_axis="x")

    stages = used_stages(points, keys)
    lefts = [0.0] * len(keys)
    legend_handles = []
    for stage in stages:
        values = [points[key].get(stage, 0.0) for key in keys]
        bars = ax.barh(
            positions,
            values,
            left=lefts,
            height=0.62,
            color=STAGE_COLOURS[stage],
            edgecolor=SURFACE,
            linewidth=SEGMENT_GAP,
            zorder=2,
        )
        legend_handles.append(bars.patches[0])
        for y, value, left in zip(positions, values, lefts):
            if value >= 0.045 * ceiling:
                ax.text(
                    left + value / 2,
                    y,
                    f"{value:.0f}",
                    ha="center",
                    va="center",
                    fontsize=7.5,
                    color=readable_on(STAGE_COLOURS[stage]),
                    zorder=3,
                )
        lefts = [l + v for l, v in zip(lefts, values)]

    for y, total in zip(positions, totals):
        ax.text(
            total + ceiling * 0.012,
            y,
            f"{total:.0f}",
            ha="left",
            va="center",
            fontsize=9,
            color=INK,
            fontweight="bold",
        )

    ax.set_yticks(positions)
    rates = load_rates()
    ax.set_yticklabels(
        [
            f"{app}  ·  {copies} copies  ·  {rates[(app, copies)][0]:.1f} Mfr/s"
            for app, copies in keys
        ]
    )
    ax.set_xlim(0, ceiling * 1.08)
    ax.set_ylim(min(positions) - 0.6, max(positions) + 0.6)

    legend_for(
        ax,
        legend_handles,
        stages,
        loc="upper left",
        bbox_to_anchor=(0.0, -0.13),
        ncol=5,
        fontsize=8.5,
        handlelength=1.0,
        handleheight=1.0,
        columnspacing=1.4,
        labelcolor=INK_SECONDARY,
    )
    titles(
        fig,
        "Where a cloned frame's cycles go",
        "one row per point, each at the no-drop rate that point sustains; "
        "the rate is on the row, the cycles are in it",
    )
    fig.subplots_adjust(top=0.88)
    save(fig, "stages-horizontal")


# ---------------------------------------------------------------------------
# 4. one level down: the functions themselves
# ---------------------------------------------------------------------------
def figure_functions(apps=APPS):
    """The eight hottest symbols of each application, per application.

    Not one chart with a common set: the mechanisms share almost no hot
    function, so a global top eight would be tc-clone's list with the XDP
    columns empty beside it. One panel per application, each with its own eight
    and its own legend, is the same data without that hole -- and the colours
    are per panel, which is why each panel carries its legend directly
    underneath.
    """
    fig, axes = plt.subplots(1, len(apps), figsize=(4.5 * len(apps), 6.4), squeeze=False)
    axes = list(axes[0])
    panels = []
    for app_name in apps:
        symbols, points = load_functions(app_name)
        panels.append((app_name, symbols, points))

    # A y scale per panel, not one across the three. Shared, tc-clone's 1734
    # leaves the two XDP panels as slivers a centimetre tall and the point of
    # the figure -- which function inside each mechanism is the expensive one --
    # cannot be read at all. The total on each column carries the comparison
    # the shared scale would have made, and the axis says which scale it is on.
    for ax, (app_name, symbols, points) in zip(axes, panels):
        ceiling = max(sum(v.values()) for v in points.values())
        frame(ax, ylabel="cycles per frame out" if ax is axes[0] else None)
        copies = sorted(points)
        positions = list(range(len(copies)))
        colours = [STAGE_COLOURS[s] for s in STAGE_ORDER]

        bottoms = [0.0] * len(copies)
        legend_handles = []
        for index, symbol in enumerate(symbols):
            values = [points[c].get(symbol, 0.0) for c in copies]
            bars = ax.bar(
                positions,
                values,
                bottom=bottoms,
                width=0.6,
                color=colours[index % len(colours)],
                edgecolor=SURFACE,
                linewidth=SEGMENT_GAP,
                zorder=2,
            )
            legend_handles.append(bars.patches[0])
            for x, value, bottom in zip(positions, values, bottoms):
                if value >= 0.05 * ceiling:
                    ax.text(
                        x,
                        bottom + value / 2,
                        f"{value:.0f}",
                        ha="center",
                        va="center",
                        fontsize=7,
                        color=readable_on(colours[index % len(colours)]),
                        zorder=3,
                    )
            bottoms = [b + v for b, v in zip(bottoms, values)]

        for x, total in zip(positions, bottoms):
            ax.text(
                x,
                total + ceiling * 0.015,
                f"{total:.0f}",
                ha="center",
                va="bottom",
                fontsize=9,
                color=INK,
                fontweight="bold",
            )

        ax.set_title(app_name, fontsize=11, color=INK, pad=8)
        ax.set_xticks(positions)
        ax.set_xticklabels([f"{c}" for c in copies])
        copies_marker(ax)
        ax.set_ylim(0, ceiling * 1.12)
        ax.set_xlim(-0.6, len(copies) - 0.4)
        legend_for(
            ax,
            legend_handles,
            symbols,
            loc="upper left",
            bbox_to_anchor=(-0.02, -0.14),
            ncol=1,
            fontsize=7.5,
            handlelength=1.0,
            handleheight=1.0,
            labelcolor=INK_SECONDARY,
        )

    titles(
        fig,
        "The eight hottest kernel functions of each mechanism",
        "self cycles per frame out; the ninth entry is every other function of that "
        "point added together. Each panel has its own y scale -- the totals on the "
        "columns are what compares them.",
    )
    fig.subplots_adjust(top=0.84, bottom=0.34, wspace=0.18)
    save(fig, "functions")


# ---------------------------------------------------------------------------
# 5. what actually changed between 8 and 32 copies
# ---------------------------------------------------------------------------
def figure_delta(points, apps=APPS):
    """32 copies minus 8, per stage: the question the sweep was built to ask.

    Diverging, so the sign is the first thing read: one warm hue for what grows,
    one cool for what shrinks, and nothing at the middle. The totals barely move,
    which is the finding -- this is where the little that moves is.
    """
    # Only the applications that have both ends of the sweep: a missing point
    # would otherwise read as zero cycles and draw as a huge change.
    apps = tuple(a for a in apps if (a, 8) in points and (a, 32) in points)
    if not apps:
        print("  delta-8-to-32 skipped: no application has both 8 and 32 copies")
        return
    fig, axes = plt.subplots(
        1, len(apps), figsize=(4.2 * len(apps), 4.4), sharex=True, squeeze=False
    )
    axes = list(axes[0])
    deltas = {}
    for app_name in apps:
        low, high = points[(app_name, 8)], points[(app_name, 32)]
        deltas[app_name] = {
            stage: high.get(stage, 0.0) - low.get(stage, 0.0) for stage in STAGE_ORDER
        }
    span = max(abs(v) for values in deltas.values() for v in values.values())

    for ax, app_name in zip(axes, apps):
        frame(ax, grid_axis="x")
        ax.spines["left"].set_visible(False)
        stages = list(reversed(STAGE_ORDER))
        values = [deltas[app_name][s] for s in stages]
        positions = list(range(len(stages)))
        ax.barh(
            positions,
            values,
            height=0.6,
            color=[DIVERGING_UP if v >= 0 else DIVERGING_DOWN for v in values],
            zorder=2,
        )
        ax.axvline(0, color=BASELINE, linewidth=0.8, zorder=1)
        for y, value in zip(positions, values):
            if abs(value) < 0.02 * span:
                continue
            ax.text(
                value + (0.02 * span if value >= 0 else -0.02 * span),
                y,
                f"{value:+.0f}",
                ha="left" if value >= 0 else "right",
                va="center",
                fontsize=8,
                color=INK_SECONDARY,
            )
        ax.set_yticks(positions)
        ax.set_yticklabels(stages if ax is axes[0] else [])
        ax.set_title(
            f"{app_name}   {sum(points[(app_name, 8)].values()):.0f} → "
            f"{sum(points[(app_name, 32)].values()):.0f} cyc/frame",
            fontsize=10,
            color=INK,
            pad=8,
        )
        ax.set_xlim(-span * 1.35, span * 1.35)
        ax.set_xlabel("change in cycles per frame", color=INK_SECONDARY)

    titles(
        fig,
        "From 8 copies to 32, stage by stage",
        "red is what a frame costs more at 32 copies, blue what it costs less, "
        "each point at the no-drop rate it sustains",
    )
    fig.subplots_adjust(top=0.80, bottom=0.20, wspace=0.12)
    save(fig, "delta-8-to-32")


def main():
    global EMIT_TEX

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--tex",
        action="store_true",
        help="also write each figure as PGFPlots/TikZ via tikzplotlib",
    )
    args = parser.parse_args()

    if args.tex:
        try:
            import tikzplotlib  # noqa: F401
        except ImportError:
            raise SystemExit("--tex needs tikzplotlib: pip install tikzplotlib")
    EMIT_TEX = args.tex

    style()
    if not os.path.exists(PHASES_CSV):
        raise SystemExit(f"{PHASES_CSV} is not there; run cycles.py first")

    points = load_stages()
    apps = present(APPS, points)
    print("Writing figures:")
    figure_stages_absolute(points, apps=apps)
    xdp_apps = present(XDP_APPS, points)
    if xdp_apps:
        figure_stages_absolute(
            points,
            apps=xdp_apps,
            name="stages-xdp-zoom",
            zoom=True,
        )
    figure_stages_share(points)
    figure_stages_horizontal(points)
    figure_functions(apps)
    figure_delta(points, apps)


if __name__ == "__main__":
    main()