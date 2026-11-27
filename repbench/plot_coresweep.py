#!/usr/bin/env python3
"""Plots of the microbenchmark's core sweep (results/day-2026-11-25/coresweep):
the actions alone, 1/4/8/16 cores, copies 1/4/16, 64 and 1400 B.

    python3 plot_coresweep.py results/day-2026-11-25/coresweep

Reads the two files the REPORT there calls valid: core_sweep_summary_vp-
2026-11-25-f1000-rx130.csv (rate and latency; the f1000 file without rx130 is
the first pass, with the script's 45 Mpps cap) and cpu_usage_summary.csv (perf
ref-cycles at each point's no-drop rate: the busy share does not miss softirq on
an idle core the way /proc/stat does). Writes fig_cs_*.png next to them.
"""
import os
import sys

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
import pandas as pd  # noqa: E402

# The same colours and names as plot.py and report3.py, so a mode looks the
# same in every report.
APPS = ["xdp-clone", "gather-xdp-clone", "inline-xdp-clone", "xdp-bpf-f-broadcast", "tc-clone"]
COLORS = {"xdp-clone": "#d62728", "gather-xdp-clone": "#9467bd", "inline-xdp-clone": "#2ca02c",
          "xdp-bpf-f-broadcast": "#ff7f0e", "tc-clone": "#1f77b4"}
LABELS = {"xdp-clone": "XDP_CLONE_TX", "gather-xdp-clone": "XDP_CLONE_TX gather",
          "inline-xdp-clone": "XDP_CLONE_TX inline", "xdp-bpf-f-broadcast": "XDP BPF_F_BROADCAST",
          "tc-clone": "TC clone"}
CORES = [1, 4, 8, 16]
COPIES = [1, 4, 16]
SIZES = [64, 1400]


def grid(df, ycol, ylabel, title, path, ylim0=True, hollow=None, extra=None, logy=False):
    fig, axes = plt.subplots(len(SIZES), len(COPIES), figsize=(13, 7.4), sharex=True, squeeze=False)
    for r, size in enumerate(SIZES):
        for c, copies in enumerate(COPIES):
            ax = axes[r][c]
            sub = df[(df["size"] == size) & (df.configured_copies == copies)]
            for app in APPS:
                s = sub[sub.application == app].sort_values("cores")
                if s.empty:
                    continue
                ax.plot(s.cores, s[ycol], color=COLORS[app], lw=1.8, marker="o", ms=5,
                        label=LABELS[app])
                if hollow is not None:
                    h = s[s[hollow] == True]  # noqa: E712
                    ax.plot(h.cores, h[ycol], ls="none", marker="o", ms=9, mfc="white",
                            mec=COLORS[app], mew=1.6)
            if extra:
                extra(ax, size, copies)
            ax.set_xscale("log", base=2)
            ax.set_xticks(CORES)
            ax.set_xticklabels([str(x) for x in CORES])
            if logy:
                ax.set_yscale("log")
            elif ylim0:
                ax.set_ylim(bottom=0)
            ax.grid(True, alpha=0.25)
            ax.set_title(f"{size} B, {copies} {'copia' if copies == 1 else 'copie'} "
                         f"(fan-out {copies + 1})", fontsize=10)
            if r == len(SIZES) - 1:
                ax.set_xlabel("core che servono le code")
            if c == 0:
                ax.set_ylabel(ylabel)
    h, l = axes[0][0].get_legend_handles_labels()
    fig.legend(h, l, loc="lower center", ncol=len(APPS), frameon=False, fontsize=9)
    fig.suptitle(title, fontsize=12)
    fig.tight_layout(rect=(0, 0.05, 1, 0.96))
    fig.savefig(path, dpi=140)
    plt.close(fig)
    print("wrote", path)


