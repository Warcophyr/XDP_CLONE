#!/usr/bin/env python3
"""The microbenchmark's one-core latency with the probe cloned (day22.sh,
clonedlat.py) against the probe uncloned (the 25-11 core sweep at copies 1, 4
and 16, and the 26-11 control at 0, 2 and 3).

    python3 plot_clonedlat.py results/day-2026-11-26/clonedlat results/day-2026-11-25/coresweep
    python3 plot_clonedlat.py DIR REF <cloned suffix> <uncloned suffix> <tag> [<title note>]

The second form takes the two summaries by their --out-suffix (e.g.
cloned-nospin uncloned-nospin) and writes fig_clonedlat_<tag>_*.png.

fig_clonedlat_p50.png, fig_clonedlat_p99.png: one panel per mode and size, the
cloned probe (every copy's latency: TRex gets copies + 1 timestamped frames per
probe) solid, the uncloned one dashed. fig_clonedlat_all.png: the cloned probe
alone, a line per mode, as fig_1c_lat.png draws the uncloned one.
"""
import glob
import os
import sys

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
import pandas as pd  # noqa: E402

from plot_coresweep import APPS, COLORS, LABELS, SIZES  # noqa: E402

COPIES = [0, 1, 2, 3, 4, 8, 16]
POS = {c: i for i, c in enumerate(COPIES)}     # evenly spaced: 0 has no log


def load(pattern):
    files = glob.glob(pattern)
    if not files:
        return pd.DataFrame()
    d = pd.concat([pd.read_csv(f) for f in files], ignore_index=True)
    d = d[(d.cores == 1) & d.lat_p50.notna()]
    return d.drop_duplicates(["application", "size", "configured_copies"], keep="last")


def axis(ax):
    ax.set_xticks(range(len(COPIES)))
    ax.set_xticklabels([str(c) for c in COPIES])
    ax.set_ylim(bottom=0)
    ax.grid(True, alpha=0.25)


def series(d, app, size, col):
    s = d[(d.application == app) & (d["size"] == size)].sort_values("configured_copies")
    s = s[s.configured_copies.isin(COPIES)]
    return [POS[c] for c in s.configured_copies], list(s[col])


def per_mode(cloned, uncloned, q, path, note=""):
    fig, axes = plt.subplots(len(SIZES), len(APPS), figsize=(16, 6.8), sharex=True, squeeze=False)
    for r, size in enumerate(SIZES):
        for c, app in enumerate(APPS):
            ax = axes[r][c]
            x, y = series(cloned, app, size, f"lat_{q}")
            ax.plot(x, y, color=COLORS[app], lw=2, marker="o", ms=4.5, label="sonda clonata")
            x, y = series(uncloned, app, size, f"lat_{q}")
            ax.plot(x, y, color="#666", lw=1.4, ls="--", marker="s", ms=3.5, label="sonda non clonata")
            axis(ax)
            ax.set_title(f"{LABELS[app]}, {size} B", fontsize=9)
            if c == 0:
                ax.set_ylabel(f"latenza {q} (µs)")
            if r == len(SIZES) - 1:
                ax.set_xlabel("copie")
    # One y-range per row, so the modes compare by eye.
    for r in range(len(SIZES)):
        top = max(a.get_ylim()[1] for a in axes[r])
        for a in axes[r]:
            a.set_ylim(0, top)
    h, l = axes[0][0].get_legend_handles_labels()
    fig.legend(h, l, loc="lower center", ncol=2, frameon=False, fontsize=9)
    fig.suptitle(f"Un core: latenza {q} con la sonda clonata (ogni copia) e non clonata, "
                 f"sotto 500 000 frame/s di carico{note}", fontsize=11.5)
    fig.text(0.01, 0.055, "Sonda a 1000 pacchetti/s; clonata: TRex riceve copie + 1 frame per sonda e "
             "li conta tutti. 3 finestre da 4 s per punto, ogni punto un caricamento del programma.",
             fontsize=7.5, color="#555")
    fig.tight_layout(rect=(0, 0.08, 1, 0.95))
    fig.savefig(path, dpi=140)
    plt.close(fig)
    print("wrote", path)


def overview(cloned, path, note=""):
    fig, axes = plt.subplots(2, len(SIZES), figsize=(12, 7.2), sharex=True, squeeze=False)
    for c, size in enumerate(SIZES):
        for r, q in enumerate(("p50", "p99")):
            ax = axes[r][c]
            for app in APPS:
                x, y = series(cloned, app, size, f"lat_{q}")
                if x:
                    ax.plot(x, y, color=COLORS[app], lw=1.8, marker="o", ms=5, label=LABELS[app])
            axis(ax)
            ax.set_title(f"{size} B, {q}", fontsize=10)
            if c == 0:
                ax.set_ylabel(f"latenza {q} (µs)")
            if r == 1:
                ax.set_xlabel("copie")
    h, l = axes[0][0].get_legend_handles_labels()
    fig.legend(h, l, loc="lower center", ncol=len(APPS), frameon=False, fontsize=9)
    fig.suptitle(f"Un core: latenza della sonda clonata (su tutte le copie) al variare delle copie{note}",
                 fontsize=12)
    fig.text(0.01, 0.06, "Sonda a 1000 pacchetti/s sulla porta clonata, sotto 500 000 frame/s di carico; "
             "moderazione degli interrupt come trovata.", fontsize=7.5, color="#555")
    fig.tight_layout(rect=(0, 0.09, 1, 0.95))
    fig.savefig(path, dpi=140)
    plt.close(fig)
    print("wrote", path)


def main():
    d, ref = sys.argv[1], sys.argv[2]
    if len(sys.argv) > 5:
        csuf, usuf, tag = sys.argv[3:6]
        note = f" ({sys.argv[6]})" if len(sys.argv) > 6 else ""
        cloned = load(os.path.join(d, f"core_sweep_summary_vp-2026-11-26-{csuf}.csv"))
        unc = load(os.path.join(d, f"core_sweep_summary_vp-2026-11-26-{usuf}.csv"))
        for q in ("p50", "p99"):
            per_mode(cloned, unc, q, os.path.join(d, f"fig_clonedlat_{tag}_{q}.png"), note)
        overview(cloned, os.path.join(d, f"fig_clonedlat_{tag}_all.png"), note)
        return
    cloned = load(os.path.join(d, "core_sweep_summary_*clonedprobe*.csv"))
    unc = pd.concat([load(os.path.join(ref, "core_sweep_summary_vp-2026-11-25-f1000-rx130.csv")),
                     load(os.path.join(d, "core_sweep_summary_*uncloned023*.csv"))], ignore_index=True)
    for q in ("p50", "p99"):
        per_mode(cloned, unc, q, os.path.join(d, f"fig_clonedlat_{q}.png"))
    overview(cloned, os.path.join(d, "fig_clonedlat_all.png"))


if __name__ == "__main__":
    main()
