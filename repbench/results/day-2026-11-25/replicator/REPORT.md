# Nodo replicatore: sei modi di fare le N copie

25–26-11-2026. Il nodo che riceve un datagramma e ne manda N copie, uguali
tranne che negli header: il router FastClick di Flexicast QUIC, il proxy di
Onyx. Stesso banco del report della notte (`../../night-2026-11-24/REPORT.md`,
§6–7): TRex su grecale, maestrale replica su un core solo (coda 0, cpu 5),
un flusso verso `192.168.101.1:4433`.

Grafici e tabelle in questa cartella:
- `fig_ndr_frames.png` e `fig_ndr_input.png` (`plot.py --out replicator
  ../night-2026-11-24/pass2:base,tc modes`);
- `tables3.md` e `fig3_*.png` (`report3.py --out replicator pass3
  pass3-modes`).

I `fig_lat*.png` di `plot.py` sono la sonda delle ricerche NDR, con la sola
moderazione trovata. Per la latenza valgono i `fig3_*`.

**In breve.**
- **Rate senza perdite su un core.** A N=64 l'inline regge 17,4 Mframes/s da
  466 B: 12× il TC, 27× il proxy socket, 5,2× la build a copie. Il gather è
  poco sotto (16,5). A 1300 B gather e inline toccano il link da N=2 (9,25
  Mframes/s, 98 Gb/s) con il core al 55–60 % a N=64.
- **Le copie per pagina calano con N**: circa 6–7 Mframes/s fino a N=16,
  3,3–3,5 a N=64. Le pagine condivise salgono con N, perché il costo per frame
  scende.
- **BPF_F_BROADCAST** costa più delle copie del driver:
  - 2,75–4,4 Mframes/s da N=2 in su;
  - il 48–87 % della build a copie (il 38 % a 466 B N=16, contro la cella
    anomala delle copie);
  - resta 2,0–2,4× il TC.
- **Latenza: la domanda aperta della notte è chiusa.** I 50–250 µs di TC e
  socket a carico comune vengono dalla moderazione delle interruzioni. Con la
  moderazione spenta il TC scende a 5–14 µs, come XDP. Il proxy socket scende a
  21–41 µs a N ≤ 4, che è il suo passaggio in user space.
- **CPU a carico comune** (200 kframes/s in uscita, N=64, 466 B): core che
  replica al 2,6 % con gather e inline, 3,4 % con le copie, 6,8 % con il
  broadcast, 11 % con il TC. Il proxy socket sta all'1,9 %, più il 31,5 % del
  suo thread.

## Varianti e provenienza

| variante | chi fa le copie | run |
|---|---|---|
| socket | `sockproxy`: `recvmmsg`, poi `sendmmsg` verso N, un thread su cpu 6 | notte, passata 2 (il report della notte media le due passate: differenze ≤ 0,14 Mframes/s) |
| TC | `fc_tc`, `bpf_clone_redirect` iterativo sull'ingress | notte, passata 2 |
| XDP a copie | `XDP_CLONE_TX`: una pagina e un memcpy per copia | `modes/` |
| gather | `XDP_CLONE_TX`, la pagina dell'originale condivisa; l'header di ogni copia passa dal descrittore, copiato dal driver in un anello di header (un WQEBB per WQE) | `modes/` |
| inline | lo stesso, con l'header inline nel WQE (due WQEBB) | `modes/` |
| broadcast | kernel stock: `bpf_redirect_map(BPF_F_BROADCAST)` su una devmap, `xdpf_clone` (pagina e memcpy) per copia, header riscritto da un programma devmap egress | `modes/` |

† **N=1 non clona.**
- La build a copie fa un solo `XDP_TX`, il TC un solo `bpf_redirect`, il
  broadcast un `XDP_TX` (`fc_replicator.bpf.c`).
