# Piano di implementazione: use case SPIRIT (duplicazione multipath) con XDP_CLONE su una sola NIC

> Documento pensato per essere passato a Claude Code come specifica di implementazione.
> Lingua del testo: italiano. Codice, nomi di file e commenti: inglese.
> Legenda: ✅ = fatto verificato (paper o fonti); 🧮 = stima o scelta progettuale; ⚠️ = da verificare nel codice prima di implementare.

---

## 0. TL;DR

- **Obiettivo:** misurare throughput, latenza e cicli per pacchetto di un **duplicatore "one-armed"** in stile SPIRIT. Un nodo riceve un flusso, ne produce `n` copie e marca ogni copia con un indice di percorso diverso nel campo ToS/DSCP. Tutte le copie escono dalla **stessa NIC** e tornano all'host generatore/riflettore.
- **Varianti da confrontare (stesso hardware e kernel):**
  - **V0:** `XDP_TX` semplice, senza duplicazione (riferimento).
  - **V1:** TC con `bpf_clone_redirect()`, la replica del meccanismo SPIRIT.
  - **V2:** XDP_CLONE con `XDP_CLONE_TX(n)` e riscrittura ToS per ogni clone.
  - **V3 (opzionale):** devmap broadcast con più entry sulla stessa interfaccia, ognuna con il proprio programma di egress.
- **Fuori scope per ora, Fase 2 opzionale:** emulazione dei percorsi (netem), deduplica al ricevitore, controller SDN.
- **Hardware:** lo stesso del paper XDP_CLONE (Xeon w5-3435X, ConnectX-6 Dx, kernel 6.8, `mlx5` patchato), collegamento back-to-back con l'host generatore.

---

## 1. Contesto

### 1.1 Paper SPIRIT (riferimento applicativo)
✅ Qian, Wang, Heng, Zhang, Udora, Tafazolli, *Enabling eBPF-based packet duplication for robust volumetric video streaming*, IEEE ISCC 2024, DOI 10.1109/ISCC61673.2024.10733617.
- Il nodo edge mittente duplica in **TC** con `bpf_clone_redirect()`. Per ogni copia scrive nel **ToS l'indice di percorso** e il MAC del next-hop, poi la invia sull'interfaccia di quel percorso.
- La policy è una **hash map**: chiave = IPv4 di destinazione (u32), valore = **bitmask u8 dei percorsi attivi** (0x00 = off, 0x03 = percorsi 1+2, 0x07 = 1+2+3, 0xff = comando di disattivazione).
- Il nodo ricevente deduplica in XDP usando l'IPv4 ID.
- Traffico: pacchetti di circa 1500 B su TCP, da 20 a 800 Mbps per stream, cioè circa 1,7–67 kpps (🧮). Al massimo 5 percorsi, quindi al massimo 4 clone.
- Il paper **non misura** CPU, pps o la latenza aggiunta dal duplicatore. È proprio la lacuna che questo lavoro vuole colmare.

### 1.2 XDP_CLONE (meccanismo)
✅ `XDP_CLONE_TX(n)`: l'originale esce dalla stessa interfaccia (come `XDP_TX`). Il driver crea `n` copie, ciascuna in una pagina nuova del `page_pool` tramite memcpy. Scrive l'indice del clone `i ∈ [1,n]` in `data_meta` e riesegue lo stesso programma su ogni clone, che restituisce un verdetto standard. La clonazione annidata non è consentita.

### 1.3 Perché una sola NIC va bene (anzi è il caso migliore)
- ⚠️ Secondo il README del repository, nel codice pubblico un clone che restituisce un verdetto diverso da quelli di default (incluso `XDP_REDIRECT`) viene trattato come `XDP_DROP`. Per i clone si usa quindi `XDP_TX`.
- 🧮 Se le copie escono da NIC diverse, upstream esiste già un'alternativa (devmap broadcast con un programma di egress per interfaccia). Con copie diverse sulla **stessa** NIC, XDP_CLONE è il meccanismo più naturale.
- **Mappatura dei percorsi:** originale = percorso 1; clone `i` = percorso `i+1`. I percorsi si distinguono dal DSCP, non dall'interfaccia.

---

## 2. Testbed

