# Scallop su maestrale: quanto costa la logica SFU, in tre build

Due sweep del 25-11-2026 con `sfubench.py`: il primo, 14:33–15:24 UTC, fa
N = 2, 4, 8 e parte di 16 (questa cartella), poi si ferma alla guardia di
memoria; il secondo, 16:17–17:01 UTC, fa N = 16, 32, 64 per intero
(`../sfu-part2/`).

**In breve.** Il data plane della SFU in XDP con il gather regge più della
build a copie a ogni N, e il vantaggio cresce con N. Con `sfu-ra`, che non
tocca mai il tetto del banco, è 1,3× a N=2, 1,9× a N=16 e 3,0× a N=64. Con
`sfu-hi` il gather arriva alla linea a 100 Gb/s da N=32. `BPF_F_BROADCAST`,
senza driver clone, è sempre il più lento: 0,5–0,9× la build a copie. La logica
SFU costa il 15–24 % del rate rispetto alla replica semplice (`fc`) nella build
a copie, fino a N=16.

## Cosa si misura

- **Lo stesso nodo e gli stessi pacchetti**: TRex su grecale manda un flusso RTP
  AV1 da 1200 B con il dependency descriptor; maestrale lo replica a N
  indirizzi il cui MAC è quello di TRex.
- **Tre programmi**:
  - `fc`, il replicatore di Flexicast, il pavimento;
  - `sfu-hi`, la SFU con tutti i ricevitori a banda piena: il descrittore è
    letto e ogni riscrittore di sequenza gira, niente è scartato;
  - `sfu-ra`, la SFU con i ricevitori a turno a banda piena, media e bassa:
    L1T3 scarta una parte delle copie.
- **Tre build**: a copie (una pagina per copia), `-gather` (pagina condivisa,
  header nel descrittore TX, mellanox-clone-xdp 132296b), `-bcast`
  (`BPF_F_BROADCAST` su una devmap, kernel stock).
- **Il rate**: il più alto con il 99,9 % delle copie consegnate, poi tre
  conferme a quel rate. La CPU del core che replica è misurata a un carico
  comune di 100 000 pacchetti/s in ingresso.
- **Ogni variante passa un controllo sul filo prima di essere misurata**:
  header SFU, payload identico fra le copie, insieme L1T3 per template id,
  sequenza dei ricevitori che non scartano mai. Tutte e nove passano.
- **Driver**: la build del collega di mellanox-clone-xdp 3878b06 (branch
  `gather`, con la correzione del leak), srcversion `257ED2CD633D99381780AE8`.

## Risultati

Rate senza perdite in uscita, Mframes/s. Fra parentesi le conferme passate su
3, quando non sono tutte.

| programma | build | N=2 | N=4 | N=8 | N=16 |
|---|---|---|---|---|---|
| fc | a copie | 6,25 | 6,13 | 5,88 | 5,84 (2/3) |
| fc | gather | 10,01 ▲ | 10,01 ▲ | 10,01 ▲ | 10,01 ▲ |
| fc | broadcast | 4,00 | 3,81 | 3,06 | 2,94 (1/3) |
| sfu-hi | a copie | 4,75 | 4,88 | 5,00 | 4,81 |
| sfu-hi | gather | 6,25 | 7,38 | 8,50 | — |
| sfu-hi | broadcast | 3,19 | 3,06 | 2,69 | — |
| sfu-ra | a copie | 4,12 | 4,33 | 4,14 | — |
| sfu-ra | gather | 5,23 | 6,28 (1/3) | 7,00 | — |
| sfu-ra | broadcast | 2,61 | 2,64 (2/3) | 2,29 (2/3) | — |

▲ = il tetto della ricerca, 98 % della linea a 100 Gb/s: `fc` con il gather
non ha perso niente fino al massimo che il banco può offrire, e il suo limite
non è misurato.

CPU del core che replica a 100 000 pacchetti/s in ingresso:

| programma | build | N=2 | N=4 | N=8 | N=16 |
|---|---|---|---|---|---|
| fc | a copie | 8,8 % | 11,3 % | 18,1 % | 28,5 % |
| fc | gather | 8,5 % | 10,3 % | 12,3 % | 18,3 % |
| fc | broadcast | 15,2 % | 21,1 % | 35,3 % | 44,2 % |
| sfu-hi | a copie | 12,9 % | 15,6 % | 19,5 % | 34,1 % |
| sfu-hi | gather | 10,0 % | 11,6 % | 15,1 % | — |
| sfu-hi | broadcast | 16,2 % | 25,1 % | 33,1 % | — |
| sfu-ra | a copie | 11,0 % | 15,5 % | 18,5 % | — |
| sfu-ra | gather | 10,1 % | 11,0 % | 14,6 % | — |
| sfu-ra | broadcast | 15,9 % | 19,5 % | 32,5 % | — |

