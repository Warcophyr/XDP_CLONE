# Microbenchmark delle azioni su 1, 4, 8 e 16 core

25-11-2026, 18:08–21:21 UTC: `microbenchmark/core-sweep.py` del branch `conext`
(worktree in `~/XDP_CLONE-conext`, commit f6cbbe5), lanciato da
`repbench/day12.sh` e `day13.sh`. I CSV sono copiati qui, perché il worktree è
temporaneo. Il file valido è `core_sweep_summary_vp-2026-11-25-f1000-rx130.csv`
(240 righe).

**In breve.**
- **Un core** è dove le modalità si separano. A 64 B il gather regge 1,4–3,4×
  la build a copie, l'inline un po' di più, il broadcast 0,4–0,6×; TC sta
  sotto tutte.
- **Con 4–8 core le modalità XDP_TX** (copie, gather, inline) a 64 B si fermano
  fra 42 e 55 Mpps in uscita. Il tetto è la trasmissione di maestrale, non
  TRex e non i core (sotto, la verifica).
- **Il broadcast** passa da un'altra strada di trasmissione e continua a salire
  fino a 16 core: 47,8 Mpps con una copia.
- **A 1400 B** la linea a 100 Gb/s arriva prima di tutto: gather e inline la
  toccano con un core, copie e broadcast con 4, TC con 16.

## Cosa si misura

- **Modalità**:
  - `xdp-clone`, XDP_CLONE_TX a copie, una pagina per copia;
  - `gather-xdp-clone`, pagina condivisa, header per gather;
  - `inline-xdp-clone`, pagina condivisa, header nel descrittore;
  - `xdp-bpf-f-broadcast`, `BPF_F_BROADCAST` su devmap, kernel stock;
  - `tc-clone`, `bpf_clone_redirect`.
- **N core**: la NIC ha N canali, l'RSS li riempie in parti uguali e
  l'interrupt del canale k va sul core k.
- **Rate senza perdite**: il più alto che consegna tutto il fan-out (99 %).
- **Latenza**: p50/p99 di una sonda non clonata a 1000 pacchetti/s, sotto un
  carico di 500 000 frame/s per core.
- **Copie**: 1, 4, 16; il fan-out è copie + 1, perché esce anche l'originale.
- **Frame**: 64 e 1400 B.
- **Driver**: build gather del collega (3878b06, `257ED2CD633D99381780AE8`),
  controllato dallo script.

**Due scelte diverse dal suo sweep del 24-11:**
1. **1000 flussi invece di 10 000.** Il profilo carica uno stream per flusso,
   e con 10 000 i pool di mbuf di TRex sopra i 128 B finiscono: TRex è andato
   in abort al primo pacchetto da 1400 B e poi da 256 B (`mbuf_2048: 0 out of
   49144 free`). Con 1000 flussi un punto a 1400 B arriva in fondo, e bastano
   a riempire 16 code.
2. **`--rx-cap 130` invece di 45.** Il tetto di 45 Mpps del primo giro era
   dello script (`core-sweep.py --rx-cap`), non di TRex. Le 17 righe NDR a 64 B
   sopra 40 Mpps sono state rifatte con 130 e gli 8 core aggiunti. Le altre
   righe non dipendono dal tetto: la ricerca resta sotto, la latenza usa un
   carico fisso.

## Grafici

Da `repbench/plot_coresweep.py`, in questa cartella. Ogni figura ha due righe
(64 e 1400 B) e tre colonne (1, 4 e 16 copie), con i core sull'asse x.

| file | cosa mostra |
|---|---|
| `fig_cs_ndr.png` | Rate senza perdite in uscita. Cerchio vuoto: alla linea. La banda grigia a 64 B è il tetto di trasmissione di maestrale (42–55). |
| `fig_cs_cpu_busy.png` | Occupazione media dei core di coda al rate senza perdite (perf ref-cycles, `cpu_usage_summary.csv`). Vuoto: il rate è a un tetto che non è la CPU (la linea, o il tetto TX a 64 B), quindi i core lavorano meno perché il rate si ferma, non perché la modalità costa meno. |
| `fig_cs_cpu_eff.png` | Mframes/s in uscita per core occupato: il rate diviso per i core moltiplicati per la loro occupazione. Si leggono i punti pieni: a 1400 B gather e inline sono alla linea già con un core. Il loader in `while (1);` delle tre modalità del driver clone è fuori dal conto (punto 5 sotto). |
| `fig_cs_lat_p50.png`, `fig_cs_lat_p99.png` | Latenza della sonda sotto 500 000 frame/s per core. |