def bars(df, ycol, ylabel, title, path, hollow=None, logy=False, marks=None, note=None, ref=None):
    """One core: a group of bars per copy count, one bar per mode, value on top.
    hollow: a boolean column, drawn hatched (the rate at a ceiling the core does
    not set); marks: a second column drawn as a tick on each bar (p99 over p50)."""
    fig, axes = plt.subplots(1, len(SIZES), figsize=(13, 4.6), squeeze=False)
    w = 0.16
    for ax, size in zip(axes[0], SIZES):
        sub = df[df["size"] == size]
        for k, app in enumerate(APPS):
            for g, copies in enumerate(COPIES):
                r = sub[(sub.application == app) & (sub.configured_copies == copies)]
                if r.empty:
                    continue
                r = r.iloc[0]
                x = g + (k - 2) * (w + 0.01)
                y = r[ycol]
                hat = hollow is not None and bool(r[hollow] == True)  # noqa: E712
                ax.bar(x, y, w, color="white" if hat else COLORS[app], edgecolor=COLORS[app],
                       hatch="////" if hat else None, lw=1.2, label=LABELS[app] if g == 0 else None)
                top = y
                if marks is not None:
                    ax.plot([x - w / 2, x + w / 2], [r[marks]] * 2, color="#222", lw=1.6)
                    top = max(y, r[marks])
                fmt = f"{y:.0f}" if y >= 100 else f"{y:.1f}"
                if marks is not None:
                    fmt = f"{y:.0f} / {r[marks]:.0f}"
                ax.text(x, top * (1.08 if logy else 1.0) + (0 if logy else 0.01 * ax.get_ylim()[1]),
                        fmt, ha="center", va="bottom", fontsize=6.5, rotation=90)
        if ref and size in ref:
            ax.axhline(ref[size][0], color="#555", ls="--", lw=1)
            ax.text(2.45, ref[size][0], ref[size][1], fontsize=8, color="#555", va="bottom", ha="right")
        ax.set_xticks(range(len(COPIES)))
        ax.set_xticklabels([f"{c} {'copia' if c == 1 else 'copie'}\n(fan-out {c + 1})" for c in COPIES])
        if logy:
            ax.set_yscale("log")
        else:
            ax.set_ylim(0, ax.get_ylim()[1] * 1.12)
        ax.grid(True, axis="y", alpha=0.25)
        ax.set_title(f"{size} B", fontsize=10)
        ax.set_ylabel(ylabel)
    h, l = axes[0][0].get_legend_handles_labels()
    fig.legend(h, l, loc="lower center", ncol=len(APPS), frameon=False, fontsize=9)
    fig.suptitle(title, fontsize=12)
    if note:
        fig.text(0.01, 0.075, note, fontsize=7.5, color="#555")
    fig.tight_layout(rect=(0, 0.12 if note else 0.07, 1, 0.95))
    fig.savefig(path, dpi=140)
    plt.close(fig)
    print("wrote", path)


def lat_vs_copies(df, path):
    """One core: the probe's latency against the copies, a line per mode; p50
    on top, p99 below, 64 and 1400 B side by side."""
    fig, axes = plt.subplots(2, len(SIZES), figsize=(12, 7.2), sharex=True, squeeze=False)
    for c, size in enumerate(SIZES):
        sub = df[df["size"] == size]
        for r, q in enumerate(("p50", "p99")):
            ax = axes[r][c]
            for app in APPS:
                s_ = sub[sub.application == app].sort_values("configured_copies")
                if s_.empty:
                    continue
                ax.plot(s_.configured_copies, s_[f"lat_{q}"], color=COLORS[app], lw=1.8,
                        marker="o", ms=5, label=LABELS[app])
            ax.set_xscale("log", base=2)
            ax.set_xticks(COPIES)
            ax.set_xticklabels([f"{x}\n(fan-out {x + 1})" for x in COPIES])
            ax.set_xlim(0.8, 20)
            ax.set_ylim(bottom=0)
            ax.grid(True, alpha=0.25)
            ax.set_title(f"{size} B, {q}", fontsize=10)
            if c == 0:
                ax.set_ylabel(f"latenza {q} della sonda (µs)")
            if r == 1:
                ax.set_xlabel("copie")
    h, l = axes[0][0].get_legend_handles_labels()
    fig.legend(h, l, loc="lower center", ncol=len(APPS), frameon=False, fontsize=9)
    fig.suptitle("Un core: latenza di una sonda non clonata sotto 500 000 frame/s, al variare delle copie",
                 fontsize=12)
    fig.text(0.01, 0.06, "Moderazione degli interrupt come trovata: per TC la moderazione adattiva si alza "
             "(conta i pacchetti che salgono nello stack), per XDP no; i valori di TC ne sono gonfiati.",
             fontsize=7.5, color="#555")
    fig.tight_layout(rect=(0, 0.09, 1, 0.95))
    fig.savefig(path, dpi=140)
    plt.close(fig)
    print("wrote", path)


