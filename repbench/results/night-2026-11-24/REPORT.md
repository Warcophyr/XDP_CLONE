# Notte del 24-11-2026: nodo replicatore (Flexicast / Jasper) e data plane Scallop

Passate 1 e 2 complete (18:15–22:18). Il banco SFU si è fermato a N=2 per
l'incidente qui sotto. La passata 3 (latenza e CPU con la moderazione on e off)
non è stata eseguita.

## 0. Prima di tutto: il driver clone perde una pagina per ogni copia non trasmessa

**Cosa è successo.** Alle 22:23:55 è partito il banco SFU in modalità `sfu-ra`.
In quel caso le copie dei ricevitori che il rate adaptation esclude ritornano
`XDP_DROP`. Fra le 22:20:29 e le 22:30:31 maestrale è passata da 105,8 GiB a
1,3 GiB liberi (sar). Il sistema ha ucciso la catena di benchmark e da allora
la memoria non è più tornata. Alle 22:40 MemAvailable era ~0,9 GiB, con
3,5 GiB in swap e rientri continui dallo swap. Chi altro usa maestrale ne
risente adesso.

**Evidenza.**
- `kbcommit` è fermo a 12,6 GB prima e dopo, quindi non è memoria di processi.
  In `/proc/meminfo` libera, cache, swap cache, anonima, slab, page table,
  vmalloc e per-CPU sommano ~4,9 GiB su 125,5 GiB. Restano **~120 GiB** che
  nessuna categoria conta: pagine prese direttamente da un driver.
- Il contatore `rx_xdp_drop` delle 8 finestre di misura `sfu-ra` (4 s
  ciascuna) somma **18,5 M** copie scartate. Con il warmup (2 s per finestra)
  diventano ~28 M copie × 4 KiB ≈ **106 GiB**. A questo si aggiunge la finestra
  che girava quando la catena è stata uccisa, non registrata (fino a ~16 GiB).
  Il totale torna con i ~120 GiB mancanti.
- **Meccanismo**, in `mlx5/core/en_rx.c` (percorsi `XDP_CLONE_TX` e
  `XDP_CLONE_PASS`): la pagina di una copia viene rilasciata con il solo
  `page_pool_unref_page(page, 1)`. Questa chiamata decrementa il contatore ma
  non restituisce la pagina al pool.
  - Ogni copia che finisce in `XDP_DROP`, `XDP_PASS` o in un abort perde 4 KiB.
  - Le copie trasmesse con `XDP_TX` tornano al pool dalla completion TX, e non
    sono toccate dal bug.

**Le passate 1 e 2 non sono contaminate.**
- Nella variante `xdp` tutte le copie sono `XDP_TX`.
- In `tc` e `base` il programma XDP fa solo routing (`XDP_PASS` dell'originale,
  nessuna copia).
- Sulle 1 542 finestre delle due passate `rx_xdp_tx_full` e `rx_xdp_drop`
  sono 0.
- sar 18:00–22:20 resta fra 105,8 e 106,8 GiB liberi.
- Anche `fc` e `sfu-hi` del banco SFU hanno `rx_xdp_drop` 0.

**La correzione** è in
[`driver-clone-page-leak.patch`](driver-clone-page-leak.patch) e tocca 6 punti:
`page_pool_put_full_page(rq->page_pool, page, true)`, lo stesso rilascio che
il driver usa altrove. Di questa patch:
- è stata compilata solo `en_rx.o`, contro 6.8.0-60-generic;
- non è stata caricata;
- non è stata provata su traffico.

**Aggiornamento 25-11.** La macchina si è riavviata alle 09:31 per un OOM,
dopo un reload del driver e alcuni test fatti alle 9 su una macchina che aveva
ancora ~1 GiB. Il `rmmod` delle 08:57 non ha restituito le pagine perse: alle
09:00 sar dà ancora 1,4 GiB liberi. Dettagli in
[`CRASH-2026-11-25.md`](CRASH-2026-11-25.md). Dopo il riavvio è caricato
l'`mlx5_core` di OFED, non il driver clone.

**Serve una vostra decisione (con il collega):**
1. **Riavviare maestrale.** Con ogni probabilità è l'unico modo di riavere la
   memoria: il pool conta quelle pagine come ancora in volo, quindi scaricare
   il modulo non le restituisce. Non l'ho verificato. Non ho riavviato e non ho
   fatto `make reload`.