```
+---------------------------+        1 link (100GbE)        +-----------------------------+
| DUT                       |<----------------------------->| Generator / Reflector host  |
| Xeon w5-3435X @3.1GHz     |                                | TRex (stateless + latency)  |
| ConnectX-6 Dx, mlx5+CLONE |                                | or custom generator         |
| kernel 6.8.0-60 (patched) |                                |                             |
| program under test pinned |                                | counts all n+1 copies       |
| to 1 core / 1 queue       |                                |                             |
+---------------------------+                                +-----------------------------+
```

### 2.1 Configurazione del DUT (script `scripts/dut_setup.sh`)
- Turbo boost disattivato, frequenza fissa a 3,1 GHz (come nel paper): `cpupower frequency-set -g performance -d 3.1GHz -u 3.1GHz`, `echo 1 > /sys/devices/system/cpu/intel_pstate/no_turbo`.
- `systemctl stop irqbalance`.
- Una sola coda: `ethtool -L $IF combined 1`, con l'IRQ della coda assegnato al core `$CORE`.
- Offload disattivati: `ethtool -K $IF gro off lro off rx-gro-hw off`.
- MTU 1500. ⚠️ Per pacchetti più grandi senza multi-buffer il limite su mlx5 è 3498. Per ora restiamo a ≤1500.
- `ethtool --set-priv-flags $IF rx_striding_rq off` se necessario per XDP (⚠️ verificare quale configurazione è stata usata nel paper XDP_CLONE).
- Dimensione dell'anello RX da documentare (`ethtool -g`) e tenere fissa in tutti i run.
- Per V1 (TC): `sysctl net.ipv4.conf.all.rp_filter=0`, `net.ipv4.conf.$IF.rp_filter=0`.

### 2.2 Host generatore e riflettore
- **TRex** in modalità stateless, come nel microbenchmark del paper XDP_CLONE.
- Il "riflettore" non deve fare nulla: le copie sono già indirizzate verso l'host generatore. Il DUT, oltre a riscrivere il DSCP, scambia i MAC src/dst e gli IP src/dst, così il pacchetto torna alla porta TRex.
- ⚠️ **Conteggio:** il criterio "loss-free" del paper richiede che per K pacchetti inviati con `n` copie se ne ricevano `K·(n+1)`. Va verificato come TRex conta i pacchetti duplicati per `pg_id` (flow stats / latency stats). In alternativa si contano lato porta (`opackets`/`ipackets`).

---

## 3. Varianti da implementare

### V0: baseline `XDP_TX`
Il programma fa il parsing di Eth/IPv4/UDP, scambia MAC e IP e restituisce `XDP_TX`. Non duplica. Serve come riferimento del costo minimo.