- Gather e inline timbrano comunque il descrittore, perché non scrivono mai nel
  pacchetto. Per questo a N=1 sono sotto la build a copie (7,9–8,3 contro
  9,25–10): pagano il descrittore senza copie da risparmiare.

**Due driver.**
- La notte (socket e TC) girava sul nostro driver clone, `61C328EB`.
- `modes/` e la passata 3 girano su quello del collega, `257ED2CD`
  (`mellanox-clone-xdp` 3878b06), che corregge la pagina persa del §0 della
  notte.
- Socket e TC non clonano nel driver, quindi il cambio non li tocca.
- La build a copie è rimisurata su `257ED2CD` apposta, per avere un controllo
  sul cambio di driver. Rispetto alla media delle due passate della notte sta
  fra −3,6 % e +2,4 % a 466 B e fra −2,5 % e 0 % a 1300 B. Fa eccezione N=64 a
  466 B, a −7,2 %, che è una cella ‡. I rapporti fra le due run vanno letti con
  questo margine.

## No-drop rate

Frame in uscita al secondo, milioni, consegna ≥ 99,9 %, NDR prudente
(`report.conservative`). Legenda:
- `‡`: le tre conferme non sono passate tutte;
- `▲`: nessuna perdita fino al tetto del link.

**466 B** (il messaggio di Onyx):

| N | socket | TC | XDP a copie | gather | inline | broadcast | inline/TC | gather/copie |
|---|---|---|---|---|---|---|---|---|
| 1 † | 0,42 | 1,69‡ | 10,00 | 8,12 | 8,25‡ | 9,75 | 4,9 | 0,8 |
| 2 | 0,50‡ | 1,81‡ | 6,38 | 10,00 | 9,50 | 4,38 | 5,2 | 1,6 |
| 4 | 0,55‡ | 1,38‡ | 6,88 | 12,00‡ | 13,00 | 4,25 | 9,5 | 1,7 |
| 8 | 0,60‡ | 1,25‡ | 6,62 | 13,00‡ | 14,25 | 4,00‡ | 11,4 | 2,0 |
| 16 | 0,50‡ | 1,28‡ | 8,00‡ | 14,50 | 16,00 | 3,03 | 12,5 | 1,8 |
| 32 | 0,62‡ | 1,25‡ | 4,00‡ | 15,62 | 16,84 | 2,88‡ | 13,5 | 3,9 |
| 64 | 0,65‡ | 1,42‡ | 3,32‡ | 16,50 | 17,38 | 2,88‡ | 12,2 | 5,0 |

**1300 B** (Flexicast, 1200 B di payload QUIC):

| N | socket | TC | XDP a copie | gather | inline | broadcast | inline/TC | gather/copie |
|---|---|---|---|---|---|---|---|---|
| 1 † | 0,33‡ | 1,69 | 9,25▲ | 7,88 | 8,16 | 9,25▲ | 4,8 | 0,9 |
| 2 | 0,45‡ | 1,69 | 6,00‡ | 9,25▲ | 9,25▲ | 3,69 | 5,5 | 1,5 |
| 4 | 0,57 | 1,44‡ | 6,00 | 9,25▲ | 9,25▲ | 3,62‡ | 6,4 | 1,5 |
| 8 | 0,60‡ | 1,41 | 5,88 | 9,25▲ | 9,25▲ | 3,06 | 6,5 | 1,6 |
| 16 | 0,61‡ | 1,38‡ | 5,75‡ | 9,25▲ | 9,25▲ | 2,75‡ | 6,7 | 1,6 |
| 32 | 0,62 | 1,39‡ | 4,16 | 9,25▲ | 9,25▲ | 2,75‡ | 6,7 | 2,2 |
| 64 | 0,50‡ | 1,45‡ | 3,45 | 9,25▲ | 9,25▲ | 2,86‡ | 6,4 | 2,7 |

![NDR, frame in uscita](fig_ndr_frames.png)

