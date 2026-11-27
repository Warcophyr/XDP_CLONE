# Onyx sul driver clone — piano

Stato al 25-11-2026, 23:00 UTC. Il codice di Onyx è in `src/onyx` (clone del
25-11, commit 4fd8347, ignorato da git come il `src/` di flexicast).

**Fatto**:
- dipendenze di sistema installate su maestrale e grecale (`liburing-dev`,
  `libzmq3-dev`, `cppzmq-dev`); libzmq 4.3.5 con le API draft in
  `~/ucl/zmq-drafts` su entrambe (il piano di controllo usa i socket PEER);
- `scripts/build.sh`: due build, `build-loss/` (EXP=true, come nel repo) e
  `build-lat/` (EXP=false, latenza per messaggio), -O2, su entrambe le macchine;
- riscrittura della porta per ricevitore in `fc_replicator` (tutte le build) e
  in `fc_tc`. `receivers.conf` accetta `<ip>[:porta] <mac>`, tutti o nessuno;
  `prog_run` e `bcast_run` passano con e senza porte;
- patch locale in `patches/onyx-local.patch`, quattro punti attivati da
  variabili d'ambiente: `ONYX_LOCAL_STATS`, `ONYX_IFACE`, `ONYX_LOSS_Q`,
  `ONYX_MSG_RATE`;
- O1, in locale su loopback: radice, proxy socket e 4 ricevitori logici in un
  processo; ogni ricevitore ha tutti i messaggi, CSV letti da
  `scripts/stats.py`;
- il lanciatore su due macchine: `scripts/run.sh` (una run), `remote.sh` (la
  metà su grecale), `stats.py`, `sweep.sh`.

**Fatto il 25-11** (`results/onyx-sweep-2026-11-25/REPORT.md`): lo sweep su due
macchine, sei varianti, N da 2 a 64, 50 000 e 175 000 msg/s, una ripetizione.
Due correzioni di impostazione strada facendo, entrambe a favore della
baseline: radice e proxy 1 su 8 core (su 2 il loro proxy perdeva per i thread
che girano a vuoto), `rmem` a 8 MB su tutte e due le macchine.

**In corso** (`repbench/day16.sh`): le run per riprodurre i grafici del paper
(Fig. 5, 6a, 7 e il rate di §6.3), con la baseline del paper "unicast diretto"
(`du`: la radice io_uring replica a tutti, build `build-du`):
- CDF a 5000 msg/s, N = 10 e 64, 20 s, 3 ripetizioni, sette varianti;
- il tetto della radice (xdp a N=2, 500 000 e 1 000 000 msg/s);
- il rate a F = 10, da 100 000 a 500 000 msg/s.
Grafici: `scripts/paper_figs.py results results/paper-figs`.

Cose del codice che il lanciatore deve rispettare (verificate):
- i proxy non inoltrano niente finché il client non ha fatto la raccolta dei
  MAC (`-a mac`), anche in modo socket;
- ogni processo lega le stesse porte (34254 dati, 34255–34262 il resto)
  sull'indirizzo del suo ruolo, quindi radice, client e ogni processo
  ricevitore hanno un namespace e un IP propri;
- le porte in `ec2-ips.json` devono avere 5 cifre: i getter tolgono gli
  ultimi 6 caratteri di `ip:porta`;
- i CSV dei ricevitori si aprono in append: la cartella va svuotata prima di
  ogni run;
- in modo socket il proxy prende i messaggi dallo stack; nelle nostre varianti
  non deve vederli: `run.sh` lo controlla con il contatore UDP di maestrale.

## Cos'è Onyx e cosa ne prendiamo

