#!/usr/bin/env python3
"""The Scallop paper's figures (SIGCOMM'25) that concern the SFU data plane, on
our bench, against the same software SFU (mediasoup on one core).

    paper_figs.py <repbench results dir> <out dir> [<results dir of 26-11> [<meet dir name>]]

  fig15-fwdlat-cdf.png   their Fig. 15: CDF of the forwarding latency, two-party
                         call, Scallop (Tofino) against mediasoup (26.8x at the
                         median, 8.5x at p99; RTT between the participants).
                         Ours: one-way latency through the SFU on maestrale,
                         sender and receiver on grecale (sfu-fwdlat-e2e/),
                         interrupt moderation as found and off.
  fig4-capacity.png      their Fig. 3-4: mediasoup on one core saturates (CPU
                         100 %) at ~80 participants in meetings of 10. Ours:
                         no-drop rate on one core against N, the XDP builds and
                         mediasoup; the reference is their saturation point in
                         frames out: 80 participants x 9 copies x 290 packets/s.
  fig19-meetings.png     their Fig. 19: meetings supported, Scallop over a
                         32-core software server (7-210x). Ours: meetings of N+1
                         participants one core sustains, from the no-drop rate
                         and their Table 1 (290 data-plane packets/s per
                         participant), XDP builds against mediasoup.
  fig18-meetings.png     their Fig. 18: maximum concurrent meetings against
                         participants per meeting. Ours measured on one core
                         (repbench/meetbench.py, <res>/meet): many meetings at
                         once, every participant sending 290 packets/s; the
                         derived fig19 numbers beside it, thin.
  fig-meet-cpu.png       the replicating core against meetings hosted, same runs.
  fig-oml-n.png          the latency of the last receiver (Onyx's OML) against
                         N, end to end as fig15 (sfu-fwdlat-e2e-n/), moderation
                         as found and off.
"""
import csv
import os
import sys

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402

ACCENT, GREY, DARK, ORANGE = "#257de0", "#9c9c9c", "#666666", "#f47230"
STYLE = {
    "ms": ("mediasoup, un core", ORANGE, 1.0, None, 2.0),
    "fc": ("replica semplice (fc), a copie", GREY, 1.0, (5, 3), 1.4),
    "sfu-hi": ("SFU XDP a copie", ACCENT, 0.45, None, 1.8),
    "sfu-hi-gather": ("SFU XDP gather", ACCENT, 1.0, None, 2.4),
    "sfu-hi-bcast": ("SFU XDP BPF_F_BROADCAST", GREY, 1.0, (1.5, 2), 1.6),
    "sfu-hi-inline": ("SFU XDP inline", "#0b3d91", 1.0, (7, 2), 2.0),
    "fc-gather": ("replica semplice (fc), gather", GREY, 0.6, (5, 3), 1.2),
    "fc-bcast": ("replica semplice (fc), broadcast", GREY, 0.6, (1.5, 2), 1.2),
}
PER_PARTICIPANT_PPS = 290.06   # their Table 1, data-plane packets/s of one participant


def style(ax):
    ax.grid(color="#e6e6e6", lw=0.8)
    for s in ("top", "right"):
        ax.spines[s].set_visible(False)


def plot_line(ax, v, xs, ys, **kw):
    name, col, alpha, dash, lw = STYLE[v]
    line, = ax.plot(xs, ys, color=col, alpha=alpha, lw=lw, label=name, **kw)
    if dash:
        line.set_dashes(dash)


def ndr_table(res):
    """(variant, n) -> no-drop rate in frames out per second; later dirs win."""
    t = {}
    for d in ("sfu", "sfu-part2", "sfu-ms"):
        path = os.path.join(res, d, "summary.csv")
        if os.path.exists(path):
            for r in csv.DictReader(open(path)):
                t[(r["variant"], int(r["n"]))] = float(r["ndr_frames_pps"])
    return t


