#!/usr/bin/env python3
"""Tables and figures for pass 3 (latcpu.py): latency and CPU per variant,
with interrupt moderation as found ("default") and off, paired.

    python3 report3.py results/night-X/pass3 > results/night-X/pass3/tables.md
    python3 report3.py --out DIR RUN RUN ... > DIR/tables.md

The second form puts several runs (the base/tc/xdp pass and the one of the
other XDP modes, say) in the same tables and figures, written to DIR.

Every number is the mean over the repetitions of a (frame, N, variant, mode,
phase) cell. CPU is the replication core (queue 0's interrupt, alone on its
core) and, for the socket baseline, its user thread's core: busy as
1 - idle/wall-clock, with perf's unhalted reference cycles beside it as the
independent check. pkts/poll and irq/s are queue 0's: many packets per poll
with few interrupts is moderation at work; few per poll at a high interrupt
rate is not.
"""
import os
import sys

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
import pandas as pd  # noqa: E402

ORDER = ["base", "tc", "xdp", "xdp-gather", "xdp-inline", "xdp-bcast"]
COLORS = {"base": "#7f7f7f", "tc": "#1f77b4", "xdp": "#d62728", "xdp-gather": "#9467bd",
          "xdp-inline": "#2ca02c", "xdp-bcast": "#ff7f0e"}
LABELS = {"base": "baseline (socket proxy)", "tc": "TC clone", "xdp": "XDP_CLONE_TX",
          "xdp-gather": "XDP_CLONE_TX gather", "xdp-inline": "XDP_CLONE_TX inline",
          "xdp-bcast": "XDP BPF_F_BROADCAST"}
VARIANTS = ORDER
PHASES = {"lat0": "no load", "latC": "common load (200 kframes/s out)",
          "latH": "half the variant's no-drop rate"}


def f(v, d=1):
    return "—" if pd.isna(v) else f"{v:.{d}f}"


def offered_per_poll(r):
    """Input packets per NAPI poll on queue 0. rx0_packets, which latcpu.py
    divides by the polls, counts only what goes up the stack, so for every
    XDP variant it reads 0; the offered load plus the probe does not depend
    on where the packet ends up."""
    return (r.offered_pps + r.probe_tx / r.window_s) / r.polls_per_s if r.polls_per_s else float("nan")


def tables(m):
    for frame in sorted(m.index.get_level_values("frame").unique()):
        print(f"### {frame} B frames\n")
        for phase in ("latC", "latH", "lat0"):
            print(f"Probe latency p50 / p99 (µs), {PHASES[phase]}: moderation as found → off\n")
            print("| N | " + " | ".join(VARIANTS) + " |")
            print("|---|" + "---|" * len(VARIANTS))
            for n in sorted(m.index.get_level_values("n").unique()):
                cells = []
                for v in VARIANTS:
                    try:
                        a = m.loc[(frame, n, v, "default", phase)]
                        b = m.loc[(frame, n, v, "off", phase)]
                        cells.append(f"{f(a.lat_p50)}/{f(a.lat_p99)} → {f(b.lat_p50)}/{f(b.lat_p99)}")
                    except KeyError:
                        cells.append("—")
                print(f"| {n} | " + " | ".join(cells) + " |")
            print()
        for phase in ("latC", "latH"):
            print(f"CPU, {PHASES[phase]}, moderation as found: replication core busy % "
                  f"(perf ref-cycles %); baseline also its thread's core\n")
            print("| N | " + " | ".join(VARIANTS) + " |")
            print("|---|" + "---|" * len(VARIANTS))
            for n in sorted(m.index.get_level_values("n").unique()):
                cells = []
                for v in VARIANTS:
                    try:
                        a = m.loc[(frame, n, v, "default", phase)]
                        c = f"{f(a.cpu_rep * 100)} ({f(a.ref_rep * 100)})"
                        if v == "base":
                            c += f" + {f(a.cpu_sock * 100)} ({f(a.ref_sock * 100)})"
                        cells.append(c)
                    except KeyError:
                        cells.append("—")
                print(f"| {n} | " + " | ".join(cells) + " |")
            print()
        print("Queue 0 at the common load: packets per poll / interrupts per second, "
              "moderation as found → off. Packets per poll are the offered input rate "
              "(load and probe) over the measured polls per second: the queue's own "
              "packet counter misses everything XDP consumes\n")
        print("| N | " + " | ".join(VARIANTS) + " |")
        print("|---|" + "---|" * len(VARIANTS))
        for n in sorted(m.index.get_level_values("n").unique()):
            cells = []
            for v in VARIANTS:
                try:
                    a = m.loc[(frame, n, v, "default", "latC")]
                    b = m.loc[(frame, n, v, "off", "latC")]
                    cells.append(f"{f(offered_per_poll(a))} / {f(a.irqs_per_s / 1e3)}k → "
                                 f"{f(offered_per_poll(b))} / {f(b.irqs_per_s / 1e3)}k")
                except KeyError:
                    cells.append("—")
            print(f"| {n} | " + " | ".join(cells) + " |")
        print()