**Cosa supportano.**
- **Con la pagina condivisa il costo per frame scende con N**: a 466 B il
  gather passa da 10 a 16,5 Mframes/s fra N=2 e N=64, l'inline da 9,5 a 17,4.
  Con le copie succede il contrario. Il costo del pacchetto in ingresso si
  divide su più frame, e una copia aggiunge solo un header e un descrittore.
- **Inline e gather sono vicini**: l'inline è avanti del 5–10 % a 466 B,
  N ≥ 4. Lo stesso ordine dello sweep a 64 B del microbenchmark
  (`../coresweep/REPORT.md`, un core: inline 23,4, gather 18,5 Mframes/s a 16
  copie). Il perché non è spiegato. Il gather risparmia un WQEBB per WQE al
  prezzo di una lettura PCIe in più per frame, ma la lettura pesa sulla NIC,
  e qui il limite è il core (`rx_out_of_buffer` con il core al 100 %).
- **A 1300 B il core non è più il limite** con gather e inline: al tetto del
  link il core che replica è al 60–63 % a N=16 e al 55–59 % a N=64
  (`ndr_cpu_rep` in `modes/summary.csv`).
- **Il broadcast** fa lo stesso lavoro delle copie (una pagina e un memcpy per
  frame), in più l'`ndo_xdp_xmit` e un programma egress per frame. Sta sotto le
  copie del driver a ogni N ≥ 2 e sopra il TC.
- **Il TC resta a 1,25–1,8 Mframes/s** e il socket a 0,33–0,65 a ogni N.

**Dove si perde sopra l'NDR.** In tutte le modalità XDP, nelle finestre di
ricerca sopra l'NDR, la perdita è `rx_out_of_buffer`: l'anello di ricezione
resta vuoto perché il core non tiene il passo.
- `rx_xdp_tx_full` è 0 dappertutto, tranne gather e inline a 466 B, N=32–64
  (2 653–20 791 frame).
- Lì, con 32–64 frame per pacchetto, la coda XDP di trasmissione si riempie
  per qualche burst, e quei frame vanno in `rx_xdp_drop`.
- `tx_xdp_full` e `tx_xdp_err` del broadcast sono 0.

## Latenza e CPU (passata 3)

Sonda da 64 B a 1 kpps sulla coda e sul core del carico. Moderazione delle
interruzioni come trovata (DIM adattiva) e poi spenta, sulla stessa istanza
della variante, 3 ripetizioni per cella. Il carico è di tre tipi:
- nessuno;
- comune: 200 kframes/s in uscita;
- metà dell'NDR della variante.

Socket, TC e copie hanno l'NDR della notte (passata 1), gather, inline e
broadcast quello di `modes/`. Tutte le tabelle sono in `tables3.md`.

**466 B, carico comune, p50 / p99 in µs, moderazione come trovata → spenta:**

| N | socket | TC | XDP a copie | gather | inline | broadcast |
|---|---|---|---|---|---|---|
| 1 † | 81/194 → 41/62 | 112/198 → 12/26 | 12/20 → 12/20 | 16/26 → 9/17 | 9/19 → 8/16 | 18/27 → 10/17 |
| 2 | 184/265 → 38/59 | 133/172 → 11/17 | 7/16 → 11/17 | 6/14 → 8/14 | 9/19 → 12/20 | 10/20 → 11/20 |
| 4 | 252/390 → 34/57 | 80/103 → 10/20 | 9/18 → 8/19 | 9/29 → 9/17 | 6/19 → 5/15 | 11/19 → 8/19 |
| 8 | 58/149 → 8/58 | 31/43 → 7/16 | 8/18 → 6/19 | 10/17 → 9/17 | 8/19 → 12/20 | 5/18 → 6/18 |
| 16 | 34/149 → 8/57 | 6/13 → 7/17 | 12/20 → 12/20 | 10/26 → 8/30 | 12/20 → 12/20 | 8/20 → 11/20 |
| 32 | 6/62 → 6/54 | 6/13 → 7/22 | 10/23 → 10/20 | 8/20 → 9/25 | 8/20 → 9/23 | 10/21 → 8/20 |
| 64 | 6/106 → 6/51 | 6/44 → 6/26 | 6/22 → 8/27 | 7/27 → 9/26 | 7/29 → 6/23 | 6/23 → 7/26 |