def fig15(res, outd):
    d = os.path.join(res, "sfu-fwdlat-e2e")
    if not os.path.isdir(d):
        return
    fig, axes = plt.subplots(1, 2, figsize=(11, 4.4), sharey=True, sharex=True)
    for ax, mode, title in zip(axes, ("default", "off"),
                               ("moderazione degli interrupt come di default", "moderazione spenta")):
        for v in STYLE:
            path = os.path.join(d, f"grid-{v}-{mode}.csv")
            # mediasoup measured again with rtpclock.py's RTCP filter: in the
            # first run its sender reports read as RTP gave nonsense extremes.
            again = os.path.join(res, "sfu-fwdlat-e2e-ms", f"grid-{v}-{mode}.csv")
            if v == "ms" and os.path.exists(again):
                path = again
            if not os.path.exists(path):
                continue
            pts = [(float(r["value"]), float(r["pct"])) for r in csv.DictReader(open(path))
                   if float(r["pct"]) < 100]
            plot_line(ax, v, [p[0] for p in pts], [p[1] for p in pts])
        ax.set_xscale("log")
        ax.set_title(title, fontsize=10)
        ax.set_xlabel("Latenza di inoltro, un senso [µs], scala log")
        style(ax)
    axes[0].set_ylabel("CDF [%]")
    axes[0].legend(fontsize=7.5, frameon=False, loc="lower right")
    fig.suptitle("Scallop, Fig. 15 del paper sul nostro banco: chiamata a due, 300 pacchetti/s da 1200 B",
                 fontsize=10.5, x=0.01, ha="left")
    fig.text(0.01, 0.01, "Paper: RTT RTP fra due partecipanti, Scallop (Tofino2) 26,8× sotto mediasoup in "
             "mediana, 8,5× al p99. Qui un senso solo, mittente e ricevitore in due namespace di grecale,\n"
             "l'SFU su maestrale; il percorso dei due kernel di grecale è lo stesso per tutte le varianti.",
             fontsize=7.5, color=DARK, va="bottom")
    fig.tight_layout(rect=(0, 0.08, 1, 0.94))
    out = os.path.join(outd, "fig15-fwdlat-cdf.png")
    fig.savefig(out, dpi=150)
    print(out)


def fig4(res, outd):
    t = ndr_table(res)
    fig, ax = plt.subplots(figsize=(7.5, 4.6))
    for v in ("ms", "sfu-hi", "sfu-hi-gather", "sfu-hi-bcast", "fc"):
        pts = sorted((n, f) for (vv, n), f in t.items() if vv == v)
        if pts:
            plot_line(ax, v, [p[0] for p in pts], [p[1] / 1e6 for p in pts], marker="o", ms=4)
    ref = 80 * 9 * PER_PARTICIPANT_PPS / 1e6
    ax.axhline(ref, color=ORANGE, lw=0.8, ls=":")
    ax.text(64, ref * 1.08, f"paper: mediasoup satura verso 80 partecipanti ≈ {ref:.2f} Mframes/s",
            fontsize=7.5, color=DARK, ha="right", va="bottom")
    ax.set_xscale("log", base=2)
    ax.set_yscale("log")
    ns = sorted({n for _, n in t})
    ax.set_xticks(ns)
    ax.set_xticklabels([str(n) for n in ns])
    ax.set_xlabel("Ricevitori per flusso (N)")
    ax.set_ylabel("Rate senza perdite, Mframes/s in uscita, scala log")
    style(ax)
    ax.legend(fontsize=7.5, frameon=False, loc="center right")
    fig.suptitle("Scallop, Fig. 3-4 del paper: un core di SFU software contro il data plane XDP",
                 fontsize=10.5, x=0.01, ha="left")
    fig.text(0.01, 0.01, "TRex, flusso AV1 da 1200 B, un core che replica. mediasoup 3.32.2, un worker fissato "
             "su un core come nel loro §2.2, RTP plain:\nnon scarta layer (confronto con sfu-hi). mediasoup a "
             "N=4 e 16 con 0 conferme su 3 (limite superiore); a N=32 e 64 satura già\nalla calibrazione "
             "(10 000 pacchetti/s in ingresso), quindi senza punto.", fontsize=7.5, color=DARK, va="bottom")
    fig.tight_layout(rect=(0, 0.11, 1, 0.94))
    out = os.path.join(outd, "fig4-capacity.png")
    fig.savefig(out, dpi=150)
    print(out)


