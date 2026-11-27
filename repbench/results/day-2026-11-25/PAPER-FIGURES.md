# Le figure dei tre paper, rifatte sul nostro banco

Una tabella per paper: quale figura, il nostro grafico corrispondente, cosa
cambia fra i due, e cosa non si può rifare e perché. Una differenza vale per
tutte e tre: i valori assoluti non sono confrontabili uno a uno.
- I paper girano nel cloud (Onyx), su Tofino2 (Scallop) o su CloudLab con un
  router FastClick (Flexicast).
- Noi giriamo su due server bare metal collegati a 100 Gb/s, con la replica sul
  driver mlx5 di maestrale.

Si confrontano le forme e i rapporti fra le varianti. I numeri dei paper sono
riportati sui grafici come riferimento.

I PDF letti: Flexicast CCR 2025 (UCLouvain), Scallop SIGCOMM'25 camera-ready
(Princeton), Onyx SIGCOMM'25 (NSF PAR), testo estratto con `pdftotext`.

## Flexicast QUIC (CCR 2025)

| figura del paper | nostro grafico | cosa cambia |
|---|---|---|
| **Fig. 5**: throughput ai ricevitori, CPU max della sorgente, ack rate, contro N fino a 1000; 80 Mbps, 1200 B; Baseline UDP, QUIC, FC, FC-5, FC-msg | `flexicast/results/paper-fig5.png` (`scripts/paper_fig5.py`) | N fino a 64. 79 Mbps misurati, il nostro punto più vicino ai loro 80. Al posto del loro router FastClick, la replica sul nodo di fan-out in quattro forme: TC, XDP a copie, gather, broadcast. In più un pannello che il paper non ha: il core del nodo di fan-out. |
| Fig. 7–10: robustezza ai guasti del multicast (SSIM, latenza dei frame, guasti e recuperi) | non rifatte | Misurano il protocollo (fall-back su unicast), non la replica. |

Non misurati: ack rate (non registrato), Baseline UDP, QUIC unicast,
FastClick. Il FastClick richiede il cambio di driver, e Flexicast potrebbe
essere tolto.

## Onyx (SIGCOMM'25)

| figura del paper | nostro grafico | cosa cambia |
|---|---|---|
| **Fig. 5**: CDF della latenza dell'ultimo ricevitore (OML), 100 ricevitori, 5000 msg/s; Onyx, DU, AWS TGW, Jasper | `onyx/results/paper-figs/fig5-oml-cdf.png` (`scripts/paper_figs.py`) | Il loro Onyx a 100 ricevitori è un albero D=2, F=10. Il nostro proxy singolo a N=10 è un suo sottoalbero. La nostra DU a N=64 è la cosa più vicina alla loro riga D=1, F=100 (Tab. 3: 351 µs). Niente AWS TGW né Jasper. |
| **Fig. 7**: CDF della OML con 100 e 1000 ricevitori | lo stesso grafico, pannelli N=10 e N=64 | Non andiamo oltre 64 copie per proxy (il limite di `fc_replicator` è 65). |
| **Fig. 6a**: CDF della delivery window | `onyx/results/paper-figs/fig6a-dws-cdf.png` | La loro è con hold-and-release acceso. La nostra è lo scarto grezzo senza, quello che hold-and-release dovrebbe coprire. |
| **§6.3, throughput**: 350K msg/s da 466 B a F=10 (175K con H=1), limite la banda di uscita della VM; il proxy è il loro DPDK su 7 core (App. D) | `onyx/results/paper-figs/rate-f10.png` | Copie consegnate in funzione del rate offerto, a N=10. Le nostre serie socket e io_uring sono le loro modalità senza DPDK, non la loro baseline di throughput: il DPDK non è misurato (serve il cambio di driver). Il report dice dove si perde in ogni punto. |
| Fig. 6b–c, 8–17: hold-and-release, hedging, ordini, LOQ, sequencer | non rifatte | Sono la parte di equità e ordini di Onyx, spenta nelle nostre run. Non dipendono da come il proxy replica. |

## Scallop (SIGCOMM'25)

| figura del paper | nostro grafico | cosa cambia |
|---|---|---|
| **Fig. 15**: CDF dell'RTT RTP, Scallop (Tofino) contro mediasoup, chiamata a due; 26,8× in mediana, 8,5× al p99 | `scallop/results/paper-figs/fig15-fwdlat-cdf.png` | Latenza in un senso attraverso l'SFU, con mittente e ricevitore in due namespace di grecale: TRex non può misurare mediasoup, perché ne riscrive l'IP ID. XDP 16,4–16,9 µs contro mediasoup 30,2–30,3 µs in mediana (1,8×). Il loro è un RTT fra client WebRTC con Tofino. |
| **Fig. 3–4**: mediasoup su un core, partecipanti aggiunti fino a 150; CPU al 100 % verso 80 | `scallop/results/paper-figs/fig4-capacity.png` | Rate senza perdite su un core contro N: mediasoup 0,23–0,32 Mframes/s (il loro punto di saturazione vale circa 0,21), XDP 2,6–10. Flusso sintetico da TRex, senza client WebRTC. |
| **Fig. 19**: guadagno in riunioni supportate rispetto a un server da 32 core | `scallop/results/paper-figs/fig19-meetings.png` | Derivato: riunioni per core dal rate senza perdite e dai 290 pacchetti/s per partecipante della loro Tab. 1. XDP contro mediasoup sullo stesso core: gather 27–30×, copie 15–21×, broadcast 8–14×. Il loro confronto è contro un server da 32 core. |
| **Fig. 18**: riunioni contemporanee contro partecipanti per riunione | `scallop/results/paper-figs/fig18-meetings.png` | Misurate (26-11), con molte riunioni insieme su un core: un SSRC per partecipante, fino a 32768 flussi nella mappa. Gather e inline 21–26× mediasoup a ogni P; copie e broadcast da 26× a 9,5× e 7,7× a P=66. Massimo per riunione: 66 per le XDP (64 copie + originale), circa 30 per mediasoup su un core. |
| (nostra) CPU contro riunioni | `scallop/results/paper-figs/fig-meet-cpu.png` | Al 10–100 % del massimo. A P=20 una riunione costa a mediasoup il 42 % di un core, a gather e inline l'1,7 %. |
| (nostra) latenza dell'ultimo ricevitore contro N | `scallop/results/paper-figs/fig-oml-n.png` | Come Fig. 15, con N ricevitori. A N=64: XDP 46–58 µs, mediasoup 188 µs in mediana. Il p99 (oltre 115 µs già a N=1, in ogni build) è un fondo della misura, non ancora isolato. |
| Fig. 16–17: rate adaptation e frame rate con perdite | non rifatte | Servono client WebRTC veri. Lo scarto L1T3 è verificato sul filo (copie per pacchetto uguali al modello). |
| Fig. 27: overhead di ritrasmissione di S-LR | non rifatta | Il nostro riscrittore è il loro portato in C, identico su 22 milioni di pacchetti: rifarla vorrebbe dire rigirare il loro modello. |

mediasoup come baseline: 3.32.2, un worker fissato su un core come nel loro
§2.2, alimentato con RTP "plain" (niente ICE/DTLS). Non negozia il dependency
descriptor, quindi non scarta layer: è confrontabile con `sfu-hi`, non con
`sfu-ra`.

## Report per paper

- Flexicast: il grafico ha la sua nota; dati in `flexicast/results/e2e-sweep-2026-11-25*/REPORT.md`.
- Onyx: `onyx/results/paper-figs/REPORT.md`.
- Scallop: `scallop/results/paper-figs/REPORT.md`.