**Un core solo** (`fig_1c_*.png`, barre raggruppate per numero di copie):

| file | cosa mostra |
|---|---|
| `fig_1c_ndr.png` | Rate senza perdite in uscita. Tratteggio: alla linea. |
| `fig_1c_ndr_in.png` | Lo stesso rate in pacchetti in ingresso, prima delle copie. |
| `fig_1c_cycles.png` | Cicli del core per frame in uscita (scala log): occupazione × clock del core ÷ frame in uscita. |
| `fig_1c_lat.png` | Latenza della sonda al variare delle copie, una linea per modalità: p50 sopra, p99 sotto. |

Cicli per frame in uscita, un core:

| modalità | 64 B, 1 / 4 / 16 copie | 1400 B, 1 / 4 / 16 copie |
|---|---|---|
| inline | 258 / 186 / 157 | 375 / 170 / 91 † |
| gather | 304 / 231 / 201 | 419 / 230 / 112 † |
| a copie | 423 / 368 / 685 | 542 / 573 / 597 |
| broadcast | 695 / 841 / 890 | 823 / 980 / 1152 |
| TC | 1575 / 2010 / 6137 | 1758 / 1507 / 1235 |

† Alla linea. Il core non è saturo e il suo clock scende a 1,7–2,6 GHz
invece di 3,7, quindi anche per questo i cicli per frame sono più bassi.

- **Con la pagina condivisa il costo per frame scende con le copie**:
  l'ingresso si divide su più frame e ogni copia costa solo il descrittore.
  A 64 B l'inline va da 258 a 157 cicli.
- **Con una pagina per copia sale**:
  - **a copie**: 423 → 685 cicli a 16 copie, una pagina e un memcpy per copia;
  - **broadcast**: 695 → 890 cicli, un clone del kernel e un programma di
    egress per frame;
  - **TC**: 1575 → 6137 cicli, un clone di skb per copia.
- **TC a 1400 B con 4 e 16 copie non satura il core** al suo rate senza perdite
  (80 e 68 %): il suo limite lì non è soltanto la CPU, ed è da capire.

**Come è misurata la latenza.**
- **Rate**: sonda a 1000 pacchetti/s, un flusso non clonato. Il carico è
  500 000 frame/s in uscita per core, cioè 500 000 × core / (copie + 1)
  pacchetti/s in ingresso su 1024 flussi.
- **Ripetizioni**: 3 finestre da 4 s ciascuna (circa 4000 sonde), dopo 2 s di
  assestamento. Il valore è la media delle tre, e `lat_*_lo`/`hi` nel CSV
  sono il minimo e il massimo.
- **Non sono ripetizioni indipendenti**: le tre finestre sono consecutive nella
  stessa run, con il programma caricato una volta sola. Dicono se la misura è
  stabile dentro la run, non quanto cambia da una run all'altra.
- **Variabilità**:
  - **XDP**: il p50 varia di 0,1–1 µs fra le finestre. Fa eccezione il
    broadcast a 64 B con 16 copie (5,8–10,1 µs).
  - **TC**: il p50 varia di più, fino a 61–118 µs a 64 B con 1 copia.
- **Il p99 è quantizzato** dall'istogramma di latenza di TRex (molti valori a
  9,9, 19,9 e 59,x µs): differenze di p99 sotto i 10 µs non sono
  significative.

**La latenza è misurata con la moderazione degli interrupt come trovata.**
Per quanto chiarito il 26-11 (`../replicator/REPORT.md`), la moderazione
adattiva di mlx5 conta solo i pacchetti che salgono nello stack. Si alza per TC
e non per XDP: i 60–190 µs di TC in queste figure sono in buona parte quello.
Per confrontare la latenza fra TC e XDP serve la moderazione spenta.

A un core e a 64 B i core di coda sono al 98–100 % in ogni modalità (88 % il
broadcast a 16 copie), e l'efficienza ordina le modalità come il rate:

| 64 B, Mframes/s per core | 1 copia | 4 copie | 16 copie |
|---|---|---|---|
| inline | 14,3 | 19,8 | 23,6 |
| gather | 12,2 | 16,0 | 18,4 |
| a copie | 8,7 | 10,0 | 5,4 |
| broadcast | 5,3 | 4,4 | 3,5 |
| TC | 2,3 | 1,8 | 0,6 |

## Rate senza perdite, Mframes/s in uscita