def fig19(res, outd):
    t = ndr_table(res)
    fig, (ax, ax2) = plt.subplots(2, 1, figsize=(7.5, 6.6), sharex=True)
    meet = {}
    for v in ("ms", "sfu-hi", "sfu-hi-gather", "sfu-hi-bcast"):
        pts = sorted((n, f) for (vv, n), f in t.items() if vv == v)
        # A meeting of N+1 participants: every one of them sends, every stream
        # goes to the other N, so N(N+1) streams of 290 packets/s leave the SFU.
        m = [(n, f / ((n + 1) * n * PER_PARTICIPANT_PPS)) for n, f in pts]
        meet[v] = dict(m)
        if m:
            plot_line(ax, v, [p[0] + 1 for p in m], [p[1] for p in m], marker="o", ms=4)
    for v in ("sfu-hi", "sfu-hi-gather", "sfu-hi-bcast"):
        common = sorted(set(meet.get(v, {})) & set(meet.get("ms", {})))
        if common:
            plot_line(ax2, v, [n + 1 for n in common], [meet[v][n] / meet["ms"][n] for n in common],
                      marker="o", ms=4)
    ax.set_yscale("log")
    ax.set_ylabel("Riunioni su un core, scala log")
    ax2.set_ylabel("× rispetto a mediasoup\nsullo stesso core")
    ax2.set_xscale("log", base=2)
    xs = sorted({n + 1 for v in meet for n in meet[v]})
    ax2.set_xticks(xs)
    ax2.set_xticklabels([str(x) for x in xs])
    ax2.set_xlabel("Partecipanti per riunione (tutti mandano audio e video)")
    for a in (ax, ax2):
        style(a)
    ax.legend(fontsize=7.5, frameon=False, loc="upper right")
    fig.suptitle("Scallop, Fig. 19 del paper: quante riunioni regge un core, data plane XDP contro mediasoup",
                 fontsize=10.5, x=0.01, ha="left")
    fig.text(0.01, 0.01, "Derivato dal rate senza perdite e dalla loro Tab. 1 (290 pacchetti/s di data plane "
             "per partecipante): una riunione di N+1\nfa uscire N(N+1) flussi. Paper: Scallop su Tofino2 7-210× "
             "un server software da 32 core; qui un core contro un core.", fontsize=7.5, color=DARK,
             va="bottom")
    fig.tight_layout(rect=(0, 0.06, 1, 0.95))
    out = os.path.join(outd, "fig19-meetings.png")
    fig.savefig(out, dpi=150)
    print(out)


MEET_VARIANTS = ("ms", "sfu-hi", "sfu-hi-bcast", "sfu-hi-gather", "sfu-hi-inline")


def read_csv(path):
    return list(csv.DictReader(open(path))) if os.path.exists(path) else []