### V1: replica SPIRIT in TC (`bpf_clone_redirect`)
- Programma TC **ingress** (`clsact`) sulla stessa interfaccia.
- Per ogni copia `k = n+1 … 2`: scrive DSCP = k, aggiorna il checksum, poi `bpf_clone_redirect(skb, skb->ifindex, 0)` (egress della stessa interfaccia).
- Alla fine scrive DSCP = 1 sull'originale e restituisce `bpf_redirect(skb->ifindex, 0)`.
- ✅ Dopo il clone, `bpf_clone_redirect` rende scrivibile la testa dello skb originale (`bpf_try_make_head_writable`). Le scritture successive sull'header dell'originale non dovrebbero quindi influenzare il clone già inviato. ⚠️ **Va comunque verificato con il test di correttezza §6.1**, dato che sul kernel nel 2026 si è discusso della condivisione dei dati dei clone.
- Nota di onestà da riportare nei risultati: SPIRIT duplica in TC **egress**, su skb già esistenti. V1 in ingress paga anche l'allocazione dello skb in RX, il che favorisce XDP_CLONE.
- **V1b (opzionale):** TC egress dopo forwarding hairpin (ip_forward=1, route verso l'host generatore attraverso la stessa interfaccia, `accept_redirects`/`send_redirects` = 0). È più fedele a SPIRIT ma più complessa: da fare solo se c'è tempo.

### V2: XDP_CLONE (`XDP_CLONE_TX(n)` + riscrittura per clone)
- Originale: legge la bitmask dalla policy map, calcola `n = popcount(mask) − 1`, scrive DSCP = 1, scambia gli indirizzi e restituisce `XDP_CLONE_TX(n)`.
- Clone `i`: legge `i` da `data_meta` e sceglie il percorso = `i`-esimo bit attivo successivo al primo. Scrive DSCP = indice del percorso, scambia gli indirizzi e restituisce `XDP_TX`.
- ⚠️ **Punto critico da verificare:** i clone vengono copiati dal pacchetto **dopo** che il programma ha modificato l'originale (memcpy post-verdetto) o dal pacchetto originale intatto? Per essere robusti in entrambi i casi:
  - il DSCP va scritto in modo **assoluto**, non come incremento;
  - lo scambio degli indirizzi va reso **idempotente**. Si possono riscrivere src/dst con valori assoluti presi da una mappa di configurazione (MAC/IP dell'host generatore), invece di scambiarli.

### V3 (opzionale): devmap broadcast con un programma per entry
- 🧮 Idea: una `BPF_MAP_TYPE_DEVMAP` con `n+1` entry che puntano **tutte allo stesso ifindex**, ognuna con un programma di egress diverso che scrive il proprio DSCP. Il programma di ingresso chiama `bpf_redirect_map(&dmap, 0, BPF_F_BROADCAST)`, senza `BPF_F_EXCLUDE_INGRESS`.
- ⚠️ Da verificare:
  - che una devmap accetti più entry con lo stesso ifindex e il redirect verso l'interfaccia di ingresso;
  - che il programma di egress per entry funzioni in modalità nativa su mlx5;
  - le prestazioni di `xdpf_clone()`, che fa anch'esso una copia per destinazione.
- Se funziona, è **la vera alternativa upstream** e va inclusa nel confronto. Se non funziona, va documentato perché: rafforza la motivazione di XDP_CLONE.

### V4 (opzionale): baseline in user space
Un relay UDP con `recvmmsg`/`sendmmsg` che invia `n+1` copie con `IP_TOS` diverso per ciascuna. Utile come terzo punto di confronto, come nel paper XDP_CLONE.

---

## 4. Specifica dei programmi eBPF

### 4.1 Mappe condivise (`src/common/maps.h`)

```c
// Policy map, SPIRIT-compatible: key = IPv4 destination (network order),
// value = 8-bit path bitmask. Bit k set => path k+1 active.
struct {
    __uint(type, BPF_MAP_TYPE_HASH);
    __uint(max_entries, 1024);
    __type(key, __u32);
    __type(value, __u8);
} dup_policy SEC(".maps");

// Return-path addressing (generator MAC/IP), written by the loader.
struct reflect_cfg {
    __u8  dst_mac[6];
    __u8  src_mac[6];
    __u32 dst_ip;   // generator IP
    __u32 src_ip;   // DUT IP
};
struct {
    __uint(type, BPF_MAP_TYPE_ARRAY);
    __uint(max_entries, 1);
    __type(key, __u32);
    __type(value, struct reflect_cfg);
} reflect SEC(".maps");

// Per-CPU counters: [0]=originals, [1..8]=clones per path, [9]=parse_fail
struct {
    __uint(type, BPF_MAP_TYPE_PERCPU_ARRAY);
    __uint(max_entries, 16);
    __type(key, __u32);
    __type(value, __u64);
} stats SEC(".maps");
```

### 4.2 Helper comuni (`src/common/helpers.h`)
- `parse_eth_ipv4_udp(ctx, &eth, &iph, &udph)`: con bounds check; ignora VLAN in questa fase.
- `set_dscp(iph, path)`: scrive `tos = (path << 2) | (tos & 0x3)` (conserva l'ECN) e aggiorna `iph->check` in modo **incrementale** (RFC 1624). In XDP non esiste `bpf_l3_csum_replace`, quindi va calcolato a mano. In TC si usa `bpf_l3_csum_replace`.
- `nth_active_path(mask, i)`: restituisce l'indice del percorso dell'`i`-esimo bit attivo dopo il primo. Va scritto con un loop limitato (8 iterazioni, `#pragma unroll`).
- `write_return_addrs(eth, iph, cfg)`: scrittura assoluta di MAC e IP dalla mappa `reflect` (idempotente, vedi ⚠️ in V2). Se cambiano gli IP va aggiornato il checksum IP. Il checksum UDP si può mettere a 0 (IPv4).

### 4.3 V2: programma XDP_CLONE (`src/xdp_clone_dup.bpf.c`)

```c
SEC("xdp")
int xdp_clone_dup(struct xdp_md *ctx)
{
    void *data      = (void *)(long)ctx->data;
    void *data_end  = (void *)(long)ctx->data_end;
    void *data_meta = (void *)(long)ctx->data_meta;
    struct ethhdr *eth; struct iphdr *iph; struct udphdr *udph;

    if (parse_eth_ipv4_udp(data, data_end, &eth, &iph, &udph) < 0)
        return XDP_PASS;

    struct reflect_cfg *cfg = lookup_reflect_cfg();
    if (!cfg)
        return XDP_PASS;

    /* Clone path: clone index is present in data_meta (XDP_CLONE ABI). */
    if (data_meta + sizeof(__u32) <= data) {
        __u32 idx = *(__u32 *)data_meta;          /* 1..n */
        __u8 *mask = bpf_map_lookup_elem(&dup_policy, &iph->daddr);
        /* NOTE: daddr may already be rewritten if clones are copied
         * post-verdict; see section 3/V2. Prefer a policy key that is
         * not rewritten (e.g. UDP dst port or a flow id), or look up
         * before rewriting and stash it in the payload/meta. */
        __u32 path = mask ? nth_active_path(*mask, idx) : idx + 1;
        set_dscp(iph, path);
        write_return_addrs(eth, iph, cfg);
        bump_stat(path);
        return XDP_TX;
    }

    /* Original path. */
    __u8 *mask = bpf_map_lookup_elem(&dup_policy, &iph->daddr);
    if (!mask || *mask == 0 || *mask == 0xff) {
        write_return_addrs(eth, iph, cfg);
        return XDP_TX;                            /* duplication off */
    }
    __u32 n = __builtin_popcount(*mask) - 1;      /* path 1 = original */
    set_dscp(iph, 1);
    write_return_addrs(eth, iph, cfg);
    bump_stat(0);
    return XDP_CLONE_TX(n);
}
```

⚠️ **Problema della chiave di policy:** se l'originale riscrive `daddr` prima della clonazione e i clone ereditano la modifica, la ricerca per `daddr` nel ramo clone fallisce. Due soluzioni:
- (a) usare come chiave di policy un campo che non viene riscritto, ad esempio la **porta UDP di destinazione** come "stream id". Il loader accetta sia la modalità SPIRIT (dst IP) sia la modalità porta;
- (b) restituire tutto all'host generatore senza riscrivere `daddr`, per esempio con un IP di destinazione del DUT che TRex accetta comunque.

Si consiglia di implementare (a) come default e di documentare la scelta.

### 4.4 V1: programma TC (`src/tc_clone_dup.bpf.c`)

```c
SEC("tc")
int tc_clone_dup(struct __sk_buff *skb)
{
    /* parse, lookup policy, compute n as in V2 */
    /* rewrite return addresses once (absolute values) */
    for (int k = MAX_PATHS; k >= 2; k--) {        /* bounded loop */
        if (!path_active(mask, k))
            continue;
        set_dscp_tc(skb, k);                      /* bpf_skb_store_bytes + bpf_l3_csum_replace */
        bpf_clone_redirect(skb, skb->ifindex, 0); /* egress, same NIC */
        /* re-validate packet pointers after the helper call */
    }
    set_dscp_tc(skb, 1);
    return bpf_redirect(skb->ifindex, 0);
}
```

Nota: dopo `bpf_clone_redirect` i puntatori `skb->data` vanno ricaricati e ricontrollati, perché l'helper può cambiare il buffer. Conviene usare solo `bpf_skb_store_bytes` e `bpf_skb_load_bytes` con offset fissi.

### 4.5 Loader e CLI (`src/loader.c`, libbpf)

```
dupctl attach   --variant {v0|v1|v2|v3} --ifname IF [--xdp-mode native]
dupctl detach   --ifname IF
dupctl policy   set --key {ip|port} VALUE --mask 0x07
dupctl policy   del --key ... VALUE
dupctl reflect  --gen-mac MAC --gen-ip IP --dut-mac MAC --dut-ip IP
dupctl stats    [--interval 1] [--csv]
```

- Per V2 il caricamento è identico a un normale XDP nativo. ⚠️ Verificare nel repository XDP_CLONE come sono definite le macro `XDP_CLONE_TX(n)` e `XDP_CLONE_PASS(n)` (header da includere, codifica di `n` nel valore di ritorno, `n` massimo) e copiarle in `src/common/xdp_clone.h`.
- Per V1: `tc qdisc add dev IF clsact`, poi `tc filter add dev IF ingress bpf da obj tc_clone_dup.bpf.o sec tc` (oppure il TC hook di libbpf / `bpf_tc_attach`).

---

## 5. Traffico e matrice degli esperimenti

### 5.1 Profili di traffico (TRex, `trex/profiles/*.py`)
- **UDP**, non TCP: XDP_CLONE non preserva la semantica TCP e nel banco con riflettore non c'è un endpoint TCP. Va dichiarato come limite.
- Dimensione dei frame: **1500 B** (caso SPIRIT) come principale; sweep su 64 / 512 / 1024 / 1500. 1024 serve per il confronto con il paper XDP_CLONE.
- Numero di stream (flussi distinti, ciascuno con la propria chiave di policy): 1, 10, 100, 1K. Il paper XDP_CLONE usava 10K flussi UDP. Ogni stream ha la stessa bitmask, oppure bitmask miste in un esperimento dedicato.
- Rate:
  - **NDR** (no-drop rate) tramite ricerca binaria con il criterio `K·(n+1)`;
  - rate fissi "realistici SPIRIT": 33 kpps per stream (FHD, circa 400 Mbps) × numero di stream.

### 5.2 Matrice

| Asse | Valori |
|---|---|
| Variante | V0, V1, V2 (+ V3, V4, V1b se tempo) |
| Copie `n` (percorsi = n+1) | 0, 1, 2, 3, 4; estensione 8, 16 per confronto con il paper |
| Frame size | 1500 (principale), 64, 512, 1024 |
| Stream aggregati | 1, 10, 100, 1000 |
| Ripetizioni | ≥5 per punto, si riportano media e deviazione standard |

Priorità minima (MVP): V0/V1/V2 × n ∈ {0..4} × 1500 B × {1, 100} stream.

### 5.3 Metriche
1. **Throughput NDR** in Mpps ricevuti (originale + copie) e in Gbps. Va annotato quando il collo di bottiglia è il link e non la CPU: a 1500 B 100GbE vale circa 8,1 Mpps in totale in uscita (🧮).
2. **Latenza** p50/p99/p99.9 dagli stream di latenza TRex, misurata a una frazione fissa del NDR (es. 50% e 90%), oltre che al NDR come nel paper.
3. **Cicli per pacchetto:** `perf stat -e cycles,instructions -C $CORE -- sleep 10`, diviso per i pacchetti processati (originali in ingresso) e per i pacchetti emessi. In più `bpftool prog profile` o `bpf_stats_enabled` (`run_time_ns`/`run_cnt`) per il costo del solo programma.
4. **Pressione sul page_pool:** contatori `ethtool -S $IF | grep -E 'rx_pp_|page_pool'` (alloc fast/slow, recycle cached/ring) prima e dopo ogni run. Serve a vedere se e quando si arriva al "cliff" oltre le 4 copie.
5. **Errori:** tracepoint `xdp:xdp_exception` (fallimenti di allocazione dei clone), `tc -s filter show`, drop della NIC (`rx_out_of_buffer`, `tx_*_drop`).

### 5.4 Formato dei risultati (`results/*.csv`)

```
variant,n_copies,frame_size,n_streams,rate_mode,offered_pps,rx_pps,rx_gbps,loss_free,
lat_p50_us,lat_p99_us,lat_p999_us,cycles_per_in_pkt,cycles_per_out_pkt,
pp_alloc_slow,pp_recycle_cached,xdp_exceptions,run_id,timestamp
```

---

## 6. Test di correttezza (da eseguire prima delle misure)

### 6.1 Isolamento e marcatura delle copie
- Inviare 1000 pacchetti con `mask = 0x1f` (5 percorsi, n=4).
- Sull'host generatore catturare il traffico, con un filtro sul DSCP per ciascun percorso: `tcpdump -i IF -w cap.pcap`, poi contare con `tshark -r cap.pcap -T fields -e ip.dsfield.dscp | sort | uniq -c`.
- Atteso: 1000 pacchetti per ciascun DSCP 1..5, checksum IP validi (`tshark -o ip.check_checksum:TRUE`) e payload identici tra le copie.
- Da fare per V1, V2 e V3: per V1 è il test che verifica che le scritture dopo il clone non si propaghino.

### 6.2 Policy dinamica
Cambiare la bitmask al volo (0x03 → 0x07 → 0x00 → 0x1f) durante un run a basso rate. Le proporzioni dei DSCP devono cambiare senza perdita di pacchetti né riavvio.

### 6.3 Casi limite
- Bitmask con buchi (es. 0x15): i percorsi devono essere 1, 3 e 5.
- `n` = 0: deve comportarsi come V0.
- Pacchetti non UDP: `XDP_PASS`.
- Esaurimento del page_pool forzato (n=16, rate alto): l'originale deve comunque uscire e i fallimenti devono comparire in `xdp_exception`.

---

## 7. Struttura del repository proposta

```
spirit-xdpclone-bench/
├── README.md
├── Makefile                      # builds BPF objects (clang -O2 -target bpf) + loader
├── src/
│   ├── common/
│   │   ├── maps.h
│   │   ├── helpers.h            # parsing, csum (RFC 1624), nth_active_path
│   │   └── xdp_clone.h          # copied/adapted from XDP_CLONE repo (verify ABI)
│   ├── xdp_baseline.bpf.c       # V0
│   ├── tc_clone_dup.bpf.c       # V1
│   ├── xdp_clone_dup.bpf.c      # V2
│   ├── xdp_devmap_bcast.bpf.c   # V3 (optional)
│   ├── devmap_egress_dscp.bpf.c # V3 per-entry egress progs (optional)
│   ├── udp_relay_userspace.c    # V4 (optional)
│   └── loader.c                 # dupctl CLI (libbpf, skeletons)
├── scripts/
│   ├── dut_setup.sh             # freq, irq, queues, offloads
│   ├── dut_teardown.sh
│   ├── collect_counters.sh      # ethtool -S, perf stat, bpf stats snapshot
│   ├── correctness_test.sh      # section 6
│   └── run_matrix.py            # drives TRex + DUT via ssh, writes CSV
├── trex/
│   └── profiles/
│       ├── udp_streams.py       # parametric: size, n_streams, key mode
│       └── udp_latency.py
├── analysis/
│   └── plots.py                 # Mpps vs n, latency CDF, cycles/pkt
└── results/
```

---

## 8. Limiti noti e cose da dichiarare nei risultati

1. **`XDP_TX` invece di `XDP_REDIRECT`:** su una sola NIC i clone usano `XDP_TX`, che costa meno di un redirect verso un'altra interfaccia. I numeri di V2 sono quindi un **limite superiore** rispetto a un deployment con una NIC per percorso.
2. **V1 in ingresso contro SPIRIT in egress:** in TC ingress si paga anche l'allocazione dello skb. In SPIRIT lo skb esiste già e il costo del clone in egress è più contenuto. ✅ Il commit `bpf_redirect()` del 2015 riportava circa 2,0 contro 2,4 Mpps, cioè circa 20% di overhead del clone, non 5×. Per un confronto equo con SPIRIT serve V1b.
3. **Banda condivisa:** tutte le copie stanno sullo stesso link. Per n grandi il limite sarà il link (circa 8,1 Mpps a 1500 B su 100GbE), non la CPU. Conviene riportare anche i cicli per pacchetto, che restano significativi anche quando il link è saturo.
4. **UDP e non TCP;** niente deduplica e niente percorsi reali in questa fase.
5. **Solo RX:** XDP_CLONE si applica a un nodo duplicatore in rete, non alla sorgente che genera il traffico localmente.
6. **Pacchetti grandi:** fuori scope (≤1500 B). Oltre 3498 B servirebbe il multi-buffer, che XDP_CLONE oggi non gestisce.

---

## 9. Fase 2 (opzionale, se c'è tempo): emulazione dei percorsi e deduplica

**Obiettivo:** ottenere metriche applicative in stile SPIRIT (percentuale di frame completi, ritardo di frame, costo di banda), non solo metriche di sistema.

1. **Separazione dei percorsi sull'host ricevente:** si classifica per DSCP con `tc flower` verso classi `htb`/`prio`, ciascuna con un `netem` diverso (ritardo, jitter, perdita a burst, ispirati alla Table I di SPIRIT).
   - Attenzione: netem lavora in **egress**. Le opzioni sono due:
     - il ricevitore rimanda le copie attraverso una coppia veth verso un namespace, con netem sull'egress di ciascuna classe;
     - si usa un IFB in ingress.
   - Sul DUT netem non serve e non funzionerebbe: `XDP_TX` salta le qdisc.
2. **Deduplica:**
   - Programma XDP sul veth all'interno del namespace, quindi **dopo** netem (XDP sulla NIC fisica vedrebbe i pacchetti prima del ritardo). Tiene la prima copia per chiave e scarta le altre (hash map LRU con finestra temporale).
   - 🧮 Non usare l'IPv4 ID come in SPIRIT: a circa 67 kpps per flusso il campo da 16 bit fa wrap in circa 1 s, cioè quanto la finestra di deduplica. Meglio un **numero di sequenza a 32 bit nel payload** generato da TRex/generatore (o un'opzione GENEVE / R-TAG 802.1CB se si vuole più realismo).
3. **Traffico applicativo:** replay di tracce con burst di frame da 400–600 KB a 30 FPS (profilo LiveScan3D FHD), segmentati in pacchetti da 1500 B, con un numero di frame nel payload. Il ricevitore calcola i frame completi entro la deadline (es. 33 ms).
4. **Metriche:** FPS effettivi, frame delay p50/p99, costo di banda (byte trasmessi / byte utili), falsi scarti e falsi duplicati della deduplica.
5. **(Ancora più opzionale)** controller minimale in stile SPIRIT: un daemon che legge le statistiche di arrivo per percorso e aggiorna la bitmask (successive path elimination con W=100, α=5 ms).

---

## 10. Checklist per Claude Code

1. [ ] Clonare `Warcophyr/XDP_CLONE` e i suoi submodule. Estrarre la definizione delle macro `XDP_CLONE_*`, la semantica di `data_meta`, il valore massimo di `n` e lo stato del supporto REDIRECT/TX sui clone. Verificare se i clone sono copiati prima o dopo le modifiche all'originale e se la pagina del clone mantiene l'headroom.
2. [ ] Scrivere `helpers.h` (parsing, DSCP con checksum incrementale, `nth_active_path`) con unit test tramite `BPF_PROG_TEST_RUN` per V0/V2 dove possibile (⚠️ `XDP_CLONE_TX` probabilmente non è simulabile con test_run: in quel caso testare solo il ramo clone iniettando `data_meta`).
3. [ ] Implementare V0, V1 e V2 e il loader `dupctl`.
4. [ ] Script di setup del DUT e raccolta dei contatori.
5. [ ] Profili TRex e `run_matrix.py` con ricerca binaria del NDR e criterio `K·(n+1)`.
6. [ ] Test di correttezza §6 su tutte le varianti.
7. [ ] Eseguire la matrice MVP (§5.2), generare CSV e grafici.
8. [ ] (Opzionale) V3, V4, V1b.
9. [ ] (Opzionale) Fase 2.

---

## 11. Riferimenti
- XDP_CLONE (paper eBPF '26): https://doi.org/10.1145/3837779.3838159. Codice: https://github.com/Warcophyr/XDP_CLONE
- Qian et al., ISCC 2024 (SPIRIT): https://spirit-project.eu/wp-content/uploads/2024/11/Enabling-eBPF-based-packet-duplication-for-robust-volumetric-video-streaming.pdf. Copia alternativa: https://joycezhangjia.github.io/ebpf_iscc24.pdf
- SPIRIT D2.1 (bitrate per risoluzione): https://spirit-project.eu/wp-content/uploads/2024/11/D2.1-Use-case-requirements-system-architecture-and-interface-definition-First-version.pdf
- Commit `bpf_redirect()` con le misure di `clone_redirect` (2015): https://patchwork.ozlabs.org/patch/518240
- eBPF Docs, `BPF_PROG_TYPE_XDP` (limiti MTU): https://docs.ebpf.io/linux/program-type/BPF_PROG_TYPE_XDP/
- Kauer, "bpf: devmap: allow for repeated redirect" (FRER sui clone del broadcast, 2024): https://www.mail-archive.com/linux-trace-kernel@vger.kernel.org/msg01070.html
- TRex: https://github.com/cisco-system-traffic-generator/trex-core
- RFC 1624 (aggiornamento incrementale del checksum): https://www.rfc-editor.org/rfc/rfc1624