Copie 1 / 4 / 16. ▲ = la linea a 100 Gb/s a 1400 B (8,8–8,9).

**64 B**

| modalità | 1 core | 4 core | 8 core | 16 core |
|---|---|---|---|---|
| xdp-clone | 8,7 / 9,9 / 5,4 | 33,6 / 36,1 / 21,6 | 48,3 / 48,9 / 46,5 | 47,5 / 45,9 / 42,8 |
| gather | 12,3 / 15,9 / 18,5 | 46,9 / 54,9 / 44,1 | 46,5 / 45,6 / 44,8 | 43,8 / 43,7 / 42,4 |
| inline | 14,3 / 20,0 / 23,4 | 53,5 / 50,0 / 44,5 | 48,2 / 48,1 / 45,6 | 45,5 / 46,0 / 44,7 |
| broadcast | 5,3 / 4,4 / 3,1 | 20,3 / 16,8 / 11,8 | 32,3 / 27,4 / 18,8 | 47,8 / 45,0 / 25,9 |
| TC | 2,3 / 2,2 / 2,1 | 7,6 / 5,9 / 5,9 | 9,3 / 7,9 / 8,6 | 9,0 / 9,5 / 9,5 |

**1400 B**

| modalità | 1 core | 4 core | 8 core | 16 core |
|---|---|---|---|---|
| xdp-clone | 6,8 / 6,5 / 6,1 | 8,6 / 8,8 / 8,9 ▲ | 8,7 / 8,5 / 8,7 | 8,3 / 8,0 / 8,6 |
| gather | ▲ / ▲ / ▲ | ▲ / ▲ / ▲ | ▲ / ▲ / ▲ | 8,8 / 8,8 / 8,8 |
| inline | ▲ / ▲ / ▲ | ▲ / ▲ / ▲ | ▲ / ▲ / ▲ | ▲ / ▲ / ▲ |
| broadcast | 4,5 / 3,8 / 3,0 | 8,7 / 8,8 ▲ / 8,9 ▲ | 8,7 / 8,7 / 8,7 | 8,1 / 8,3 / 8,6 |
| TC | 2,1 / 1,6 / 1,3 | 7,0 / 4,4 / 3,9 | 8,5 / 6,5 / 6,0 | 8,8 / 8,7 / 8,3 |

## Il tetto a 64 B è la trasmissione di maestrale

Durante le sonde a 16 core un campionatore ha letto ogni secondo i contatori
della NIC di maestrale (`dut-phy-rates-16cores.log`):

| sonda (16 core) | in ingresso | maestrale trasmette | TRex conta |
|---|---|---|---|
| inline, 4 copie | 16,2 Mpps | 50,5 Mpps (attesi 81) | 51,3 Mpps |
| inline, 4 copie | 12,2 Mpps | 47,7 Mpps (attesi 61) | 48,4 Mpps |
| inline, 16 copie | 4,0 Mpps | 47,7 Mpps (attesi 68) | 48,6 Mpps |

- **TRex riceve tutto quello che arriva**: conta quanto maestrale ha messo sul
  filo. In una sonda di broadcast a 16 core ha ricevuto 61,4 Mpps, quindi il
  tetto non è suo.
- **Maestrale riceve ogni pacchetto** (`rx_discards_phy` = 0) ma non trasmette
  tutte le copie.
- **I core non sono saturi**: 17–31 GHz netti su circa 48 disponibili con 16
  core.
- **Un'ipotesi, non verificata, è `xdp_tx_mpwqe off`**: senza MPWQE ogni frame
  è un descrittore TX a sé, e la trasmissione XDP_TX si ferma intorno ai
  45–50 Mpps per porta. È obbligatorio per gather e inline, e il flag è della
  porta, quindi vale anche per la build a copie. Il broadcast trasmette con
  `ndo_xdp_xmit` e arriva più in alto. Si verifica con un punto della build a
  copie a `xdp_tx_mpwqe on`.

Quindi a 64 B con più di un core il confronto fra le modalità XDP_TX non è
misurabile su questo banco. Un core resta il punto dove si separano.

## CPU per core al rate senza perdite

`cpu-sweep.py` del collega (21:21–21:41 UTC) rimanda ogni punto al suo rate
senza perdite e misura con `perf` l'occupazione di ogni CPU
(`cpu_usage_summary.csv`, `cpu_usage_percpu.csv`). "Code" è la media dei core
che servono le code; "fuori" è la somma delle altre CPU, in % di un core.