Onyx (Haseeb et al., SIGCOMM'25, "Network Support For Scalable And
High-Performance Cloud Exchanges") è il seguito di Jasper: una borsa nel cloud
pubblico.
- Manda i dati di mercato a centinaia o migliaia di partecipanti attraverso un
  albero di proxy VM (fan-out F, profondità D), senza IP multicast.
- Ci aggiunge l'equità: hold-and-release, hedging su percorsi ridondanti, e un
  ordinamento degli ordini in ingresso (LOQ).

Ci interessa il proxy: riceve un messaggio dal padre e ne manda F copie ai
figli, diverse solo negli header. È lo stesso ruolo del replicatore di Flexicast
e del proxy di Jasper, che il microbenchmark del 24-11 ha già misurato a 466 B.
La differenza rispetto a Jasper è decisiva: **qui il codice c'è**, con le sue
baseline:

| proxy di Onyx | come replica | file |
|---|---|---|
| socket | `sendto()` dello stesso `MsgDp` a ogni figlio, in un ciclo | `src/multicast_proxy/socket_proxy.hpp` |
| io_uring | lo stesso con io_uring | `iouring_proxy.hpp` |
| DPDK | `rte_pktmbuf_clone()` per figlio + un mbuf di header, `rte_eth_tx_burst` | `dpdk_proxy.hpp` (806 righe) |
| TC al mittente | `bpf_clone_redirect` in un ciclo sui figli: riscrive IP di destinazione, checksum IP e MAC | `tc-replication.c`, attivato da `USING_EBPF_AT_SENDER` |

Il TC di Onyx è la stessa replica della nostra variante TC (e di AggBox): un
confronto con XDP_CLONE_TX contro la loro implementazione, non la nostra.

**Cosa non prendiamo**:
- l'ordine in ingresso (LOQ, sequencer, motore di matching);
- l'equità come risultato: hold-and-release e hedging si spengono da
  `config.h` (`HOLDRELEASE_MODE NONE`, `HEDGING_MODE NONE`, già i default del
  commit);
- la tesi cloud: il loro limite è la VM e l'egress del fabric, che su bare
  metal a 100 Gb/s non si riproduce.

Si misura il proxy:
- latenza dalla radice ai ricevitori;
- **delivery window size** (lo scarto fra il primo e l'ultimo ricevitore dello
  stesso messaggio, la loro metrica): con XDP le copie escono dalla NIC una
  dietro l'altra, e lo scarto dovrebbe ridursi;
- rate di messaggi senza perdite;
- CPU del core che replica.

## Cosa dice il codice (verificato sul commit 4fd8347)

- **Il messaggio** è `MsgDp` (`src/message.h`), circa 424 B, cioè frame da
  466 B, gli stessi di Jasper. Contiene:
  - id;
  - `root_send_time` e `deadline`, scritti **solo dalla radice** (proxy 0),
    una volta per messaggio;
  - `_recipient_id`, sempre 0 nel percorso dati;
  - `_is_clone`, scritto solo dal programma TC al mittente;
  - un payload di 43 interi.
- **I proxy non scrivono niente per figlio**: il socket proxy fa
  `sendto(sockfd, msg, sizeof(MsgDp), …)` identico a ogni indirizzo. Una
  replica dei soli header (indirizzo, porta, MAC) è quindi fedele, come per
  Flexicast.
- **La porta di default è 34254**. I "ricevitori logici" stanno sulla stessa
  macchina a porte diverse (`base_port + i*100`, `aws-deploy/run.py`), quindi
  il nostro replicatore deve poter **riscrivere anche la porta** (oggi
  `fc_replicator` la tiene: in Flexicast è uguale per tutti).
- **La topologia** sta in `config/ec2-ips.json` (client, proxy, recipient,
  proxy_management come `ip:porta`); i MAC li raccoglie il controller del
  client via TCP, servono solo al DPDK.
- **La radice genera i messaggi** (`SENDER_PROXY_GENERATES_MESSAGES = true`)
  al ritmo `MSG_RATE` (175 000/s di default).
- **La latenza** è l'orologio del ricevitore meno `root_send_time` della radice
  (`std::chrono::system_clock`, microsecondi): radice e ricevitori devono
  condividere l'orologio. Da noi stanno entrambi su grecale, e la misura è
  esatta senza sincronizzazione.

## Le varianti

Albero di profondità 2: la radice (su grecale) manda al proxy (maestrale), che
replica agli N ricevitori (su grecale, uno per namespace o logici su porte
diverse). Ogni messaggio attraversa il filo due volte in tutte le varianti.

| variante | proxy su maestrale | driver | note |
|---|---|---|---|
| `socket` | il loro, `mode=socket` | clone (non serve) | la baseline più semplice |
| `iouring` | il loro, `mode=iouring` | clone | serve `liburing` (non installato) |
| `dpdk` | il loro, `mode=dpdk` | **distribuzione** + hugepage | come FastClick: cambio di driver |
| `tc-src` | radice con `USING_EBPF_AT_SENDER` e il loro `tc-replication.c` sull'egress | clone | il modo di Electrode: replica sul mittente |
| `tc` | `fcrep tc` sull'ingress di maestrale | clone | la nostra, già misurata |
| `xdp` | `fc_replicator` con riscrittura della porta | clone | una pagina per copia |
| `xdp-gather` | `fc_replicator_gather` | clone (`3878b06`) | pagina condivisa, header per gather |
| `xdp-bcast` | `fc_replicator_bcast` | qualsiasi | `BPF_F_BROADCAST` del kernel stock |

## Cosa va scritto

1. **Riscrittura della porta in `fc_replicator`**: `fc_host` ha già un `pad`
   da 16 bit. Diventa la porta: `receivers.conf` accetta `<ip>[:porta] <mac>`
   e il checksum UDP si aggiorna in modo incrementale anche per la porta. Va
   fatto in tutte e tre le build (copia, gather, broadcast), con i test
   `prog_run`/`bcast_run` estesi.
2. **Un lanciatore** (`scripts/onyx-e2e.sh`, sulla forma di `e2e.sh`) che:
   - scrive `config/ec2-ips.json` per la topologia a due macchine;
   - avvia ricevitori, radice e proxy;
   - raccoglie le statistiche.
3. **Una patch locale a Onyx, dichiarata**, per tre cose cablate nel codice:
   - le statistiche vanno su S3/GCS (`utils/common.hpp:504`, comandi via
     `system()`): servono su file locale;
   - l'interfaccia `ens5` (AWS) è scritta nel codice
     (`socket_proxy.hpp:266`, `socket_receiver.hpp:101`);
   - la memoria (sotto).

## Fasi

### O0 — build (CPU, nessun pacchetto)
Dipendenze:
- `liburing-dev` (manca), `protobuf`, `cppzmq`, `libbpf`;
- DPDK via `pkg-config libdpdk`: il **25.11** in
  `~/ucl/dpdk-25.11/install_maestrale`, mai `~/dpdk_patched`. La versione
  usata da loro va letta in `aws-deploy/user_data`.

`make` in `src/`.

### O1 — locale, senza NIC
Netns su maestrale, come lo smoke di Flexicast: radice, proxy socket e 2
ricevitori. Criterio: il client raccoglie statistiche con latenza e delivery
window per ogni messaggio.

### O2 — due macchine, proxy loro
`socket` e `iouring` su maestrale, radice e ricevitori su grecale. Serve
grecale senza TRex, come per Flexicast end-to-end.

### O3 — i proxy XDP
`xdp`, `xdp-gather`, `xdp-bcast`, `tc`. Prima un controllo pcap campo per
campo contro il proxy socket (la stessa verifica di F3 di Flexicast), poi le
statistiche di Onyx.

### O4 — sweep
- N ∈ {2, 4, 8, 10, 16, 32, 64}: 10 è la F del paper;
- `MSG_RATE` da 175 000/s, il loro default, a salire fino alla perdita;
- 3 ripetizioni.

Metriche:
- latenza p50/p99;
- delivery window size p50/p99;
- rate senza perdite;
- CPU del core del proxy (`perf ref-cycles`).

### O5 — DPDK
Cambio di driver e hugepage, come per FastClick (`repbench/fastclick-pass.sh`
fa già lo scambio e lo rimette a posto).

## Cose che misurano altro in silenzio

1. **Memoria dei ricevitori**: `StatsDp` fa `q.resize(250'000'000)` e poi
   `resize(0)`, che non libera la capacità. Sono 4 GB per processo ricevitore
   (stampa "Allocating 4 GBytes"). Su grecale (125 GB) i ricevitori-processo
   non possono essere più di una ventina: servono ricevitori logici in pochi
   processi, oppure una patch dichiarata alla capacità.
2. **Orologi**: la latenza mescola l'orologio della radice e quello del
   ricevitore. Radice e ricevitori sulla stessa macchina (grecale), sempre.
3. **Hedging e dedup**: con H > 0 il proxy riceve lo stesso messaggio da più
   padri e scarta i doppioni per `msg_id`; il proxy XDP non lo fa. Si misura
   con H = 0, oppure si scrive il dedup in XDP (una mappa per `msg_id`) e lo si
   dichiara.
4. **Checksum UDP**: il loro TC riscrive l'IP di destinazione e il checksum IP
   ma non quello UDP. Funziona solo grazie all'offload in egress (lo skb è
   `CHECKSUM_PARTIAL` e la NIC lo ricalcola dopo il TC). Sull'ingress di un
   proxy non sarebbe così: va controllato con `UdpInCsumErrors` sui ricevitori,
   in tutte le varianti.
5. **MTU**: il ricevitore a socket porta `ens5` a 3498 con `system()`. Da noi
   serve l'interfaccia giusta o niente.
6. **Driver sbagliato dopo il DPDK**: preflight dello srcversion a ogni run,
   come in `e2e.sh`.
7. **La radice è un processo con un core suo**: se satura prima del proxy, il
   rate misurato è il suo. Va registrata la CPU della radice.

## Da decidere

- **Licenza**: il repository è pubblico ma **senza file di licenza**. Per
  misurare va bene; per pubblicare la patch locale o i risultati con il loro
  codice modificato conviene scrivere agli autori. Sono gli stessi di Jasper,
  e chiedergli anche l'elemento mancante non costa niente.
- **Quanti ricevitori e come**: namespace (come Flexicast, un processo per
  ricevitore) o ricevitori logici su porte (il loro modo, meno memoria).
- **Il TC sulla radice (`tc-src`)**: è il loro, sull'egress della VM radice. Da
  noi la radice è su grecale, quindi il loro programma va caricato là, con
  l'interfaccia giusta al posto di `ens5`.