def figures(m, outdir):
    paths = []
    frames = sorted(m.index.get_level_values("frame").unique())
    for phase in ("latC", "latH"):
        for col, ylabel, name in (("lat_p50", "probe latency p50 (µs)", "p50"),
                                  ("lat_p99", "probe latency p99 (µs)", "p99"),
                                  ("cpu_rep", "replication core busy (%)", "cpu")):
            fig, axes = plt.subplots(1, len(frames), figsize=(5.4 * len(frames), 3.9), squeeze=False)
            for ax, frame in zip(axes[0], frames):
                for v in VARIANTS:
                    for mode, style in (("default", "-o"), ("off", "--s")):
                        try:
                            d = m.xs((frame, v, mode, phase), level=("frame", "variant", "mode", "phase"))
                        except KeyError:
                            continue
                        d = d.sort_index()
                        y = d[col] * (100 if col == "cpu_rep" else 1)
                        ax.plot(d.index, y, style, color=COLORS[v],
                                label=f"{LABELS[v]}, moderation {'as found' if mode == 'default' else 'off'}",
                                mfc="white" if mode == "off" else COLORS[v])
                ax.set_xscale("log", base=2)
                ax.set_xticks(sorted(m.index.get_level_values("n").unique()))
                ax.get_xaxis().set_major_formatter(matplotlib.ticker.ScalarFormatter())
                if col != "cpu_rep":
                    ax.set_yscale("log")
                ax.set_xlabel("receivers per packet (N)")
                ax.set_ylabel(ylabel)
                ax.set_title(f"{PHASES[phase]} — {frame} B")
                ax.grid(True, alpha=0.3)
            axes[0][0].legend(fontsize=6.5)
            fig.tight_layout()
            p = os.path.join(outdir, f"fig3_{phase}_{name}.png")
            fig.savefig(p, dpi=140)
            plt.close(fig)
            paths.append(p)
    return paths


def read_windows(run):
    """windows.csv, whose rows may be longer than its header: a pass resumed
    with a latcpu.py that records more counters appends rows with extra
    trailing columns (queue 0's raw counter deltas, unused here)."""
    path = os.path.join(run, "windows.csv")
    with open(path) as fh:
        header = fh.readline().strip().split(",")
        width = max(line.count(",") + 1 for line in fh)
    names = header + [f"extra{i}" for i in range(width - len(header))]
    return pd.read_csv(path, names=names, skiprows=1)


def main():
    global VARIANTS
    args = sys.argv[1:]
    out = None
    if "--out" in args:
        i = args.index("--out")
        out = args[i + 1]
        del args[i:i + 2]
        os.makedirs(out, exist_ok=True)
    w = pd.concat([read_windows(r) for r in args], ignore_index=True)
    VARIANTS = [v for v in ORDER if v in set(w["variant"])]
    m = w.groupby(["frame", "n", "variant", "mode", "phase"]).mean(numeric_only=True)
    tables(m)
    for p in figures(m, out or args[0]):
        print(f"![]({os.path.basename(p)})")


if __name__ == "__main__":
    main()