![Latenza p50 a carico comune](fig3_latC_p50.png)

**Il meccanismo.**

La notte aveva lasciato due ipotesi: la moderazione adattiva, oppure un blocco
in testa al poll NAPI dietro i pacchetti che salgono nello stack.
- **Con la moderazione spenta il TC** scende da 80–133 µs a 10–12 µs di p50
  a N=1–4, cioè dove sta XDP.
- **Questo da solo non le separa**, perché spegnerla accorcia anche il batch
  (il TC a N=1 passa da 20,5 a 8,9 pacchetti per poll). Le separa il batch che
  resta. Il TC spento ne ha ancora 8,9 per poll, quanti XDP con la moderazione
  trovata, e sta a 12 µs. Un pacchetto davanti nel poll costa quindi circa
  1 µs, e non arriva a 80–130 µs. Resta la moderazione.
- **Il proxy socket** scende a 34–41 µs. Il resto è il suo giro in user space.
- **Perché la moderazione colpisce solo TC e socket.** DIM, sulla coda di
  ricezione, campiona `rq->stats->packets` e `bytes`
  (`mlx5/core/en_txrx.c:69`, file importato nel sottomodulo e mai modificato).
  Quei contatori crescono in `mlx5e_complete_rx_cqe()` (`en_rx.c:1581`), e un
  pacchetto consumato da XDP non ci arriva mai (`en_rx.c:2544–2551`). Con le
  varianti XDP, DIM vede una coda senza traffico e non alza la moderazione.
- **I contatori della coda 0 lo confermano** (`tables3.md`, ultima tabella):
  - con XDP la moderazione trovata dà 19–25 mila interruzioni al secondo,
    come spenta;
  - con socket e TC ne dà 5–13 mila, con fino a 22 pacchetti per poll.
- **Da N=16 in su, a 466 B**, il traffico in ingresso è basso (12 kpps e meno)
  e le sei varianti sono a 5–12 µs comunque. A 1300 B succede da N=32.

**Vale oltre questo banco.** Ogni confronto di latenza fra un percorso XDP e
uno che passa dallo stack, fatto con la moderazione di default, misura in
parte questa cecità di DIM. Le run di Onyx e Flexicast hanno lasciato la
moderazione di maestrale come trovata (`tune.sh` senza `COALESCE=off`). La
Fig. 15 di Scallop riporta entrambe le impostazioni.

**A metà del proprio NDR** le varianti XDP stanno a 15–35 µs di p50 a N ≤ 2.
Gather e inline salgono a 100–230 µs a N=32–64 con la moderazione come
trovata. Il loro carico lì è 8 Mframes/s, il doppio della build a copie e 6
volte il TC, quindi la riga non confronta le varianti. Spegnere la moderazione
non le riporta giù in modo coerente: l'inline a N=64 va da 155 a 374 µs. È
segnalato sotto.

**CPU a carico comune, 466 B**: core che replica, % occupato (1 − idle/tempo
reale), con i `ref-cycles` di perf fra parentesi. Per il socket c'è in più il
core del thread.