def fig18(res, outd, meet, res2):
    rows = read_csv(os.path.join(res2, meet, "summary.csv"))
    if not rows:
        return
    t = ndr_table(res)
    fig, (ax, ax2) = plt.subplots(2, 1, figsize=(7.5, 7.0), sharex=True,
                                  gridspec_kw={"height_ratios": [2, 1]})
    got = {}
    for v in MEET_VARIANTS:
        pts = sorted((int(r["p"]), float(r["meetings"]), int(r["capped"]) or int(r["trex_short"]))
                     for r in rows if r["variant"] == v)
        if not pts:
            continue
        got[v] = {p: m for p, m, _ in pts}
        plot_line(ax, v, [p for p, _, _ in pts], [m for _, m, _ in pts])
        name, col, alpha, _, _ = STYLE[v]
        for p, m, cap in pts:
            ax.plot([p], [m], marker="^" if cap else "o", ms=6 if cap else 4.5, color=col, alpha=alpha,
                    mfc="white" if cap else col, mew=1.3)
        # The single-stream estimate (fig19), thin: what the measurement is checked against.
        base = {"sfu-hi-inline": None}.get(v, v)
        est = [(n + 1, f / ((n + 1) * n * PER_PARTICIPANT_PPS)) for (vv, n), f in sorted(t.items())
               if vv == base]
        if est:
            ax.plot([e[0] for e in est], [e[1] for e in est], color=col, alpha=0.35 * alpha + 0.1,
                    lw=0.9, ls=":")
    ax.axhline(1, color=DARK, lw=0.8, ls="--")
    ax.text(0.99, 1.1, "una riunione", fontsize=7.5, color=DARK, va="bottom", ha="right",
            transform=ax.get_yaxis_transform())
    ax.axvline(66, color=DARK, lw=0.8, ls="--")
    ax.text(62, 0.55, "limite del driver:\n64 copie + originale\n= 66 partecipanti",
            fontsize=7.5, color=DARK, ha="right", va="center", transform=ax.get_xaxis_transform())
    for v in MEET_VARIANTS[1:]:
        common = sorted(set(got.get(v, {})) & set(got.get("ms", {})))
        if common:
            plot_line(ax2, v, common, [got[v][p] / got["ms"][p] for p in common], marker="o", ms=4)
    ax.set_yscale("log")
    ax.set_ylabel("Riunioni su un core, scala log")
    ax2.set_ylabel("× mediasoup")
    ax2.set_ylim(bottom=0)
    ax2.set_xscale("log")
    xs = sorted({p for v in got for p in got[v]})
    ax2.set_xticks(xs)
    ax2.set_xticklabels([str(x) for x in xs])
    ax2.minorticks_off()
    ax2.set_xlabel("Partecipanti per riunione (tutti mandano, 290 pacchetti/s ciascuno)")
    for a in (ax, ax2):
        style(a)
    ax.legend(fontsize=7.5, frameon=False, loc="upper right")
    fig.suptitle("Scallop, Fig. 18 del paper: riunioni contemporanee che un core regge senza perdite",
                 fontsize=10.5, x=0.01, ha="left")
    fig.text(0.01, 0.01, "Misurate con molte riunioni insieme (un SSRC per partecipante, 290 pacchetti/s "
             "ciascuno, 99,9 % delle copie consegnate). Puntinato:\nla stima dal flusso singolo (fig19). "
             "Triangolo vuoto: al tetto del banco (linea a 100 Gb/s o i 32768 flussi della mappa). "
             "Paper: Scallop\nsu Tofino2 fino a 128K riunioni (NRA), il server software da 32 core in "
             "proporzione; qui un core contro un core.", fontsize=7.5, color=DARK, va="bottom")
    fig.tight_layout(rect=(0, 0.08, 1, 0.95))
    out = os.path.join(outd, "fig18-meetings.png")
    fig.savefig(out, dpi=150)
    print(out)


def fig_meet_cpu(res2, outd, meet):
    rows = read_csv(os.path.join(res2, meet, "cpu.csv"))
    if not rows:
        return
    ps = sorted({int(r["p"]) for r in rows})
    shown = [p for p in (3, 10, 30, 66) if p in ps] or ps[:4]
    fig, axes = plt.subplots(1, len(shown), figsize=(3.6 * len(shown), 4.0), squeeze=False)
    for ax, p in zip(axes[0], shown):
        for v in MEET_VARIANTS:
            pts = sorted((float(r["meetings"]), 100 * (float(r["cpu_rep"]) + (float(r["cpu_sock"])
                          if v == "ms" else 0.0)), float(r["delivery"]) >= 0.999)
                         for r in rows if r["variant"] == v and int(r["p"]) == p)
            if not pts:
                continue
            plot_line(ax, v, [q[0] for q in pts], [q[1] for q in pts])
            name, col, alpha, _, _ = STYLE[v]
            for x, y, ok in pts:
                ax.plot([x], [y], marker="o", ms=4 if ok else 6, color=col, alpha=alpha,
                        mfc=col if ok else "white", mew=1.2)
        ax.set_xscale("log")
        ax.set_ylim(0, max(115, ax.get_ylim()[1]))
        ax.set_title(f"riunioni da {p}", fontsize=9.5)
        ax.set_xlabel("riunioni ospitate (scala log)")
        style(ax)
    axes[0][0].set_ylabel("CPU [% di un core]")
    h, l = axes[0][0].get_legend_handles_labels()
    fig.legend(h, l, fontsize=8, frameon=False, loc="upper center", bbox_to_anchor=(0.5, 0.93), ncol=len(h))
    fig.suptitle("Scallop: CPU contro riunioni ospitate", fontsize=10.5, x=0.01, ha="left")
    fig.text(0.01, 0.01, "Al 10, 25, 50, 75 e 100 % delle riunioni che il core regge; vuoto: copie perse. "
             "XDP: il core che riceve e replica. mediasoup: lo stesso core\n(la ricezione del kernel) più "
             "il core del suo worker, quindi oltre il 100 %. Occupazione = 1 - idle / tempo, da /proc/stat.",
             fontsize=7.5, color=DARK, va="bottom")
    fig.tight_layout(rect=(0, 0.08, 1, 0.86))
    out = os.path.join(outd, "fig-meet-cpu.png")
    fig.savefig(out, dpi=150)
    print(out)


