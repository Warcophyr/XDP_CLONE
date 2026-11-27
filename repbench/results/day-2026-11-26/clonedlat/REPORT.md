# Latenza delle copie: sonda clonata in TRex, poi prima e ultima copia fuori da TRex

26-11-2026, `repbench/day22.sh`–`day26.sh`. Un core di maestrale, il driver
del collega con gather (257ED2CD).

**In breve.**
- **Con la sonda clonata, TRex dà 40–45 µs per le modalità XDP da 1–2 copie in
  su, in modo piatto.** È il gradino di TRex che riceve una raffica di frame (lo
  stesso valore del README del microbenchmark), non il datapath: fuori da TRex,
  la stessa cosa sta a 16–23 µs fino a 8 copie.
- **Fuori da TRex** (un socket per copia su grecale, timestamp del kernel):
  - la **prima copia** resta a 15–20 µs da 0 a 16 copie;
  - l'**ultima** cresce con le copie: 17 µs senza copie, 25–31 µs a 16 copie;
  - a 64 copie e 74 B, TC arriva a **118 µs** contro 29–49 µs delle XDP;
  - a 1400 B, a 64 copie, tutte le modalità stanno fra 75 e 116 µs. Fra
    prima e ultima copia le XDP mettono 53–82 µs, molto più di quanto costino
    maestrale e il filo. Da dove venga non è spiegato.
- **TC costa circa 1,6 µs per copia**, quanto dicono i suoi cicli per frame
  (6137 a 3,7 GHz).

## 1. Sonda clonata in TRex (`fig_clonedlat_*.png`)

È il test di latenza del microbenchmark (`core-sweep.py`): 1000 sonde/s, sotto
500 000 frame/s di carico, 3 finestre da 4 s. L'unica differenza è che la sonda
va sulla porta clonata (`repbench/profiles/multicore-lat-cloned.py`, via
`repbench/clonedlat.py`). TRex riceve copie + 1 frame per sonda e li mette tutti
nell'istogramma (`lat_probe_delivery` = copie + 1 in ogni punto).

Quattro run:

| run | loader | moderazione | file |
|---|---|---|---|
| clonata | `while (1)` | come trovata | `..._clonedprobe.csv` |
| clonata | `pause()` | come trovata | `..._cloned-nospin.csv` |
| non clonata | `pause()` | come trovata | `..._uncloned-nospin.csv` |
| clonata | `pause()` | spenta | `..._cloned-nospin-modoff.csv` |
| non clonata | `pause()` | spenta | `..._uncloned-nospin-modoff.csv` |

Più un controllo non clonato, con il `while (1)` e la moderazione come trovata,
a 0, 2 e 3 copie (`..._uncloned023.csv`).

**Il `while (1)` è tolto** dai sei loader del driver clone (a copie, gather e
inline, normali e `-tstamp`) nella worktree `conext`. Al suo posto c'è
`pause()`; gli oggetti BPF non sono cambiati. TC e broadcast lo usavano già.

p50 a 64 B, moderazione spenta, µs (sonda clonata / non clonata):

| copie | 0 | 1 | 2 | 4 | 8 | 16 |
|---|---|---|---|---|---|---|
| gather | 9 / 13 | 38 / 17 | 41 / 20 | 45 / 9 | 43 / 25 | 45 / 25 |
| inline | 16 / 18 | 20 / 17 | 42 / 19 | 41 / 35 | 43 / 10 | 42 / 47 |
| broadcast | 13 / 9 | 36 / 15 | 34 / 15 | 45 / 12 | 25 / 14 | 44 / 15 |
| TC | 12 / 9 | 14 / 7 | 15 / 10 | 15 / 19 | 22 / 17 | 19 / 15 |

- **XDP**: con la sonda clonata il p50 va sul piano di circa 43 µs. Le copie
  XDP arrivano a TRex attaccate una all'altra.
- **TC**: le due sonde quasi coincidono. Le sue copie escono distanziate di
  circa 1,6 µs, e il piano non compare.
- **1400 B**: tutte le modalità, clonate e non, stanno a 18–50 µs senza
  andamento. È un pavimento comune, non le copie.
- **Fra un punto e l'altro**, cioè fra un caricamento del programma e l'altro,
  il p50 salta di 10–25 µs anche con la moderazione spenta e senza
  `while (1)` (a copie, 64 B, sonda non clonata: 9, 35, 34, 38, 20, 25,
  43 µs). Dentro un punto le 3 finestre variano di meno di 1 µs. Questa
  variabilità non è spiegata.
- **La moderazione** pesa su TC (sonda non clonata, 64 B: 14–231 µs se è
  accesa, 7–19 se è spenta) e poco sulle XDP.

## 2. Prima e ultima copia, fuori da TRex (`../rep-fwdlat-e2e-n/`)

`scallop/scripts/fwdlat_e2e.py` con `FWDLAT_FANOUTS` e `FWDLAT_SIZES`:
- il replicatore di Flexicast nelle cinque modalità (`fc`, `fc-gather`,
  `fc-inline`, `fc-bcast`, `tc`);
- mittente e ricevitori in due namespace di grecale, un socket per copia;
- timestamp del kernel in ricezione (`scallop/test/rtpclock.py recvn`);
- 1000 pacchetti/s per 10 s, 74 e 1400 B, moderazione di maestrale come
  trovata e spenta;
- nessun altro carico, con TRex spento.

Per pacchetto si registrano la prima copia, l'ultima e la distanza fra le due.
In tutti i 128 punti ogni pacchetto è arrivato a tutti i ricevitori.

