#!/usr/bin/env python3
"""The Onyx paper's figures (SIGCOMM'25) that concern the multicast tree, on our
two machines.

    paper_figs.py <results dir> <out dir>

<results dir> holds onyx-paper-cdf/ and onyx-paper-rate/ (repbench/day16.sh).

  fig5-oml-cdf.png   their Fig. 5 and 7: CDF of the overall multicast latency
                     (OML: per message, the latency of the last receiver), 5K
                     msgs/s. Their Onyx with 100 receivers is a two-level tree
                     (D=2, F=10); our single proxy at N=10 is one of its subtrees,
                     and du (the root replicating to every receiver with io_uring,
                     their DU) at N=64 is the nearest to their D=1, F=100 row.
  fig6a-dws-cdf.png  their Fig. 6a: CDF of the delivery window -- theirs with
                     hold-and-release on, ours without: the raw spread that
                     hold-and-release would have to cover.
  rate-f10.png       their Section 6.3 throughput: 350K msgs/s of 466 B at F=10
                     (175K with proxy hedging), limited by the VM's 16 Gb/s egress.
                     Ours: delivered fraction against the offered rate, N=10.

The percentile grids of the three repetitions are combined by the median at
each percentile.
"""
import csv
import glob
import os
import statistics as st
import sys

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402

ACCENT, GREY, DARK, ORANGE = "#257de0", "#9c9c9c", "#666666", "#f47230"
STYLE = {  # name, colour, alpha, dash, width
    "socket": ("loro proxy, socket", DARK, 1.0, (6, 3), 1.6),
    "iouring": ("loro proxy, io_uring", DARK, 1.0, (9, 3, 2, 3), 1.6),
    "du": ("DU: la radice replica (io_uring)", ORANGE, 1.0, None, 1.6),
    "tc": ("TC sul proxy", GREY, 1.0, None, 1.6),
    "xdp": ("XDP_CLONE_TX a copie", ACCENT, 0.45, None, 1.8),
    "xdp-gather": ("XDP_CLONE_TX gather", ACCENT, 1.0, None, 2.4),
    "xdp-bcast": ("BPF_F_BROADCAST", GREY, 1.0, (1.5, 2), 1.6),
}
PCTS_SHOWN = [p for p in range(0, 101)] + [99.5, 99.9]


def grids(res, n):
    """variant -> metric -> [(pct, value)], median over repetitions."""
    out = {}
    for d in glob.glob(os.path.join(res, "onyx-paper-cdf", f"*-{n}-5000-*")):
        if not os.path.isdir(d) or not os.path.exists(os.path.join(d, "cdf.csv")):
            continue
        v = os.path.basename(d).rsplit("-", 3)[0]
        for r in csv.DictReader(open(os.path.join(d, "cdf.csv"))):
            out.setdefault(v, {}).setdefault(r["metric"], {}).setdefault(float(r["pct"]), []).append(
                float(r["value"]))
    return {v: {m: sorted((p, st.median(vals)) for p, vals in g.items()) for m, g in ms.items()}
            for v, ms in out.items()}


def ok_runs(res, n):
    """variant -> True if every repetition delivered every message."""
    ok = {}
    path = os.path.join(res, "onyx-paper-cdf", "runs.csv")
    for r in csv.DictReader(open(path)):
        # A run whose stats are incomplete (a receiver process of theirs crashed:
        # tc, N=64, rep 3 segfaulted after MAC collection) has no grid and is not
        # in the curve; it says nothing about losses.
        if r["n"] == str(n) and "stats" not in r["why"]:
            ok[r["variant"]] = ok.get(r["variant"], True) and r["ok"] == "1"
    return ok


def style(ax):
    ax.grid(color="#e6e6e6", lw=0.8)
    for s in ("top", "right"):
        ax.spines[s].set_visible(False)