def single_core(d, ndr, lat, cpu):
    """The one-core column of the sweep, where the modes separate: every mode
    saturates the core at its no-drop rate (98-100 % at 64 B)."""
    n1, l1, c1 = (x[x.cores == 1].copy() for x in (ndr, lat, cpu))
    n1["at_line"] = n1.ndr_capped == True  # noqa: E712
    bars(n1, "ndr_rx_mpps", "Mframes/s in uscita",
         "Un core: rate senza perdite (tratteggio: alla linea)",
         os.path.join(d, "fig_1c_ndr.png"), hollow="at_line", ref={1400: (8.8, "linea 100 Gb/s")})
    # Input packets/s: what one core takes in, before the copies.
    bars(n1, "ndr_tx_mpps", "Mpps in ingresso",
         "Un core: pacchetti in ingresso al rate senza perdite (tratteggio: uscita alla linea)",
         os.path.join(d, "fig_1c_ndr_in.png"), hollow="at_line")
    # Cycles per frame out: busy share x the core's clock / frames out. The
    # loader's busy loop is on another CPU and not counted (REPORT, item 5).
    c1["cyc_per_frame"] = (c1.queue_busy_mean_pct / 100.0 * c1.queue_clock_ghz * 1e3
                           / c1.measured_rx_mpps)
    bars(c1, "cyc_per_frame", "cicli per frame in uscita (scala log)",
         "Un core: cicli del core per frame in uscita, al rate senza perdite",
         os.path.join(d, "fig_1c_cycles.png"), hollow="at_ceiling", logy=True,
         note="perf ref-cycles sul core della coda × il suo clock, diviso i frame in uscita "
              "(cpu_usage_summary.csv). Tratteggio: uscita alla linea, il core non è saturo e il suo "
              "clock scende (1,7-2,6 GHz invece di 3,7),\nquindi i cicli per frame sono più bassi anche "
              "per quello. Il ciclo `while (1);` dei loader del driver clone gira su un'altra CPU e non "
              "è contato.")
    lat_vs_copies(l1, os.path.join(d, "fig_1c_lat.png"))


def main():
    d = sys.argv[1]
    s = pd.read_csv(os.path.join(d, "core_sweep_summary_vp-2026-11-25-f1000-rx130.csv"))
    ndr = s[s.ndr_rx_mpps.notna()].copy()
    lat = s[s.lat_p50.notna()].copy()
    cpu = pd.read_csv(os.path.join(d, "cpu_usage_summary.csv"))
    # A point whose rate sits at a ceiling the core does not set -- the line at
    # 1400 B, maestrale's transmit ceiling (42-55 Mframes/s) at 64 B -- says
    # nothing about what a frame costs: its cores are busy less because the rate
    # stops, not because the mode is cheaper. Drawn hollow in the CPU plots.
    keys = ["cores", "application", "size", "configured_copies"]
    cpu = cpu.merge(ndr[keys + ["ndr_capped"]], on=keys, how="left")
    cpu["at_ceiling"] = ((cpu.ndr_capped == True)  # noqa: E712
                         | ((cpu["size"] == 64) & (cpu.measured_rx_mpps >= 42))
                         | ((cpu["size"] == 1400) & (cpu.measured_rx_mpps >= 8.4)))

    def ceilings(ax, size, copies):
        if size == 1400:
            ax.axhline(8.8, color="#555", ls="--", lw=1)
            ax.text(15.5, 8.6, "linea 100 Gb/s", fontsize=8, color="#555", va="top", ha="right")
        else:
            ax.axhspan(42, 55, color="#999", alpha=0.15, lw=0)
            ax.text(1.05, 41, "tetto TX di maestrale (42–55)", fontsize=8, color="#555",
                    va="top")

    grid(ndr, "ndr_rx_mpps", "Mframes/s in uscita",
         "Rate senza perdite in funzione dei core (cerchio vuoto: alla linea)",
         os.path.join(d, "fig_cs_ndr.png"), hollow="ndr_capped", extra=ceilings)

    # Busy share of the queue cores, at each point's no-drop rate.
    grid(cpu, "queue_busy_mean_pct", "% occupato (media dei core di coda)",
         "CPU dei core di coda al rate senza perdite (perf ref-cycles; vuoto: rate a un tetto "
         "che non è la CPU)",
         os.path.join(d, "fig_cs_cpu_busy.png"), hollow="at_ceiling")

    # Frames out per busy core: the rate divided by the cores' busy share. The
    # other CPUs are left out on purpose: in the clone driver's three modes they
    # hold the loader's `while (1);`, a core of nothing (REPORT, item 5).
    cpu["mfps_per_core"] = cpu.measured_rx_mpps / (cpu.cores * cpu.queue_busy_mean_pct / 100.0)
    grid(cpu, "mfps_per_core", "Mframes/s in uscita per core occupato",
         "Frame in uscita per core occupato, al rate senza perdite (vuoto: rate a un tetto "
         "che non è la CPU)",
         os.path.join(d, "fig_cs_cpu_eff.png"), hollow="at_ceiling")

    for q in ("p50", "p99"):
        grid(lat, f"lat_{q}", f"latenza {q} della sonda (µs)",
             f"Latenza {q} di una sonda non clonata sotto 500 000 frame/s per core "
             f"(moderazione come trovata)",
             os.path.join(d, f"fig_cs_lat_{q}.png"), logy=(q == "p99"))

    single_core(d, ndr, lat, cpu)


if __name__ == "__main__":
    main()
