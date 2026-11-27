# Passata 3 in pausa (25-11-2026, 12:07 UTC)

Fermata a mano: la macchina serviva al collega.

**Fatto.** 466 B:
- N=1 e N=2: tutte e tre le varianti, con la moderazione come trovata e spenta;
- N=4: `base` completa, `tc` interrotta dopo 6 finestre della modalità
  `default`.

**Stato lasciato.**
- latcpu ucciso con SIGTERM. SIGINT viene ignorato da un processo lanciato in
  background da una shell non interattiva, quindi il suo `finally` non è
  girato.
- Ripristino fatto a mano:
  - i programmi `fcrep` (XDP + TC) sono staccati;
  - regole ntuple 1022 e 1023 cancellate;
  - RSS, ntuple e affinità IRQ ripristinati da `nic_before.json`
    (`nicstate.restore` senza problemi);
  - coalescing come in `coalesce_before.txt` (adattivo, 8/128);
  - governor `schedutil`.
- TRex su grecale (sessione `trex-vlad`) fermato e sessione chiusa.
- Driver: resta il clone `61C328…`.

**Per riprendere**:
1. togliere da `windows.csv` le 6 righe parziali di `466,4,tc`;
2. riavviare TRex;
3. lanciare, appendendo allo stesso `windows.csv`:

```
python3 latcpu.py --ndr-from results/night-2026-11-24/pass1 \
    --out results/night-2026-11-24/pass3-2026-11-25 --frames 466 --fanouts 4 --variants tc xdp
python3 latcpu.py --ndr-from results/night-2026-11-24/pass1 \
    --out results/night-2026-11-24/pass3-2026-11-25 --frames 466 --fanouts 8 16 32 64
python3 latcpu.py --ndr-from results/night-2026-11-24/pass1 \
    --out results/night-2026-11-24/pass3-2026-11-25 --frames 1300
```

Lanciare in primo piano o con un gestore per SIGINT, non con `&` da una shell
non interattiva, altrimenti un'interruzione non ripristina la NIC.