def cdf_figure(res, metric, xlabel, title, note, out, logx=True):
    fig, axes = plt.subplots(1, 2, figsize=(11, 4.6), sharey=True, sharex=True)
    for ax, n in zip(axes, (10, 64)):
        g, ok = grids(res, n), ok_runs(res, n)
        for v, (name, col, alpha, dash, lw) in STYLE.items():
            if v not in g or metric not in g[v]:
                continue
            # Up to p99.9: the maximum is one message and stretches the axis.
            pts = [(val, p) for p, val in g[v][metric] if p < 100]
            xs = [max(x, 0.5) for x, _ in pts]
            line, = ax.plot(xs, [p for _, p in pts], color=col, alpha=alpha, lw=lw,
                            label=name + ("" if ok.get(v, True) else " (con perdite)"))
            if dash:
                line.set_dashes(dash)
        ax.set_title(f"F = N = {n} ricevitori per proxy", fontsize=10)
        if logx:
            ax.set_xscale("log")
        ax.set_xlabel(xlabel)
        style(ax)
    axes[0].set_ylabel("CDF [%]")
    axes[0].legend(fontsize=7.5, frameon=False, loc="lower right")
    fig.suptitle(title, fontsize=10.5, x=0.01, ha="left")
    fig.text(0.01, 0.01, note, fontsize=7.5, color=DARK, va="bottom")
    fig.tight_layout(rect=(0, 0.07, 1, 0.95))
    fig.savefig(out, dpi=150)
    print(out)


def rate_figure(res, out):
    rows = list(csv.DictReader(open(os.path.join(res, "onyx-paper-rate", "runs.csv"))))
    fig, ax = plt.subplots(figsize=(7.5, 4.4))
    for v, (name, col, alpha, dash, lw) in STYLE.items():
        pts = sorted((int(r["rate"]), 100.0 * int(r["recv_sum"] or 0) / (10 * int(r["messages_sent"] or 1)))
                     for r in rows if r["variant"] == v and r["messages_sent"])
        if not pts:
            continue
        line, = ax.plot([p[0] / 1e3 for p in pts], [p[1] for p in pts], color=col, alpha=alpha, lw=lw,
                        marker="o", ms=4, label=name)
        if dash:
            line.set_dashes(dash)
    for x, lab in ((350, "paper: 350K (H=0)"), (175, "paper: 175K (H=1)")):
        ax.axvline(x, color=GREY, lw=0.8, ls=":")
        ax.text(x, 101.5, lab, fontsize=7.5, color=DARK, ha="center")
    ax.set_xlabel("Messaggi offerti dalla radice [migliaia/s], 466 B, F = 10")
    ax.set_ylabel("Copie consegnate [%]")
    ax.set_ylim(0, 104)
    style(ax)
    ax.legend(fontsize=7.5, frameon=False, loc="lower left")
    fig.suptitle("Onyx, rate massimo a F = 10: quante copie arrivano al crescere dei messaggi/s",
                 fontsize=10.5, x=0.01, ha="left")
    fig.text(0.01, 0.01, "Paper: 350K msgs/s, il limite è l'egress di 16 Gb/s della VM (c2d-highcpu-8, GCP). "
             "Qui una ripetizione da 5 s per punto.\nLoro proxy: perde nel buffer del suo socket su maestrale. "
             "A 500K copie e gather sono limitati dai ricevitori di grecale (RcvbufErrors, core di maestrale "
             "al 40-79 %);\nil broadcast satura il core. Un ricevitore di Onyx regge circa 495K msgs/s "
             "(onyx-paper-root).", fontsize=7.5, color=DARK, va="bottom")
    fig.tight_layout(rect=(0, 0.11, 1, 0.94))
    fig.savefig(out, dpi=150)
    print(out)