Copie per pacchetto con `sfu-ra`, misurate sul filo al carico comune: 1,6094 a
N=2, 3,0156 a N=4, 5,6405 a N=8. Il modello (alto tiene 64 template su 64,
medio 39, basso 26) dà 1,6094, 3,0156, 5,6406.

## Come leggerli

- **Il gather separa di più la SFU che la replica semplice**: la build a copie
  fa una pagina e un memcpy di 1200 B per copia, la gather costruisce solo un
  header da 46 B nei metadata. Il costo che toglie cresce con N, e il rapporto
  sale da 1,3× a 1,7×.
- **Il broadcast scende con N in tutti e tre i programmi**: a N=8 il core è al
  33–35 % a 100 000 pacchetti/s, contro il 15–20 % delle altre due build. Ogni
  copia è un frame clonato dal kernel e passato da un programma di egress
  della devmap.
- **La build a copie è piatta in N** (5,8–6,3 per `fc`, 4,8–5,0 per `sfu-hi`):
  il limite è per frame in uscita, non per pacchetto in ingresso.

## Segnalato, serve una decisione

1. **Conferme incomplete.** I punti con meno di 3 conferme su 3 sono su un
   ginocchio: il rate trovato regge a volte sì e a volte no. Vanno letti come
   un limite superiore, o rifatti con più ripetizioni.
2. **Lo sweep si è fermato alla guardia di memoria**, durante `sfu-hi-gather`
   a N=16: la memoria del kernel non contabilizzata era a 2,53 GB contro
   1,00 GB all'inizio. Dopo il detach torna a 1,1 GB: il percorso a pagina
   condivisa tiene ~1,5 GB finché il programma è attaccato. Non è un leak, ma
   la guardia (1,5 GB di crescita) era troppo stretta: portata a 4 GB in
   `repbench.py` e in `flexicast/scripts/e2e.sh`.
3. **Gli oggetti di `fc` sono stati ricompilati alle 15:19 UTC**, durante lo
   sweep, con la riscrittura della porta per ricevitore. Qui la porta è 0 per
   tutti e il ramo non viene mai preso; le istruzioni del resto sono identiche
   (controllato con `objdump`). Le righe `fc` gather e broadcast a N=16 sono
   state misurate con la build nuova, le altre con la vecchia.
4. **Nessuna baseline di Scallop**: il loro modello software ha bisogno di
   `libnice`, che su maestrale non c'è. Questi numeri dicono il prezzo della
   logica SFU rispetto a una replica semplice, non un confronto con Scallop.

## Seconda parte: N = 16, 32, 64

Rate senza perdite in uscita, Mframes/s; tra parentesi le conferme quando non
sono 3 su 3. ▲ = tetto della ricerca (98 % della linea a 100 Gb/s).

| programma | build | N=16 | N=32 | N=64 |
|---|---|---|---|---|
| fc | a copie | 5,75 | 4,26 (2/3) | 3,50 (0/3) |
| fc | gather | 10,01 ▲ | 10,01 ▲ | 10,01 ▲ |
| fc | broadcast | 2,98 | 3,09 (2/3) | 2,80 (1/3) |
| sfu-hi | a copie | 4,91 | 3,68 | 3,03 |
| sfu-hi | gather | 9,51 | 10,01 ▲ | 10,01 ▲ |
| sfu-hi | broadcast | 2,66 | 2,74 (1/3) | 2,62 (2/3) |
| sfu-ra | a copie | 4,18 | 3,56 | 2,97 |
| sfu-ra | gather | 8,05 (2/3) | 8,60 (1/3) | 8,84 |
| sfu-ra | broadcast | 2,23 | 2,09 | 2,09 |

- **N=16 misurato due volte**: dove il primo sweep ci era arrivato, i due
  danno lo stesso numero entro il 2 % (`fc` a copie 5,84 e 5,75, broadcast
  2,94 e 2,98, `sfu-hi` a copie 4,81 e 4,91). Il primo sweep aveva meno
  conferme in quei punti.
- **La build a copie scende con N** oltre 16 (`sfu-hi`: 4,91 → 3,03), il
  gather no: `sfu-ra` con gather sale da 8,05 a 8,84.
- **Il broadcast resta piatto** intorno a 2,1–3,1, quindi il suo distacco dalla
  build a copie si riduce: 0,54× a N=16, 0,86× a N=64 per `sfu-hi`.