| N | socket | TC | XDP a copie | gather | inline | broadcast |
|---|---|---|---|---|---|---|
| 1 † | 27,7 (30,9) + 49,6 | 15,4 (20,7) | 9,6 (19,2) | 8,2 (15,6) | 9,4 (18,4) | 9,0 (17,5) |
| 8 | 6,9 (10,5) + 36,8 | 23,0 (27,6) | 8,7 (15,9) | 7,9 (15,3) | 7,8 (15,4) | 12,4 (24,2) |
| 16 | 5,0 (8,4) + 35,0 | 14,8 (20,9) | 6,1 (10,6) | 5,3 (9,7) | 5,5 (10,3) | 9,0 (16,1) |
| 64 | 1,9 (3,5) + 31,5 | 11,0 (12,7) | 3,4 (5,1) | 2,6 (4,1) | 2,6 (4,1) | 6,8 (9,0) |

- **A N piccolo** il costo dominante è il traffico in ingresso (200k/N
  pacchetti al secondo) con le sue interruzioni, e le varianti XDP sono vicine
  fra loro.
- **A N=64 conta la copia**: gather e inline costano tre quarti della build a
  copie, il broadcast il doppio, il TC più del triplo.
- Il grafico è `fig3_latC_cpu.png`.
- È lo stesso ordine del nodo di fan-out di Flexicast end-to-end, a N=64 e
  143 Mbps (`flexicast/results/e2e-sweep-2026-11-25-modes/REPORT.md`): gather
  8,5 %, copie 17,9 %, broadcast 27,5 %, TC 56,1 %.

**A metà dell'NDR** le varianti XDP tengono il core al 49–62 % fino a N=16:
il costo per frame è costante e l'NDR è il limite del core. Due eccezioni:
- **la build a copie a N=32–64**: 26–30 % a metà dell'NDR, ma 100 % all'NDR;
- **il broadcast da N=16**: 38–41 % a metà, 91–100 % all'NDR.

In entrambi i casi il costo per frame cresce con il rate. Sono le due modalità
che prendono una pagina per frame. Un'allocazione servita dalla cache del page
pool a basso rate e dal buddy allocator ad alto rate farebbe questo, ma non è
verificato.

**1300 B** (`tables3.md`, seconda metà): lo stesso quadro.
- **Carico comune, moderazione come trovata**: TC a 55–183 µs di p50 e socket
  a 30–191 µs fino a N=16; le quattro forme di XDP a 5–16 µs a ogni N.
  Spenta: TC a 5–14 µs, socket a 8–37 µs.
- **CPU a N=64**: gather e inline 2,4 %, copie 3,8 %, broadcast 6,7 %, TC
  11,8 %, socket 2,0 % più il 32,4 % del thread.
- **A metà dell'NDR** la build a copie ripete lo schema dei 466 B: 52–58 % fino
  a N=16, 30–37 % a N=32–64. Per gather e inline l'NDR è il tetto del link,
  quindi la loro metà è metà della linea, con il core al 30–55 %.

## Segnalato, da decidere

1. **Due driver nello stesso confronto** (sopra): socket e TC sul `61C328EB`,
   le modalità XDP sul `257ED2CD`. La build a copie fa da controllo: −3,6 %
   … +2,4 %, −7,2 % in una cella ‡.
2. **466 B, copie, N=16 a 8,00‡ sopra N=8** (6,62), come la notte (7,81‡). Si
   ripete su due driver e tre passate, ma nessuna conferma passa. Non lo
   leggerei come un massimo vero.
3. **La latenza a metà NDR di gather e inline a N ≥ 32** (100–374 µs) non è
   spiegata, e la moderazione non la sposta in modo coerente.
4. **`report3.py` contava i pacchetti per poll dal contatore sbagliato**:
   `rx0_packets` conta solo quello che sale nello stack, quindi vale 0 per ogni
   variante XDP. Ora il numero è il rate offerto (carico più sonda) diviso i
   poll misurati, per tutte le varianti. `latcpu.py` registra da ieri anche i
   delta grezzi (`d_*`), non usati qui.
5. **`windows.csv` della passata 3 ha righe di due larghezze**. La ripresa
   con il `latcpu.py` nuovo ha aggiunto cinque colonne in coda, e
   `report3.py` le legge entrambe.