def rate_cpu_figure(res, out):
    """The core that replicates on maestrale (queue 0's, perf ref-cycles busy
    share) against the offered rate, the same runs as rate-f10.png. A hollow
    marker is a run that lost copies: past that point the core's share no
    longer says what the rate costs. Their proxy (socket, io_uring) replicates
    in user space, not on this core: its process is left out because 2-3 of its
    cores are order threads spinning idle in every variant, XDP included."""
    rows = list(csv.DictReader(open(os.path.join(res, "onyx-paper-rate", "runs.csv"))))
    fig, ax = plt.subplots(figsize=(7.5, 4.4))
    for v, (name, col, alpha, dash, lw) in STYLE.items():
        pts = sorted((int(r["rate"]), 100.0 * float(r["rep_cpu_frac"]),
                      int(r["recv_sum"] or 0) >= 0.999 * 10 * int(r["messages_sent"] or 1))
                     for r in rows if r["variant"] == v and r["rep_cpu_frac"])
        if not pts:
            continue
        xs, ys = [p[0] / 1e3 for p in pts], [p[1] for p in pts]
        line, = ax.plot(xs, ys, color=col, alpha=alpha, lw=lw, label=name)
        if dash:
            line.set_dashes(dash)
        for x, y, ok in zip(xs, ys, [p[2] for p in pts]):
            ax.plot([x], [y], marker="o", ms=5 if ok else 7, color=col, alpha=alpha,
                    mfc=col if ok else "white", mew=1.4)
    ax.set_xlabel("Messaggi offerti dalla radice [migliaia/s], 466 B, F = 10")
    ax.set_ylabel("Core di maestrale che replica [% occupato]")
    ax.set_ylim(0, 105)
    style(ax)
    ax.legend(fontsize=7.5, frameon=False, loc="upper left")
    fig.suptitle("Onyx, F = 10: CPU del core che replica al crescere dei messaggi/s",
                 fontsize=10.5, x=0.01, ha="left")
    fig.text(0.01, 0.01, "Pieno: tutte le copie consegnate; vuoto: copie perse. perf ref-cycles sul core "
             "della coda 0, una ripetizione da 5 s per punto.\nLoro proxy (socket, io_uring): replica in user "
             "space, su questo core c'è solo la ricezione del kernel; il loro processo non è mostrato\n(2-3 core "
             "di thread degli ordini che girano a vuoto in ogni variante).", fontsize=7.5, color=DARK,
             va="bottom")
    fig.tight_layout(rect=(0, 0.11, 1, 0.94))
    fig.savefig(out, dpi=150)
    print(out)


def main():
    res, outd = sys.argv[1], sys.argv[2]
    os.makedirs(outd, exist_ok=True)
    cdf_figure(res, "oml", "Overall multicast latency [µs], scala log",
               "Onyx, Fig. 5/7 del paper sul nostro banco: latenza dell'ultimo ricevitore, 5000 msgs/s",
               "Paper (100 ricevitori, albero D=2 F=10, AWS): mediana Onyx 129 µs, DU 254 µs, AWS TGW 228 µs; "
               "Tab. 3: D=1 F=10 66 µs, D=1 F=100 351 µs.\nQui bare metal a 100 Gb/s, un solo proxy, "
               "radice e ricevitori su grecale; mediana di 3 ripetizioni da 20 s per percentile.",
               os.path.join(outd, "fig5-oml-cdf.png"))
    cdf_figure(res, "dws", "Delivery window [µs], scala log",
               "Onyx, Fig. 6a del paper sul nostro banco: scarto fra il primo e l'ultimo ricevitore, 5000 msgs/s",
               "Paper: con hold-and-release la DWS resta ≤ 1 µs fino al 92° percentile (H=2). "
               "Qui senza hold-and-release: lo scarto grezzo che hold-and-release dovrebbe coprire.",
               os.path.join(outd, "fig6a-dws-cdf.png"))
    if os.path.exists(os.path.join(res, "onyx-paper-rate", "runs.csv")):
        rate_figure(res, os.path.join(outd, "rate-f10.png"))
        rate_cpu_figure(res, os.path.join(outd, "rate-f10-cpu.png"))


if __name__ == "__main__":
    main()
