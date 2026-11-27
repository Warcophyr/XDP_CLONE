#!/usr/bin/env python3
"""First and last copy, end to end (day26.sh step 2, scallop/scripts/fwdlat_e2e.py
with the Flexicast replicator in the microbenchmark's five modes): every copy on
its own socket on grecale with the kernel's receive timestamp, so each packet
gives the latency of its first copy, of its last, and the gap between them.

    python3 plot_firstlast.py results/day-2026-11-26/rep-fwdlat-e2e-n [more dirs]

A later directory only fills the points the earlier ones left empty: the 74 B
points redone after rtpclock.py's fix (rep-fwdlat-e2e-n-74fix) take the place of
the empty ones, and its repeats of points that were already good are ignored, so
the figures and the report's tables read the same run. Writes
fig_firstlast_<metric>.png into the first directory.
"""
import csv
import os
import sys

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402

VARIANTS = ["fc", "fc-gather", "fc-inline", "fc-bcast", "tc"]
COLORS = {"fc": "#d62728", "fc-gather": "#9467bd", "fc-inline": "#2ca02c", "fc-bcast": "#ff7f0e",
          "tc": "#1f77b4"}
LABELS = {"fc": "XDP_CLONE_TX", "fc-gather": "XDP_CLONE_TX gather", "fc-inline": "XDP_CLONE_TX inline",
          "fc-bcast": "XDP BPF_F_BROADCAST", "tc": "TC clone"}
MODES = {"default": "moderazione come trovata", "off": "moderazione spenta"}


def load(dirs):
    rows = {}
    for d in dirs:
        p = os.path.join(d, "fwdlat_e2e_n.csv")
        if not os.path.exists(p):
            continue
        for r in csv.DictReader(open(p)):
            if r.get("complete") in (None, "", "0"):
                continue
            rows.setdefault((r["variant"], int(r["n"]), int(r["frame"]), r["moderation"]), r)
    return rows


def fig(rows, metric_pairs, ylabel, title, path):
    frames = sorted({k[2] for k in rows})
    fig, axes = plt.subplots(len(frames), 2, figsize=(12, 3.9 * len(frames)), sharex=True,
                             squeeze=False)
    ns = sorted({k[1] for k in rows})
    for r, frame in enumerate(frames):
        for c, mode in enumerate(MODES):
            ax = axes[r][c]
            for v in VARIANTS:
                for metric, ls, lw, lab in metric_pairs:
                    pts = sorted((n - 1, float(rows[(v, n, frame, mode)][metric])) for n in ns
                                 if (v, n, frame, mode) in rows)
                    if pts:
                        ax.plot([p[0] for p in pts], [p[1] for p in pts], color=COLORS[v], ls=ls, lw=lw,
                                marker="o" if ls == "-" else None, ms=4,
                                label=f"{LABELS[v]}{lab}" if lab is not None else None)
            ax.set_xscale("symlog", linthresh=1, base=2)
            xs = [n - 1 for n in ns]
            ax.set_xticks(xs)
            ax.set_xticklabels([str(x) for x in xs])
            ax.set_ylim(bottom=0)
            ax.grid(True, alpha=0.25)
            ax.set_title(f"{frame} B, {MODES[mode]}", fontsize=10)
            if c == 0:
                ax.set_ylabel(ylabel)
            if r == len(frames) - 1:
                ax.set_xlabel("copie (ricevitori - 1)")
    h, l = axes[0][0].get_legend_handles_labels()
    fig.legend(h, l, loc="lower center", ncol=5, frameon=False, fontsize=8.5)
    fig.suptitle(title, fontsize=11.5)
    fig.text(0.01, 0.065, "Mittente e ricevitori in due namespace di grecale, il replicatore su maestrale "
             "(un core); un socket per copia, timestamp del kernel in ricezione. 1000 pacchetti/s per 10 s, "
             "nessun altro carico (TRex spento).", fontsize=7.5, color="#555")
    fig.tight_layout(rect=(0, 0.1, 1, 0.95))
    fig.savefig(path, dpi=140)
    plt.close(fig)
    print("wrote", path)


def main():
    dirs = sys.argv[1:]
    rows = load(dirs)
    out = dirs[0]
    fig(rows, [("oml_p50_us", "-", 1.9, ""), ("first_p50_us", "--", 1.1, None)],
        "latenza in un senso, p50 (µs)",
        "Prima (tratteggio) e ultima copia (linea) al variare delle copie, p50",
        os.path.join(out, "fig_firstlast_p50.png"))
    fig(rows, [("oml_p99_us", "-", 1.9, ""), ("first_p99_us", "--", 1.1, None)],
        "latenza in un senso, p99 (µs)",
        "Prima (tratteggio) e ultima copia (linea) al variare delle copie, p99",
        os.path.join(out, "fig_firstlast_p99.png"))
    fig(rows, [("win_p50_us", "-", 1.9, ""), ("win_p99_us", ":", 1.1, None)],
        "ultima - prima copia (µs)",
        "Distanza fra la prima e l'ultima copia dello stesso pacchetto: p50 (linea), p99 (punteggiato)",
        os.path.join(out, "fig_firstlast_gap.png"))


if __name__ == "__main__":
    main()
