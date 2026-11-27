# Scallop: le figure del paper sul nostro banco

25–26-11-2026. Grafici in questa cartella, da
`scallop/scripts/paper_figs.py ../repbench/results/day-2026-11-25 results/paper-figs ../repbench/results/day-2026-11-26 meet-all`
(`meet-all/` è l'unione dei quattro run di `meetbench.py`, fatta da
`repbench/merge_meet.py`).

**In breve.** Contro lo stesso SFU software del paper, mediasoup su un core:
- **Riunioni misurate**, con molte riunioni insieme sullo stesso core:
  - gather e inline ne reggono 21–26× mediasoup a ogni dimensione di riunione;
  - la build a copie e broadcast scendono da 26× a P=2 a 9,5× e 7,7× a P=66.

  La stima dal flusso singolo (Fig. 19: gather 27–30×, a copie 15–21×,
  broadcast 8–14×) sopravvaluta, soprattutto per la build a copie e per
  broadcast quando i partecipanti crescono.
- **Capacità su un core**, flusso singolo: il data plane XDP regge 15–30× più
  frame in uscita. Il gather arriva a 27–30× e la build a copie a 15–21×.
- **Massimo di partecipanti per riunione**:
  - XDP: 66, cioè 64 copie del driver più l'originale; a 66 un core regge
    ancora 1,7–5,8 riunioni;
  - mediasoup: circa 30; una riunione da 40 non entra in un core (0,62).
- **Latenza di inoltro** in una chiamata a due: 16,4–16,9 µs end-to-end con
  XDP contro 30,2–30,3 µs con mediasoup, quasi 2×. Il paper riporta 26,8× fra
  Tofino2 e mediasoup, in RTT fra client WebRTC.
- **Latenza dell'ultimo ricevitore**: con 64 ricevitori le XDP stanno a 46–58
  µs, mediasoup a 188 µs (3,3–4,1×). mediasoup aggiunge circa 2,5 µs per
  ricevitore, le XDP 0,46–0,65.

## La baseline: mediasoup

- **Versione e core**: mediasoup 3.32.2 (`scallop/mediasoup/sfu.js`), un
  worker fissato su un core (il 6) come nel loro §2.2. Il core che riceve
  (coda 0, il 5) è a parte, come per le varianti XDP.
- **Il flusso**: RTP "plain" (niente ICE/DTLS), con un producer e un consumer
  per ricevitore. Il flusso è quello del banco: AV1 da 1200 B, il dependency
  descriptor nell'estensione 12.
- **Niente rate adaptation**: mediasoup non negozia il dependency descriptor
  per i consumer, quindi non scarta layer. Il confronto giusto è con `sfu-hi`
  (tutti a banda piena), non con `sfu-ra`.
- **Controllo**: in locale e sul banco inoltra ogni pacchetto (fan-out
  misurato 1,000 e 2,000). Il controllo sul filo campo per campo non vale per
  lui, perché riscrive SSRC e sequenza e manda da una porta per trasporto.

## Fig. 3–4: un core di SFU software (`fig4-capacity.png`)

Rate senza perdite in uscita, Mframes/s, un core che replica:

| N | mediasoup | SFU XDP a copie | gather | broadcast |
|---|---|---|---|---|
| 2 | 0,23 | 4,75 | 6,25 | 3,19 |
| 4 | 0,27 (0/3) | 4,88 | 7,38 | 3,06 |
| 8 | 0,29 | 5,00 | 8,50 | 2,69 |
| 16 | 0,32 (0/3) | 4,91 | 9,51 | 2,66 |
| 32 | satura in calibrazione | 3,68 | 10,0 ▲ | 2,74 |
| 64 | satura in calibrazione | 3,03 | 10,0 ▲ | 2,62 |

(0/3) = nessuna conferma passata al rate trovato: un limite superiore.
▲ = tetto del banco (98 % della linea a 100 Gb/s).

Il paper (§2.2) dice che mediasoup su un core arriva al 100 % di CPU verso 80
partecipanti, in riunioni da 10. Con il loro traffico per partecipante (Tab. 1,
290 pacchetti/s di data plane) fanno 80 × 9 × 290 ≈ 0,21 Mframes/s in uscita.
Il nostro mediasoup satura fra 0,23 e 0,32, con il suo core al 98–100 % in
ogni finestra vicina al rate trovato (`cpu_sock` in `sfu-ms/windows.csv`): il
limite è la sua CPU, non il buffer del socket. L'accordo con 0,21 è solo
indicativo: il nostro mediasoup inoltra RTP in chiaro, il loro cifra e decifra
SRTP per ogni copia. Il nostro lavora meno per pacchetto, quindi il confronto
lo favorisce.

## Fig. 19: riunioni per core (`fig19-meetings.png`)