2. **Caricare la patch** nel sottomodulo `mellanox-clone-xdp`, oppure no.
   Piano di prova dopo il riavvio:
   - caricare il driver corretto;
   - rifare il gate `sfu-ra` e una ricerca NDR;
   - confrontare MemAvailable prima e dopo (deve restare piatta).

`repbench` ha ora una guardia di memoria (`mem_guard_check()`). Ferma la corsa
prima di ogni finestra se MemAvailable è calata di più di 1 GiB dall'inizio o
è sotto 8 GiB.

**Segnalato, da decidere (non toccato):**
- I benchmark di **XuDP** che usano `XDP_CLONE_PASS`, o che scartano la copia in
  più del broadcast lineare, sono girati con questo bug. Va controllato se la
  pressione di memoria ha toccato i loro numeri.
- Il **README di `mellanox-clone-xdp`** dovrebbe dire che, fino alla
  correzione, un programma le cui copie fanno drop o pass consuma memoria
  senza limite.
- `electrode/scripts/run.sh`: `fanout_busy_pct` ha lo stesso errore di
  `/proc/stat` descritto al §5.1.

## 1. Cosa è stato misurato, e cosa no

**Misurato.** Il nodo che riceve un datagramma indirizzato a sé e ne manda N
copie, uguali tranne che negli header eth/IP/UDP. È il ruolo del router
FastClick nella valutazione di Flexicast QUIC (CCR 2025, §6.1) e del proxy VM
di Jasper (SIGCOMM'24, App. D). Le tre varianti girano sullo stesso nodo
(maestrale), con gli stessi pacchetti e sullo stesso core:

| variante | chi replica |
|---|---|
| `base` | lo stack: il datagramma sale a `jasper/sock/sockproxy` (`recvmmsg`, poi un `sendmmsg` verso N), un thread su un core suo |
| `tc` | l'hook TC ingress (`flexicast/bpf/fc_tc`), `bpf_clone_redirect` iterativo |
| `xdp` | `XDP_CLONE_TX` (`flexicast/bpf/fc_replicator`), una pagina e un memcpy per copia |

La build inline (pagina condivisa + header nel WQE) è esclusa per scelta, come
richiesto.

**N=1 non usa l'azione clone.** Con un solo ricevitore `fc_replicator`
riscrive gli header e restituisce `XDP_TX`, e `fc_tc` fa un solo
`bpf_redirect` senza clone. A N=1 le colonne `xdp` e `tc` sono quindi
inoltro semplice, e i rapporti a N=1 non dicono nulla sul clone.

**Non misurato stanotte.**
- **Flexicast end-to-end** con QUIC vero tra le due macchine. Richiede di
  fermare il server TRex del collega su grecale, che usa la stessa NIC dei
  namespace. `force` autorizza a prendere le porte TRex, non a uccidere il suo
  processo.
- **La tesi cloud di Jasper**: il loro tetto è la banda di egress della VM,
  che su bare metal a 100 Gb/s non si riproduce. Qui si misura l'efficienza
  del proxy.
- **DPDK / FastClick come baseline.** Vogliono il driver di distribuzione (il
  PMD mlx5 richiede `mlx5_ib`) e le hugepage. Entrambi compilano su DPDK 25.11.
- **La passata 3** (moderazione on/off, `perf ref-cycles`) e il banco SFU oltre
  N=2: fermati dall'incidente.

## 2. Risultato principale: no-drop rate

Frame in uscita al secondo, consegna ≥ 99,9 %, media ± scarto fra le due
passate. Legenda:
- `*`: nessuna perdita fino al tetto del link;
- `‡`: le 3 conferme non sono passate tutte, quindi il valore è il rate più
  alto che una finestra di ricerca abbia consegnato (NDR prudente, §3).

**466 B** (Jasper):

| N | base | tc | xdp | xdp/tc | xdp/base |
|---|---|---|---|---|---|
| 1 † | 0.41 ± 0.01‡ | 1.69 ± 0.00‡ | 10.38 ± 0.12 | 6.15 | 25.15 |
| 2 | 0.47 ± 0.03‡ | 1.81 ± 0.00‡ | 6.56 ± 0.06‡ | 3.62 | 13.82 |
| 4 | 0.55 ± 0.00‡ | 1.42 ± 0.05‡ | 6.88 ± 0.00 | 4.84 | 12.50 |
| 8 | 0.60 ± 0.00‡ | 1.32 ± 0.07‡ | 6.81 ± 0.06 | 5.16 | 11.35 |
| 16 | 0.50 ± 0.00‡ | 1.30 ± 0.02‡ | 7.81 ± 0.19‡ | 5.99 | 15.62 |
| 32 | 0.62 ± 0.00‡ | 1.25 ± 0.00‡ | 4.09 ± 0.00 | 3.27 | 6.55 |
| 64 | 0.65 ± 0.00‡ | 1.40 ± 0.02‡ | 3.58 ± 0.04 | 2.56 | 5.50 |

**1300 B** (Flexicast, 1200 B di payload QUIC):

| N | base | tc | xdp | xdp/tc | xdp/base |
|---|---|---|---|---|---|
| 1 † | 0.33 ± 0.00‡ | 1.69 ± 0.00‡ | 9.25 ± 0.00* | 5.48 | 28.20 |
| 2 | 0.44 ± 0.01‡ | 1.69 ± 0.00 | 6.06 ± 0.06‡ | 3.59 | 13.66 |
| 4 | 0.57 ± 0.00 | 1.47 ± 0.03‡ | 6.12 ± 0.00 | 4.17 | 10.65 |
| 8 | 0.60 ± 0.00‡ | 1.43 ± 0.01‡ | 6.00 ± 0.00 | 4.21 | 10.00 |
| 16 | 0.62 ± 0.00‡ | 1.38 ± 0.00‡ | 5.89 ± 0.05 | 4.28 | 9.54 |
| 32 | 0.62 ± 0.00‡ | 1.37 ± 0.02‡ | 4.26 ± 0.00 | 3.12 | 6.82 |
| 64 | 0.50 ± 0.00‡ | 1.42 ± 0.03‡ | 3.51 ± 0.00‡ | 2.47 | 7.01 |

† a N=1 `xdp` è XDP_TX e `tc` un `bpf_redirect`: nessun clone (§1).

![NDR, frame in uscita](pass2/fig_ndr_frames.png)

Stessa misura in pacchetti in ingresso: [`pass2/fig_ndr_input.png`](pass2/fig_ndr_input.png).
Le figure della passata 1 sono in `pass1/`.

**Cosa supportano.**
- Per N ≥ 2, `XDP_CLONE_TX` regge **2,5–5,2× il TC** e **5,5–14× la
  baseline socket**, su entrambe le dimensioni di frame. I valori 6,0× e 15,6×
  a 466 B N=16 sono `‡` (sotto).
- Quasi tutte le celle di base e tc sono `‡`, e quelle xdp no: il prudente
  potrebbe gonfiare i rapporti. Con i valori di ricerca al posto dei prudenti
  i rapporti diventano **2,5–4,8×** e **5,3–13,6×**: la conclusione non cambia.
  Fra prudente e ricerca lo scarto è ≤ 8 %, tranne tre celle:
  - 466 B base N=16: 0,50 contro 0,65;
  - 1300 B base N=64: 0,50 contro 0,65;
  - 466 B tc N=32: 1,25 contro 1,44.
- È riproducibile: fra le due passate lo scarto massimo è 0,19 Mframes/s.
- XDP sta a ~6–7 Mframes/s da N=2 a N=16, poi scende a ~4 (N=32) e ~3,5
  (N=64).
- TC sta a 1,25–1,8 e la baseline a 0,33–0,65. Fino a N=16 tutte e tre
  sono circa piatte in frame in uscita: il costo è per copia, e una copia XDP
  costa ~4–5× meno di una clone TC.
- A 1300 B N=1 XDP_TX tocca il link: 9,25 Mframes/s × 1320 B sul filo ≈
  98 Gb/s.

**Cosa non supportano.**
- **466 B N=16 a 7,81‡**, sopra N=8. È su un ginocchio (le conferme non
  passano tutte); non lo leggerei come un massimo vero.
- **Perché XDP cala dopo N=16.** Per ogni pacchetto il driver alloca N pagine e
  fa N memcpy, sullo stesso core. Ipotesi, non verificate: il refill del page
  pool, oppure la coda XDP SQ, che da N=32 riceve 32–64 descrittori per
  pacchetto. `rx_xdp_tx_full` è 0 dappertutto, quindi la SQ non si riempie.
  `rx_out_of_buffer` invece cresce (49–55 M sommati sulle finestre `xdp` di
  ciascuna passata): le perdite sono in ricezione, il core non tiene il
  passo. La passata 3 con
  `perf` dirà dove va il tempo.
- **Dove satura la baseline.** Il suo `rx_out_of_buffer` è 0 in tutte le
  finestre, quindi la NIC non perde nulla. I pacchetti si perdono dopo: nel
  buffer del socket, nel thread `sockproxy` su cpu 6 o sul suo lato TX, e
  niente di quanto registrato dice dove. Un proxy socket a ~0,4 Mpps a N=1 può
  sembrare una baseline debole. La risposta onesta per ora è che non sappiamo
  dove satura. La passata 3 ne misura la CPU; servirebbero anche i drop del
  socket (`/proc/net/snmp` `RcvbufErrors`).
- **CPU.** Le colonne CPU di queste due passate sono scartate (§5.1). Le figure
  `fig_*cpu*` sono spostate in `pass*/invalid-cpu/` e non vanno usate.

### TC collassa invece di degradare

Sopra il suo limite TC non perde un po': consegna meno del 10 %. A 466 B N=64,
22,2 kpps in ingresso consegnano 1,43 Mframes/s (100 %). A 22,9 kpps (+3 %) ne
consegnano 0,09 (6 %), in entrambe le passate. A N=32 il salto è lo stesso, a
45,7 kpps: da 1,44 Mframes/s a 0,17–0,21.

XDP invece si appiattisce. A 466 B N=64 la consegna resta a 3,6–3,7
Mframes/s anche con 7 volte il carico. Allo stesso modo, a N=8 resta a
~7,0 Mframes/s quando il carico supera l'NDR.

Una spiegazione possibile per TC, non verificata: le copie si accodano al
softirq, il core finisce in `ksoftirqd`, e da lì `rx_out_of_buffer` cresce per
tutto il resto della finestra. Per un replicatore esposto a picchi conta quanto
l'NDR.

## 3. Latenza della sonda

È una sonda da 64 B a 1 kpps, non replicata. Arriva sulla stessa coda e sullo
stesso core del carico, ed è instradata con `XDP_TX` in tutte e tre le
varianti. Valori in µs, p50 / p99, media delle due passate.

**Senza carico** è ~5 / ~10 per tutte e tre le varianti, a ogni N. La sonda e
il percorso sono gli stessi.

**Carico comune** (200 kframes/s in uscita, cioè 200k/N pacchetti/s in
ingresso):

| N | 466 B base | tc | xdp | 1300 B base | tc | xdp |
|---|---|---|---|---|---|---|
| 1 | 133.8 / 199.9 | 112.9 / 169.1 | 9.9 / 20.6 | 104.8 / 221.5 | 89.1 / 122.2 | 12.2 / 26.4 |
| 2 | 202.2 / 279.6 | 70.8 / 104.5 | 8.5 / 18.8 | 72.4 / 175.7 | 205.9 / 252.4 | 11.0 / 19.7 |
| 4 | 180.8 / 253.8 | 182.5 / 265.2 | 9.7 / 19.0 | 217.0 / 309.2 | 141.3 / 171.1 | 12.6 / 19.9 |
| 8 | 112.7 / 196.4 | 179.4 / 245.3 | 12.8 / 21.5 | 56.3 / 142.5 | 164.9 / 236.4 | 14.1 / 22.8 |
| 16 | 43.0 / 162.0 | 35.4 / 219.4 | 11.1 / 19.9 | 46.6 / 145.4 | 48.9 / 196.7 | 11.0 / 25.3 |
| 32 | 13.5 / 122.5 | 8.1 / 141.5 | 8.9 / 26.5 | 6.9 / 95.1 | 7.2 / 182.6 | 9.4 / 28.2 |
| 64 | 6.2 / 89.7 | 5.3 / 57.8 | 6.6 / 26.0 | 5.8 / 82.8 | 5.5 / 47.9 | 8.5 / 43.1 |

![Latenza p99 a carico comune](pass2/fig_latC_p99.png)

- Con XDP la sonda resta a 7–14 µs di p50 e 19–43 di p99 a ogni N.
- Con TC e baseline va a 50–220 µs di p50 finché il traffico in ingresso è
  alto (N ≤ 8). A N=32–64, con un ingresso di 3–6 kpps, la p50 torna vicina a
  XDP; la p99 no (48–183 µs).
- La latenza di TC e baseline varia molto fra le passate: la p99 differisce
  fino a ~200 µs (466 B, baseline, N=4). Questi numeri vanno letti come ordine
  di grandezza.

**Il meccanismo è aperto.** Due ipotesi spiegano i dati:
- **la moderazione adattiva delle interruzioni** (DIM, attiva come trovata:
  `rx-usecs 8`, `rx-frames 128`);
- **un blocco in testa al poll NAPI**: il doorbell dell'`XDP_TX` della sonda
  suona a fine batch, dopo che ogni pacchetto `XDP_PASS` del batch ha fatto la
  sua strada nello stack o in TC.

XDP vede lo stesso traffico in ingresso sulla stessa coda e resta a ~10 µs.
Questo pesa a favore del secondo meccanismo, ma non lo dimostra. La passata 3
(`latcpu.py`, pronta) li separa: misura pacchetti per poll e interruzioni al
secondo, con la moderazione come trovata e poi spenta, sulla stessa istanza
della variante.

**Aggiornamento 26-11: chiuso** in
[`../day-2026-11-25/replicator/REPORT.md`](../day-2026-11-25/replicator/REPORT.md).
È la moderazione: spenta, il TC scende a 5–14 µs come XDP.

A **metà del proprio NDR** (tabelle in [`tables_ndr.md`](tables_ndr.md)) XDP
sale a 26–107 µs di p50. Il suo carico è 2,5–28× quello di TC e della
baseline, quindi questa riga non confronta le varianti.

## 4. Scallop: il data plane SFU in XDP

Il banco SFU (`sfubench.py`) usa frame da 1200 B, N=2 ricevitori e flussi RTP
con l'estensione Dependency Descriptor. I risultati validi sono questi:

| variante | cosa fa | NDR (Mframes/s out) | conferme |
|---|---|---|---|
| `fc` | replica semplice (`fc_replicator`) | 6.25 | 3/3 |
| `sfu-hi` | `scallop/bpf/sfu`: parse del DD, decisione per ricevitore, riscrittura dei numeri di sequenza; tutti i ricevitori al layer alto, nessuna copia scartata | 4.75 | 3/3 |

- **La logica SFU costa ~24 %** del rate a N=2: parsing del DD con
  `bpf_xdp_load_bytes`, `SequenceRewriter` per ricevitore e stato per-CPU
  passato alle copie.
- La calibrazione misura 2,0000 frame per pacchetto, come atteso.
- **`sfu-ra`** (ricevitori a rate adattato, 1,609 frame per pacchetto attesi)
  ha calibrato correttamente: 1,6090 misurato, 1,6094 atteso. La sua ricerca è
  quella che ha esaurito la memoria (§0) e **non ha un risultato**. Nelle
  finestre registrate passa da 100 % di consegna a 1,75 Mpps in ingresso a
  95–98 % fra 1,78 e 1,88 Mpps.
- Oltre N=2, e la versione TC dell'SFU: non eseguiti.

## 5. Cose che misurano altro (trovate stanotte)

1. **CPU da `/proc/stat`.** Questo kernel non ha `CONFIG_IRQ_TIME_ACCOUNTING` e
   il tick si ferma in idle. Il tempo di hardirq+softirq su un core altrimenti
   idle non finisce in nessuna colonna, e `busy/somma` sottostima: TC a 844 kpps
   veniva letto all'11 %.
   - Corretto in `repbench.cpu_busy()` (1 − idle/tempo reale) e verificato: un
     loop occupato legge 100 %, un core idle 0 %.
   - La passata 3 aggiunge `perf stat -e ref-cycles`, il metodo degli script
     conext del collega.
   - Le colonne CPU delle passate 1 e 2 sono scartate.
2. **NDR a ginocchio.** Baseline e TC oscillano attorno al loro limite, quasi
   tutte le celle sono `‡`, e per questo si usa l'NDR prudente.
3. **Flow stats di TRex.** Riconoscono un pacchetto dall'IP ID: le copie XDP e
   TC lo conservano, i datagrammi nuovi della baseline no (0 su 70 218 contati
   nel gate). Per questo la consegna si conta sui contatori di porta.
4. **Memoria.** I gate controllavano il fan-out, non la memoria (§0). Ora
   `repbench` controlla entrambi.

## 6. Setup

- **DUT**: maestrale, CX-6 Dx `enp52s0f1np1`, `rx_striding_rq off`.
  - Driver clone con srcversion `61C328EB8DF0DC94193FE4D`, identico al nostro
    `.ko` e a quello di `/home/marco/conext`.
- **Generatore**: TRex su grecale (porta 0), preso con `acquire(force=True)`
  dopo che il collega aveva finito. Il monitor ha aspettato 15 minuti senza
  suoi benchmark e senza niente attaccato alla NIC.
- **Traffico**:
  - un solo flusso verso `192.168.101.1:4433`: una sorgente Flexicast o un
    padre Jasper è una sola 5-tupla;
  - i "ricevitori" sono indirizzi il cui MAC è quello di TRex, che conta i
    frame tornati.
- **Steering**:
  - regole ntuple mettono carico e sonda sulla coda 0;
  - l'interruzione della coda 0 è spostata su cpu 5, un core fisico libero;
  - il resto va via RSS sulle code 1..31;
  - il thread della baseline gira su cpu 6.
- **Stato della NIC**: canali, RSS, ntuple, affinità IRQ, governor e
  coalescing sono fotografati prima e ripristinati esattamente dopo ogni
  passata (`nic_before.json` / `nic_after.json` identici). Dopo l'incidente ho
  ripristinato a mano: ricontrollato alle 22:35 contro
  `sfu1/nic_before.json`, tutto identico, nessun programma XDP o filtro TC
  attaccato, coalescing come trovato.

## 7. Metodo

- **NDR**:
  - ricerca esponenziale + binaria, con finestre da 4 s (warmup 2 s, drain
    1 s);
  - criterio: **99,9 % dei frame attesi consegnati** (lo script conext usa
    99 %);
  - poi 3 finestre di conferma allo stesso rate.
- **NDR prudente**: dove le conferme non passano tutte (`‡`), si riporta il
  rate più alto che una finestra di ricerca abbia consegnato sotto quello
  trovato.
- **Latenza**: `bench_common.latency_sample()`, copiato byte per byte dal
  commit `a119111` del branch `conext` (bucket < 10 µs ricostruito). Tre
  carichi: nessuno; comune; metà dell'NDR della variante.
- **Gate prima di ogni passata**: fan-out misurato 4,000 ± 0,001 per tutte e
  tre le varianti, sonda tornata, niente attaccato dopo ogni variante.

## 8. Validazioni prima della notte

- **Kernel, senza NIC (`BPF_PROG_TEST_RUN`)**:
  - `fc_replicator`: 921 controlli fino a N=65 (checksum UDP ricalcolato per
    intero), 0 errori; una mutazione sul checksum incrementale viene presa
    (459 errori).
  - `scallop/bpf/sfu`: 218 107 controlli, 0 errori; tre mutazioni prese.
  - Il `SequenceRewriter` portato in C coincide col C++ di Scallop su ~22 M
    pacchetti.
- **Smoke test Flexicast in netns** (codice del paper, branch `sigcomm-ccr`):
  - `fcmsg` (la loro replica con `sendmmsg`): payload del flusso flexicast
    identici byte per byte ai due ricevitori, `RESULT-NB-STREAM-RECV 9903` a
    entrambi.
  - `tc` (il nostro TC in un namespace router, nel ruolo del replicatore):
    payload identici, `RESULT-NB-STREAM-RECV 9730` a entrambi. I ricevitori
    decodificano un flusso replicato da un terzo nodo con la sorgente
    preservata: è la conferma funzionale del progetto del replicatore.
  - `tcsrc` (TC sull'egress della sorgente): payload identici, ma la sessione
    non si chiude perché la sorgente non registra mai la convalida del percorso
    flexicast (`Seen new path`). **Aperto.**

## 9. Aperto, in ordine

1. Riavvio e correzione del driver (§0): decisione vostra e del collega.
2. Passata 3 (`latcpu.py --ndr-from results/night-2026-11-24/pass1`): CPU vera
   e meccanismo della latenza. Circa 1–2 h.
3. Banco SFU oltre N=2, `sfu-ra` compreso. Solo con il driver corretto.
4. Flexicast end-to-end tra le due macchine: serve fermare il TRex del
   collega.
5. FastClick e DPDK come baseline: driver di distribuzione + hugepage.
6. `tcsrc`; `libnice-dev` per la parte WebRTC di Scallop.

## File

- `pass1/`, `pass2/`: `summary.csv`, `windows.csv` (ogni finestra, contatori
  NIC compresi), figure, `meta.json` (provenienza), `nic_before/after.json`.
- `tables_ndr.md`: tutte le tabelle, generate da `report.py` su entrambe le
  passate.
- `sfu1/`: banco SFU (`fc`, `sfu-hi`; `sfu-ra` incompleto).
- `smoke/`, `smoke-*.log`, `gate/`: validazioni.
- `driver-clone-page-leak.patch`: la correzione del driver, non caricata.