| 64 B, 1 copia | 1 core | 4 core | 8 core | 16 core |
|---|---|---|---|---|
| xdp-clone, code (fuori) | 100 (109) | 97 (106) | 82 (106) | 68 (109) |
| gather | 100 (105) | 98 (110) | 72 (106) | 40 (105) |
| inline | 100 (108) | 98 (104) | 64 (108) | 35 (108) |
| broadcast | 100 (4) | 99 (14) | 96 (9) | 85 (6) |
| TC | 100 (9) | 96 (4) | 86 (4) | 80 (7) |

- **A un core tutte le modalità saturano il core** al rate senza perdite: il
  limite a un core è la CPU.
- **Da 8 core le modalità XDP_TX non saturano più i core delle code** (35–82 %
  a 64 B, 1 copia), mentre il loro rate resta fermo: è il tetto di
  trasmissione descritto sopra, non la CPU. Il broadcast e TC restano all'80–
  96 %.
- **Il "fuori" di circa un core nelle tre modalità del driver clone non è
  replica.** I loro loader (`apps/xdp-clone/xdp_clone.c`,
  `apps/gather-xdp-clone/gather_xdp_clone.c`) dopo l'attach girano in
  `while (1);`, una CPU al 100 % in user space. Il loader del broadcast no, e
  nemmeno TC. Nei totali va tolto prima di confrontare.

## Latenza della sonda, p50/p99 in µs

Copie 1 / 4 / 16, sotto 500 000 frame/s per core:

| | xdp-clone | gather | inline | broadcast | TC |
|---|---|---|---|---|---|
| 1 core, 64 B | 33/59 31/73 25/46 | 15/40 18/59 35/47 | 47/60 19/59 35/46 | 15/20 5/10 7/20 | 83/194 77/295 26/71 |
| 1 core, 1400 B | 46/60 35/44 30/58 | 25/59 44/60 37/54 | 41/59 50/68 27/60 | 41/59 29/44 47/60 | 75/197 86/100 50/78 |
| 4 core, 64 B | 14/39 16/37 12/58 | 17/40 11/52 12/30 | 15/48 21/60 16/56 | 7/29 12/57 15/54 | 30/163 165/278 28/212 |
| 16 core, 64 B | 16/49 17/38 19/54 | 22/63 18/47 59/86 | 34/67 31/65 65/153 | 14/27 12/23 18/39 | 59/285 155/298 195/520 |
| 16 core, 1400 B | 55/168 132/293 66/274 | 47/85 62/188 148/337 | 114/202 109/291 221/489 | 24/45 24/36 27/48 | 74/267 171/390 164/500 |

Le righe a 8 core sono nel CSV. La latenza a 16 core e 1400 B misura il link:
500 000 frame/s per core sono 8 Mframes/s, vicino alla linea.

## Segnalato, serve una decisione

1. **Il tetto di trasmissione a 64 B**: va confermata la causa (`xdp_tx_mpwqe`).
   Finché non lo è, i numeri multi-core a 64 B delle modalità XDP_TX sono il
   limite di maestrale e non della modalità.
2. **Una ripetizione per punto** per il rate senza perdite: i punti vicini a un
   tetto sono fragili.
3. **Il carico della latenza cresce con i core** (500 000 frame/s per core):
   a 16 core e 1400 B satura il link. Per un confronto pulito servirebbe un
   carico fisso.
4. **Confronto con il suo sweep del 24-11**: driver vecchio, senza gather, 10 000
   flussi, tetto a 45. Si può mettere accanto, con le differenze dichiarate.
5. **Il busy loop dei loader del driver clone** (`while (1);`) occupa una CPU
   fuori dalle code per tutta la misura e, con 16 code sui core 0–15, può
   finire sul gemello hyperthread di un core di coda: a 16 core, in tutti i 18
   punti del driver clone, gira sulle CPU 28–31, gemelle dei core di coda
   12–15 (la CPU n e la n+16 condividono il core fisico). Così quattro core di
   coda dividono il core fisico con un ciclo che non fa nulla. Probabilmente
   penalizza le tre modalità del driver clone a 16 core rispetto a broadcast e
   TC, anche nello sweep del collega; quanto, non è misurato. Un `pause()` al posto del ciclo lo toglie: è codice suo, da
   decidere con lui.
6. **1400 B con 10 000 flussi** richiederebbe una configurazione di TRex con più
   mbuf da 2 KB. La configurazione `cfg/cfg_mlx.yaml` è condivisa (il collega
   l'ha cambiata il 25-11 alle 13:38) e non l'ho toccata.