Il numero è derivato, non misurato. Una riunione di N+1 partecipanti, tutti
con audio e video, fa uscire dall'SFU N(N+1) flussi da 290 pacchetti/s.
Riunioni per core = rate senza perdite / (N(N+1) × 290). Il rapporto con
mediasoup sullo stesso core vale:
- gather: 27–30×;
- a copie: 15–21×;
- broadcast: 8–14×.

Il paper confronta Scallop su Tofino2 con un server software da 32 core:
7–210×. Qui è un core contro un core.

## Fig. 18: riunioni misurate (`fig18-meetings.png`)

Fig. 19 deriva le riunioni dal flusso singolo. Qui sono misurate con molte
riunioni insieme (`repbench/meetbench.py`, 26-11,
`../repbench/results/day-2026-11-26/meet-all/`):
- una riunione di P partecipanti: tutti mandano, a 290 pacchetti/s (Tab. 1), e
  ognuno riceve gli altri P−1;
- un SSRC per partecipante; la mappa dell'SFU tiene fino a 32768 flussi
  (oggetti `scallop/bpf/big/`);
- TRex manda tanti partecipanti quanti ne servono per il carico, ognuno con la
  sua sequenza in ordine;
- rate senza perdite al 99,9 % delle copie consegnate, poi 3 conferme;
- mediasoup con un trasporto per partecipante, con il suo RTCP scartato in
  uscita perché non va contato come consegnato.

Riunioni che un core regge senza perdite:

| P | mediasoup | SFU a copie | broadcast | gather | inline |
|---|---|---|---|---|---|
| 2 | 199 ¹ | 5132 | 5252 | 4771 | 4895 |
| 3 | 99 ¹ | 1668 | 1292 | 2138 ² | 2195 |
| 5 | 37,2 ² | 553 | 414 | 797 | 797 |
| 10 | 9,8 ¹ | 144 | 93,4 | 218 | 224 |
| 20 | 2,4 ² | 33,1 | 21,3 ¹ | 58,9 | 58,9 |
| 30 | 1,07 ² | 12,1 | 9,3 | 26,5 | 27,1 |
| 40 | 0,62 ² | 6,5 | 6,0 ¹ | 15,3 | 15,6 |
| 66 | 0,23 ² | 2,1 ² | 1,7 | 5,7 | 5,8 |

¹ nessuna conferma passata: un limite superiore. ² 1–2 conferme su 3.

- **Massimo di partecipanti per riunione.** Per le build XDP il limite è
  strutturale: 64 copie più l'originale, cioè 66 partecipanti. A 66 un core
  regge ancora 1,7–5,8 riunioni.

  mediasoup su un core regge una riunione da 30 (1,07), non una da 40 (0,62).
  Il suo tetto in uscita è 0,26–0,28 Mframes/s a ogni P da 10 in su. Con
  P(P−1) × 290 ≤ 0,28 M il massimo viene di circa 31 partecipanti. Una
  riunione da 66 gli chiederebbe 4,4 volte quel tetto. A P=10 regge 9,8
  riunioni, cioè 98 partecipanti (un limite superiore): il paper (§2.2) dice
  80, in riunioni da 10.
- **Rapporto con mediasoup a parità di P**:
  - gather e inline: 21–26×;
  - a copie: 9,5–26×;
  - broadcast: 7,7–26×.

  A P=2 le build si equivalgono, perché ogni pacchetto va a un solo ricevitore
  e non c'è niente da copiare. Il vantaggio di gather e inline resta costante
  con P. Quello della build a copie e di broadcast cala, perché la loro uscita
  in frame al secondo non sale con le copie.
- **gather e inline si equivalgono a ogni P.** In uscita salgono con P, da 2,8
  Mframes/s a P=2 a 6,9–7,2 a P=40–66. La build a copie resta fra 2,7 e 3,8
  Mframes/s, broadcast fra 2,2 e 3,1.
- **Contro la stima dal flusso singolo** (puntinato in figura) le riunioni
  misurate sono il 60–100 % per le XDP (mediasoup 50–88 %). Fanno eccezione
  gather e inline a P=2, al 44–45 %. Probabilmente pesano le decine di migliaia di voci della mappa,
  una diversa a ogni pacchetto; non è verificato.

## CPU contro riunioni (`fig-meet-cpu.png`)

La CPU al 10, 25, 50, 75 e 100 % delle riunioni che il core regge. Per le
XDP è il core che riceve e replica. Per mediasoup è quel core più quello del
suo worker, quindi può passare il 100 %.

CPU per riunione, misurata al 50 % del massimo, % di un core:

| P | mediasoup | SFU a copie | broadcast | gather | inline |
|---|---|---|---|---|---|
| 3 | 1,16 | 0,067 | 0,088 | 0,053 | 0,052 |
| 10 | 10,3 | 0,68 | 0,90 | 0,47 | 0,46 |
| 20 | 41,9 | 2,8 | 4,0 | 1,7 | 1,7 |
| 30 | 92 | 7,5 | 9,8 | 3,8 | 3,7 |
| 66 | 448 ³ | 33 | 50 | 17,5 | 17 |

³ Oltre un core: la riunione intera non entra, è il costo estrapolato.

- **La CPU sale quasi in linea con le riunioni.** Al massimo il core è al
  90–100 % per tutte le build XDP: il limite è la CPU, non la linea né la
  mappa.
- **A P=20 una riunione costa a mediasoup il 42 % di un core** (la ricezione
  del kernel più il worker). Gather e inline ne usano l'1,7 %.

## Fig. 15: latenza di inoltro (`fig15-fwdlat-cdf.png`)

**TRex non poteva misurarla per mediasoup.** TRex riconosce i suoi pacchetti
di latenza dall'IP ID, e un kernel che rispedisce il pacchetto (mediasoup) lo
riscrive. Le varianti XDP lo lasciano intatto, e lì TRex misura (a N=1,
1000 pacchetti/s: 6–14 µs di mediana, `../repbench/results/day-2026-11-25/sfu-fwdlat/`).

**Per misurare tutte le varianti allo stesso modo**
(`scallop/scripts/fwdlat_e2e.py`, `scallop/test/rtpclock.py`):
- un mittente RTP e un ricevitore in due namespace di grecale, l'SFU su
  maestrale;
- la latenza è in un senso, sullo stesso orologio (timestamp del kernel in
  ricezione);
- 300 pacchetti/s (la loro chiamata ne ha circa 290), 20 s, moderazione degli
  interrupt di maestrale come di default e spenta.

µs:

| variante | default p50 | p99 | spenta p50 | p99 |
|---|---|---|---|---|
| fc (replica semplice), a copie | 16,6 | 118 | 16,4 | 20 |
| fc, gather | 16,7 | 119 | 16,5 | 116 |
| fc, broadcast | 16,7 | 116 | 16,4 | 118 |
| SFU a copie | 16,9 | 121 | 16,4 | 121 |
| SFU gather | 16,6 | 118 | 16,5 | 118 |
| SFU broadcast | 16,7 | 120 | 16,6 | 20 |
| mediasoup | 30,2 | 138 | 30,3 | 38 |

- **In mediana mediasoup aggiunge 13,5 µs** a un percorso che con XDP costa
  16,5 µs end-to-end (due attraversamenti del filo e i due kernel di grecale):
  1,8×. Fra le build XDP non c'è differenza misurabile in mediana (16,4–16,9).
- **La coda a 110–130 µs non è spiegata**: un 5–12 % di pacchetti la ha in
  tutte e 7 le misure con la moderazione di default, e manca in 3 delle 7 con
  la moderazione spenta (fc, SFU broadcast, mediasoup). Quindi la moderazione
  di maestrale contribuisce, ma non spiega tutto. La moderazione di grecale,
  mai toccata, è la prima candidata; il mittente in Python l'altra. Non è
  propria di nessuna variante, mediasoup compreso, e non va letta come una
  differenza fra varianti.
- **Il paper misura altro**: RTT fra due client WebRTC, con Tofino che inoltra
  a velocità di linea contro un server con mediasoup. Il rapporto 26,8× non è
  riproducibile su un server, dove anche XDP passa dalla NIC e dalla memoria
  dell'host. Si riproduce la direzione, non il fattore.

## Latenza contro il numero di ricevitori (`fig-oml-n.png`)

Stessa misura di Fig. 15, ma con N ricevitori, un socket ciascuno su grecale
(`rtpclock.py recvn`, 26-11, `../repbench/results/day-2026-11-26/sfu-fwdlat-e2e-n/`).
Per pacchetto si registrano la copia arrivata per prima e quella arrivata per
ultima (la OML di Onyx). 300 pacchetti/s, 20 s, 1200 B. Ogni pacchetto è
arrivato a tutti i ricevitori, tranne 2 su 6000 per mediasoup con la
moderazione spenta, in tutti e 7 i punti.

p50 dell'ultimo ricevitore, moderazione di maestrale come trovata, µs:

| N | 1 | 2 | 4 | 8 | 16 | 32 | 64 | prima copia a 64 |
|---|---|---|---|---|---|---|---|---|
| SFU a copie | 16,4 | 17,8 | 18,7 | 22,5 | 25,5 | 31,5 | 55,5 | 29,3 |
| SFU gather | 16,7 | 17,7 | 18,4 | 21,8 | 24,2 | 30,7 | 45,7 | 23,4 |
| SFU inline | 17,0 | 17,7 | 18,2 | 21,2 | 24,4 | 33,9 | 50,9 | 22,6 |
| SFU broadcast | 16,7 | 17,4 | 19,2 | 22,0 | 26,3 | 32,8 | 57,5 | 31,5 |
| mediasoup | 29,9 | 32,5 | 40,1 | 50,2 | 75,2 | 147,8 | 187,5 | 29,1 |

- **mediasoup aggiunge circa 2,5 µs per ricevitore**, perché manda le copie
  una per volta dal suo worker. La sua prima copia resta a 29–31 µs a ogni N.
  L'ultima va da 30 µs a N=1 a 188 µs a N=64.
- **Le build XDP aggiungono 0,46–0,65 µs per ricevitore**: da 16–17 µs a N=1
  a 46–58 µs a N=64.
- **Rapporto con mediasoup**: 1,8× a N=1, 3,3–4,1× a N=64. Con la moderazione
  di maestrale spenta mediasoup arriva a 280 µs a N=64, le XDP a 53–60.
- **Fra le build XDP, a N=64, la misura non separa le modalità.** Fra prima e
  ultima copia passano 23–36 µs (0,37–0,56 µs per copia), molto più di quanto
  costi produrle su maestrale. Da dove venga non è isolato: lo stesso vale per
  il replicatore (`../repbench/results/day-2026-11-26/clonedlat/REPORT.md`),
  dove la distanza per copia cambia con la taglia senza una regola chiara.
- **Il p99 parte già da 115–125 µs a N=1**, in ogni build, mediasoup compreso
  (134), con la moderazione accesa o spenta. I p99 della figura non vanno
  letti come differenze fra le build. La coda non è isolata:
  - il 25-11, alla stessa frequenza, mancava in 3 delle 7 misure con la
    moderazione spenta (circa 20 µs per fc e SFU broadcast, 38 per
    mediasoup, Fig. 15);
  - al replicatore a 1000 pacchetti/s il p99 a N=1 è di 23–24 µs;
  - maestrale ha solo POLL/C1.

  Candidati: lo stato C6 di grecale (soglia di 800 µs, quindi raggiungibile
  anche a 1000 pacchetti/s; il governor è `powersave`), la moderazione di
  grecale, il mittente in Python.

## Cosa resta fuori

- **Fig. 16–17** (rate adaptation e frame rate con perdite): servono client
  WebRTC veri. Lo scarto L1T3 è verificato sul filo: copie per pacchetto
  uguali al modello.
- **Fig. 27** (overhead di ritrasmissione di S-LR): il nostro riscrittore è il
  loro portato in C, identico su 22 milioni di pacchetti. Rifarla vorrebbe
  dire rigirare il loro modello.

## Segnalato

1. **mediasoup a N=4 e 16 non passa nessuna conferma**, e a N=32 e 64 satura
   già alla calibrazione: lì il suo tetto si legge come circa 0,3 Mframes/s, non
   come un punto per N.
2. **La prima misura di mediasoup era sporca**: i suoi sender report RTCP, letti
   come RTP dal ricevitore, davano latenze assurde agli estremi. È stata
   rifatta con il filtro RFC 5761 (`../repbench/results/day-2026-11-25/sfu-fwdlat-e2e-ms/`).
   Le varianti XDP non mandano RTCP e la loro misura è valida.
3. **La coda** andrebbe isolata prima di confrontare i p99: C6 e moderazione
   spenti su grecale, mittente in C, CPU isolate. Non toccato: la macchina è
   condivisa.
4. **Riunioni, punti rifatti** (`day28.sh`):
   - mediasoup a P = 30, 40 e 66 era fallito alla calibrazione: a 10 kpps in
     ingresso usciva più di quanto inoltra. Ora `meetbench.py` calibra al rate
     da cui parte la ricerca, se è più basso.
   - gather a P=66 aveva consegnato 65,013 frame per pacchetto contro 65. Al
     secondo tentativo ne ha consegnati 65,0000; il primo resta non spiegato.
5. **Un punto della CPU è escluso**: mediasoup a P=66 al 10 % del suo rate.
   Era un solo mittente, e il profilo (`repbench/profiles/rtp_meet.py`) in quel
   caso mandava ogni pacchetto con la stessa sequenza (65535, visto con
   `stl-sim`), quindi mediasoup lo scartava come ripetuto. Il profilo è
   corretto (con `stl-sim` ora conta 0, 1, 2…); il punto non è stato rifatto.
6. **Conferme**: mediasoup a P = 2, 3 e 10 e broadcast a P = 20 e 40 non
   passano nessuna delle 3 conferme. Lì il numero è un limite superiore.