- **Copie per pacchetto con `sfu-ra`**: 11,078, 21,766 e 43,328 misurate con il
  gather al carico comune, contro 11,078, 21,766 e 43,328 del modello.

## Segnalato, seconda parte

5. **La CPU al carico comune non è confrontabile a N ≥ 32** per le build a
   copie e broadcast: 100 000 pacchetti/s in ingresso sono 3,2 e 6,4 Mframes/s
   in uscita, più di quanto reggano. Il core è al 100 % e consegnano meno di N
   copie per pacchetto (`fc` broadcast a N=32: 30,7 su 32; `fc` a copie a
   N=64: 34,8 su 64). Lì vale solo il rate senza perdite.
6. **`fc` a copie a N=64 ha 0 conferme su 3**: il 3,50 è un limite superiore,
   non un rate che regge.

## Latenza (25-11, 21:41–22:14 UTC, `../sfu-lat/`)

`sfubench.py --lat-only`: la sonda di repbench (1000 pacchetti/s, non clonata,
sulla stessa coda e sullo stesso core del media) accanto al flusso RTP, in due
punti per variante e N: il carico comune (100 000 pacchetti/s in ingresso) e la
metà del rate senza perdite trovato negli sweep. La sonda torna a TRex dal
kernel in tutte e nove le varianti (il programma SFU non instrada, quindi
nemmeno `fc` lo fa qui). p50/p99 in µs; (consegna %, core %).

**Carico comune**

| variante | N=2 | N=8 | N=16 | N=32 | N=64 |
|---|---|---|---|---|---|
| fc | 82/90 (100, 7) | 108/199 (100, 15) | 230/299 (100, 29) | 176/734 (100, 68) | 15024/19947 (**54**, 100) |
| fc-gather | 15/130 (100, 9) | 21/195 (100, 11) | 19/30 (100, 18) | 44/198 (100, 24) | 125/396 (100, 41) |
| fc-bcast | 62/197 (100, 13) | 438/575 (100, 24) | 56/376 (100, 45) | 9908/19790 (**97**, 100) | 25000/29900 (**47**, 100) |
| sfu-hi | 95/296 (100, 9) | 261/398 (100, 18) | 37/173 (100, 34) | 170/456 (100, 93) | 25000/29900 (**48**, 100) |
| sfu-hi-gather | 225/299 (100, 6) | 92/100 (100, 13) | 17/358 (100, 22) | 29/398 (100, 34) | 96/200 (100, 60) |
| sfu-hi-bcast | 15/20 (100, 14) | 537/599 (100, 31) | 135/398 (100, 52) | 15000/19900 (**83**, 100) | 25000/29900 (**40**, 100) |
| sfu-ra | 16/191 (100, 11) | 44/197 (100, 18) | 30/197 (100, 29) | 39/196 (100, 53) | 15000/19900 (**68**, 100) |
| sfu-ra-gather | 32/80 (100, 10) | 139/295 (100, 12) | 25/193 (100, 20) | 113/198 (100, 28) | 82/199 (100, 49) |
| sfu-ra-bcast | 301/398 (100, 12) | 32/89 (100, 29) | 58/191 (100, 46) | 271/2617 (100, 93) | 23881/29878 (**49**, 100) |

**Metà del rate senza perdite**: nessuna variante perde a nessun N; mediane
fra 20 e 336 µs, p99 fra 40 e 600 µs, core fra il 31 e il 61 %
(`../sfu-lat/latency.csv`).

- **Il gather è l'unica build che regge il carico comune a N=64**: con la SFU
  82–96 µs di mediana senza perdite, mentre a copie e broadcast saturano il
  core e la sonda aspetta 15–25 ms in coda.
- **A carico basso la sonda non misura il replicatore**: i valori non hanno un
  andamento (sfu-hi-gather: 225 µs a N=2 con il core al 6 %, 17 µs a N=16). Con
  il core quasi fermo conta la moderazione degli interrupt, come nella passata
  3 di repbench. Per un confronto di latenza fra le build serve la moderazione
  spenta.
- **I p99 sono a gradini** (199, 299, 398, 19 900...): sono i bordi del
  istogramma di latenza di TRex, quindi la coda è approssimata.

## Segnalato, latenza

7. **Latenza con la moderazione degli interrupt accesa**: i numeri a carico
   basso non sono confrontabili fra le build. Va rifatta con la moderazione
   spenta (`tune.sh` o il modo di `latcpu.py`), se serve un confronto di
   latenza.
