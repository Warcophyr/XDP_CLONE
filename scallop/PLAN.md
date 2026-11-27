# Scallop sul driver clone — piano

Stato al 24-11-2026, sera. Codice scritto e verificato **senza mandare pacchetti**
(test differenziale in userspace e `BPF_PROG_TEST_RUN` nel kernel).

## Cosa è Scallop, e cosa ne prendiamo

Scallop (Michel et al., SIGCOMM'25) è un SFU WebRTC il cui data plane gira su
Tofino (o BlueField-3): per ogni pacchetto media di un mittente, una copia per
ogni ricevitore della riunione, con indirizzo/porta del ricevitore, sorgente
l'SFU, e per i ricevitori con rate adaptation lo scarto dei layer AV1 (regola
L1T3 sul template id del dependency descriptor) più la riscrittura del numero di
sequenza RTP perché il ricevitore non veda buchi. Su BF3 la replica è
mirror + ricircolo ad albero binario: BF3 "cannot replicate in bulk". È
esattamente quello che `XDP_CLONE_TX` fa in una passata.

Riferimento per la semantica: **il modello software C++** (`DataPlaneModel` +
`SequenceRewriter` + `L1T3`), non il percorso Tofino pubblicato, che non fa
davvero né rate adaptation né riscrittura (il P4 non imposta mai
`AV1_LAYER_DROP`, il dispatch del control plane è incompleto — dettagli nel
rapporto d'analisi del repo, riassunti sotto).

## Cosa c'è (verificato)

| pezzo | stato |
|---|---|
| `bpf/seq_rewriter.h` | port C di `p4sfu::SequenceRewriter`, compila come BPF e come C host. **Test differenziale** (`test/rewriter_diff.cc`, contro il C++ di scallop): ~22 M pacchetti su 3 seed, flussi con frame da 1–6 pacchetti, scarti, perdite, riordini, duplicati, salti di frame, wrap a 16 bit: **0 differenze** |
| `bpf/sfu.bpf.c` | data plane XDP: match `(src ip, src port, SSRC)`, una copia per ricevitore, sorgente → SFU:3000, checksum UDP a zero (come il P4), DD AV1 (profili one-byte e two-byte), L1T3 per ricevitore, rewriter per (stream, ricevitore). Originale → primo ricevitore che tiene il pacchetto (r0); se nessuno lo tiene, niente clone e tutti i rewriter contano lo scarto; stato originale→copie in uno slot per-CPU. STUN/RTCP feedback → `XDP_PASS` (all'agent), SR replicati intatti. Solo build plain (l'inline per ora no). **Passa il verifier stock** |
| `test/prog_run.c` | il programma nel kernel con `BPF_PROG_TEST_RUN`: originale + ogni copia sull'uscita della precedente, come il driver; 6 ricevitori (hi, mid, lo, con/senza svc), 20 000 pacchetti video, caso tutti-scartano, audio, SR, STUN/NACK/SSRC ignoto. **218 107 controlli, 0 errori.** Mutazioni (r0 non saltato, seq preso dal pacchetto nelle copie, regola L1T3 alterata): **tutte prese** |

Due correzioni rispetto al modello, dichiarate (vedi "Da decidere"):
`data_plane_model.cc:247` fa `return` al primo scarto (i ricevitori successivi
perdono il pacchetto) e riscrive il seq nel buffer condiviso (il rewriter del
ricevitore k legge l'uscita del k-1). Qui ogni ricevitore ha la sua decisione e
parte dal seq del mittente.

## Fasi

1. **Fatto**: data plane plain + verifiche senza pacchetti.
2. **Loader `sfuctl`** da un file di stream (la stessa fonte per XDP e per il
   modello, via un finto controller che manda `add_stream` all'agent su :3302 nel
   formato di `lib/rpc.cc`).
3. **Generatore sintetico** di RTP AV1 L1T3 (pcap per TRex e fixture), con: id
   dell'estensione DD come parametro (12 nel modello e nel P4, 13 nell'SDP del
   controller — vanno allineati), key frame in profilo two-byte, frame
   multi-pacchetto con start/end, niente CSRC. **Assunzione dichiarata**: la
   regola `tid % 5` di L1T3 presume template id congruenti mod 5; l'analisi del
   repo la segnala come dubbia (Chrome li fa avanzare per key frame).
4. **Banco con TRex** come `repbench/`: XDP SFU vs modello software (vs TC SFU
   da scrivere), a N ricevitori e frazioni di ricevitori rate-adapted.
5. Build inline (header da 46 B: eth/IP/UDP + i primi 4 byte di RTP col seq).

## Da decidere

- **`libnice-dev` manca** su maestrale: senza, `cmake` di scallop fallisce per
  tutti i target (anche quelli che non lo usano). È un `sudo apt install`.
  Inoltre la configure scarica quattro header nel loro albero.
- **Il modello come baseline**: con rate adaptation è sbagliato (sopra) e fa
  meno lavoro. O lo correggiamo (`continue` e una copia del seq per ricevitore),
  dichiarandolo, o lo confrontiamo solo senza rate adaptation, dove i due bug
  sono inerti.
- **Id dell'estensione DD**: 12 (modello, P4) vs 13 (SDP del controller).
- **SRTP**: Scallop non lo implementa, noi nemmeno; va detto.
- Niente nel repo genera traffico senza browser (la valutazione del paper usava
  Chrome); il generatore al punto 3 è nostro.