def fig_oml_n(res, outd, d="sfu-fwdlat-e2e-n"):
    rows = read_csv(os.path.join(res, d, "fwdlat_e2e_n.csv"))
    if not rows:
        return
    fig, axes = plt.subplots(2, 2, figsize=(10, 6.6), sharex=True, squeeze=False)
    for c, mode in enumerate(("default", "off")):
        for r_, (metric, lab) in enumerate((("oml_p50_us", "p50"), ("oml_p99_us", "p99"))):
            ax = axes[r_][c]
            for v in MEET_VARIANTS:
                pts = sorted((int(r["n"]), float(r[metric])) for r in rows
                             if r["variant"] == v and r["moderation"] == mode and r.get(metric) not in (None, "", "nan"))
                if pts:
                    plot_line(ax, v, [q[0] for q in pts], [q[1] for q in pts], marker="o", ms=3.5)
                # The first copy of the same packets, thin: how much of the last one's
                # latency is the fan-out rather than the path.
                fm = metric.replace("oml", "first")
                if lab != "p50":
                    continue          # the first copy's p99 is noise around the last's: not drawn
                pts = sorted((int(r["n"]), float(r[fm])) for r in rows
                             if r["variant"] == v and r["moderation"] == mode and r.get(fm) not in (None, "", "nan"))
                if pts:
                    _, col, alpha, _, _ = STYLE[v]
                    ax.plot([q[0] for q in pts], [q[1] for q in pts], color=col, alpha=0.7 * alpha, lw=0.9, ls=":")
            ax.set_xscale("log", base=2)
            xs = sorted({int(r["n"]) for r in rows})
            ax.set_xticks(xs)
            ax.set_xticklabels([str(x) for x in xs])
            ax.set_ylim(bottom=0)
            ax.set_title(f"ultimo ricevitore, {lab}; moderazione {'come trovata' if mode == 'default' else 'spenta'}",
                         fontsize=9.5)
            if c == 0:
                ax.set_ylabel("latenza in un senso [µs]")
            if r_ == 1:
                ax.set_xlabel("ricevitori N (riunione da N+1)")
            style(ax)
    axes[0][0].legend(fontsize=7, frameon=False, loc="upper left")
    fig.suptitle("Scallop: latenza dell'ultimo ricevitore contro N, end-to-end (mittente e ricevitori "
                 "su grecale, SFU su maestrale)", fontsize=10, x=0.01, ha="left")
    fig.text(0.01, 0.01, "Per pacchetto la copia arrivata per ultima (la OML di Onyx), sui pacchetti arrivati "
             "a tutti; puntinato (solo p50): la prima copia. 300 pacchetti/s, 20 s per punto,\ntimestamp del kernel di "
             "grecale. La moderazione è quella di maestrale; quella di grecale non è toccata.",
             fontsize=7.5, color=DARK, va="bottom")
    fig.tight_layout(rect=(0, 0.06, 1, 0.94))
    out = os.path.join(outd, "fig-oml-n.png")
    fig.savefig(out, dpi=150)
    print(out)


def main():
    res, outd = sys.argv[1], sys.argv[2]
    res2 = sys.argv[3] if len(sys.argv) > 3 else res
    meet = sys.argv[4] if len(sys.argv) > 4 else "meet"
    os.makedirs(outd, exist_ok=True)
    fig15(res, outd)
    fig4(res, outd)
    fig19(res, outd)
    fig18(res, outd, meet, res2)
    fig_meet_cpu(res2, outd, meet)
    fig_oml_n(res2, outd)


if __name__ == "__main__":
    main()