p50, moderazione spenta, µs, ultima / prima copia:

| 74 B | 0 | 1 | 2 | 4 | 8 | 16 | 64 copie |
|---|---|---|---|---|---|---|---|
| a copie | 15,9 † | 16,9 / 16,1 † | 17,2 / 16,3 | 18,5 / 16,5 | 23,0 / 17,0 | 25,0 / 16,0 | 29,1 / 22,7 |
| gather | 15,5 † | 16,8 / 15,7 | 17,0 / 15,5 | 18,3 / 16,4 | 20,2 / 15,9 | 27,8 / 18,3 | 37,2 / 21,5 |
| inline | 16,2 † | 16,3 / 15,4 | 18,3 / 16,1 | 18,3 / 16,4 | 20,6 / 15,3 | 24,7 / 16,9 | 49,0 / 21,8 |
| broadcast | 15,9 † | 17,3 / 16,2 | 18,1 / 16,9 | 18,7 / 16,9 | 20,7 / 17,2 | 27,1 / 19,1 | 35,2 / 27,3 |
| TC | 16,3 † | 18,2 / 16,6 | 19,4 / 17,2 | 20,2 / 16,7 | 23,2 / 16,6 | 30,2 / 18,6 | **118,1** / 16,6 |

| 1400 B | 0 | 1 | 4 | 8 | 16 | 64 copie |
|---|---|---|---|---|---|---|
| a copie | 17,1 | 17,6 / 16,9 | 20,1 / 18,2 | 22,8 / 19,1 | 31,2 / 20,1 | 109,5 / 29,5 |
| gather | 17,1 | 18,1 / 17,4 | 19,4 / 16,9 | 21,9 / 16,5 | 26,6 / 18,6 | 74,6 / 20,8 |
| inline | 17,8 | 18,0 / 17,3 | 21,5 / 18,1 | 21,6 / 17,1 | 26,6 / 17,7 | 101,4 / 20,3 |
| broadcast | 16,8 | 18,1 / 17,1 | 21,1 / 18,3 | 22,9 / 18,5 | 28,7 / 20,1 | 112,7 / 31,5 |
| TC | 17,7 | 19,5 / 17,8 | 21,5 / 17,0 | 25,2 / 17,9 | 31,0 / 18,3 | 116,2 / 17,2 |

† Rifatti dopo (`day27.sh`, `../rep-fwdlat-e2e-n-74fix/`): nel primo run il
ricevitore voleva 34 byte di payload e a 74 B sono 32, quindi i punti a 74 B
con 1 ricevitore, e con 2 per la build a copie, erano vuoti. Il resto della
tabella è del primo run. Il rifacimento ha ripetuto anche i punti a 2
ricevitori delle altre modalità: stanno entro 0,6 µs dal primo run.

- **La prima copia è ferma** a 15–20 µs fino a 16 copie. A 64 copie sale a
  17–32 µs.
- **L'ultima cresce con le copie, fino a 16 di circa 0,6 µs per copia**, uguale
  per tutte le modalità. Le XDP producono una copia in 42–240 ns (cicli per
  frame a un core), e sul filo una copia da 74 B passa in pochi ns. Il resto
  sta dopo, probabilmente nella ricezione di grecale, che mette il timestamp
  software a una copia per volta. Non è isolato.
- **A 64 copie e 74 B le modalità si separano**:
  - TC fa 101 µs fra prima e ultima copia, circa 1,6 µs per copia. Torna con i
    6137 cicli per frame di TC a 64 B (1,66 µs).
  - Le XDP fanno 7–28 µs.
- **A 1400 B e 64 copie** le XDP fanno 53–82 µs fra prima e ultima copia, TC
  99. Sul filo 65 frame da 1400 B sono 7,3 µs, e il core di maestrale regge
  6–9 Mframes/s a quella taglia, cioè 7–11 µs per 64 copie. I 53–82 µs non
  vengono quindi né da maestrale né dal filo, e la misura lì non separa le
  modalità.
- **La distanza per copia non segue una regola chiara**, a 64 copie:
  - 0,1–0,45 µs a 74 B;
  - 0,8–1,3 µs a 1400 B;
  - 0,37–0,56 µs con la SFU di Scallop a 1200 B e 300 pacchetti/s
    (`../sfu-fwdlat-e2e-n/`).

  Il primo sospetto è la ricezione di grecale, ma 1200 e 1400 B non bastano a
  spiegare un fattore 2–3. Non è spiegata.
- **La moderazione come trovata o spenta cambia poco**, a 1000 pacchetti/s.

## Segnalato

1. **La latenza con la sonda clonata in TRex non va usata per le XDP**: il
   piano di circa 43 µs è del generatore.
2. **La variabilità del p50 fra un caricamento e l'altro** (10–25 µs) nella
   misura con TRex resta da capire. Non viene né dal `while (1)` né dalla
   moderazione.
3. **Da dove venga la distanza fra prima e ultima copia** (fino a 1,3 µs per
   copia a 1400 B, contro 0,24 µs al massimo per produrla su maestrale) non è
   spiegato. I timestamp hardware della NIC di grecale isolerebbero la sua
   ricezione, ma vuol dire cambiarne la configurazione (non fatto).
4. **Il `while (1)` è tolto solo nella worktree `conext`**. Nel repo principale
   (`microbenchmark/apps`, branch `inline`) quattro loader lo hanno ancora.
   Niente commit.
