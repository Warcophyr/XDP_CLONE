# microbenchmark

TRex-driven microbenchmarks for the XDP clone actions, moved here from
`~/xdp-clone/lat-tests` together with the applications they drive.

```
microbenchmark/
├── lat.py                  latency, one program instance per copy count
├── throughput.py           max no-loss rate, exponential ramp + binary search
├── no-drop-throughput.py   same search, plus a confirmation phase (NDR)
├── cycles.py               where the cycles go, per kernel function, 8..32 copies
├── plot_cycles.py          six figures out of what cycles.py wrote
├── size-sweep.py           NDR and CPU per frame against the frame size
├── plot_size_sweep.py      two figures out of what size-sweep.py wrote
├── bench_common.py         paths, NIC preflight, app list, process handling
├── profiles/               TRex stream profiles
├── results/                every CSV the scripts write (untracked)
│   ├── flamegraphs/        folded stacks and flame graphs from cycles.py
│   ├── annotate/           perf annotate of the hottest symbols
│   └── archive/            the CSVs from the runs before the move
└── apps/
    ├── xdp-clone/                  XDP_CLONE_TX(n), copies go out as-is
    ├── xdp-clone-tstamp/           same, for the latency test
    ├── inline-xdp-clone/           XDP_CLONE_TX(n) + WQE inline header
    ├── inline-xdp-clone-tstamp/    same, for the latency test
    ├── gather-xdp-clone/           XDP_CLONE_TX(n) + header by gather (and its inline ref)
    ├── gather-xdp-clone-tstamp/    same, for the latency test
    ├── tc-clone/                   TC-based clone, for comparison
    ├── tc-clone-tstamp/            same, for the latency test
    ├── xdp-bpf-f-broadcast/        devmap + BPF_F_BROADCAST, stock kernel
    └── xdp-bpf-f-broadcast-tstamp/ same, probe (UDP 8902) bounced uncloned
```

## `xdp-bpf-f-broadcast`

The stock-kernel way to fan out from XDP, for comparison with the
`XDP_CLONE_TX` patch: a devmap whose slots all hold `$ETH`, and
`bpf_redirect_map(..., BPF_F_BROADCAST)`, which emits one `xdpf_clone()` per
populated slot through `ndo_xdp_xmit`. It is in all four test matrices
(`bench_common.*_APPS`).

Its argument is the copy count, like every other app here. BPF_F_BROADCAST
emits one frame per populated slot and the original is one of them, so the
program fills `copies + 1` slots (the devmap holds `MAX_CLONES + 1` = 65) and
the wire sees the same `copies + 1` frames as `XDP_CLONE_TX(copies)`.
`copies=0` leaves the devmap empty and returns a plain `XDP_TX`, the same
reference row the other apps use.

`cycles.py` charges the devmap path (`xdp_do_redirect`, `dev_map_*`,
`bq_*`, `xdpf_clone`) to `clone-helper`, which `plot_cycles.py` draws as
"skb + clone"; the page and the memcpy inside `xdpf_clone()` still land in
"page + memcpy".

## Running

```bash
export ETH=enp52s0f1np1
sudo ethtool --set-priv-flags $ETH rx_striding_rq off
sudo ethtool --set-priv-flags $ETH xdp_tx_mpwqe off

cd apps/inline-xdp-clone && make && cd -      # once per application
python3 lat.py
python3 throughput.py
python3 no-drop-throughput.py
python3 cycles.py
python3 plot_cycles.py        # figures, from the CSVs cycles.py leaves behind
```

The scripts check those two private flags before they start and refuse to run
otherwise — see "What the flags are for" below. They can be run from any
directory now; paths are anchored to the scripts themselves.

## How latency is measured

The probe and the load are **separate streams on separate ports**. `profiles/
clonlat.py` sends an uncloned probe to UDP 8902 at `LATENCY_PROBE_PPS` with the
latency histogram on `pg_id=1`, and the fan-out load to UDP 8901 at
`LATENCY_LOAD_PPS` with plain counters on `pg_id=2`; the `-tstamp` apps bounce
8902 straight back, untouched, and clone 8901. So the histogram holds one sample
per packet sent, of a frame that travelled alone, while the machine is busy
fanning out the load. `copies` in the CSV comes from the load stream's rx/tx
ratio and should equal the configured count.

It used to be one stream doing both jobs: the app stripped TRex's latency magic
from every frame and put it back on exactly one copy, so that the generator got
one sample per packet instead of n+1 duplicates. What that measured was not the
machine. The reported latency stepped from ~9 to ~43 microseconds between two
and three copies and then stopped growing — 43, 43, 45 at 3, 4, 8 copies —
identically for the XDP, the inline and the TC application. Three measurements
place the cost outside the datapath:

* moving the magic from the last copy to the **first** changes nothing (11, 11,
  43, 42, 43 µs at 1, 2, 3, 4, 8 copies), so it is not the time to finish the
  fan-out;
* letting the driver produce every copy but putting only **one** frame on the
  wire removes the step entirely (9, 10, 11, 12, 14 µs at 1..8 copies, with
  `rx_xdp_drop` counting the copies that were produced and dropped), so it is
  not the cost of cloning;
* the step is there at **100 packets per second**, one packet every 10 ms, and
  gone at 50 kpps — the slower case is the emptier one, which rules out
  congestion anywhere.

With the probe separated, the curve is flat across every copy count on an idle
machine and rises monotonically under load, which is what it should do.

## What each test measures

| script | profile | what TRex reports | latency? |
|---|---|---|---|
| `lat.py` | `profiles/clonlat.py` | `get_pgid_stats`: latency histogram of the uncloned probe (pg_id 1), flow_stats rx/tx of the cloned load (pg_id 2) | yes, under fan-out load |
| `throughput.py` | `profiles/zipf-profile.py` | port counters `opackets`/`ipackets` | no |
| `no-drop-throughput.py` | `profiles/zipf-profile.py` + one probe stream | port counters, and `get_pgid_stats` for latency | yes, at the NDR |
| `cycles.py` | `profiles/cloneload.py` | nothing — the numbers come from `perf` on the machine under test, TRex only supplies the load and the fan-out check | no |

`throughput.py` measures **rate only**: the profile it loads builds plain
`STLTXCont` streams with no `flow_stats`, and the script reads nothing but the
port packet counters.

`no-drop-throughput.py` asks the same profile for **one extra timestamped
stream** (`latency_pps`, 1 kpps, `pg_id=1`) and reads its latency during the
confirmation probes — so the latency columns describe the device *at* its
no-drop rate rather than under some other load. The probe looks like the zipf
traffic, so the program under test treats it like any other packet, which means
it gets **cloned like any other packet**: at n copies the generator receives n+1
timestamped frames per one it sent, the latency distribution is over the whole
fanout, and `lat_dup` in `ndr_results.csv` is expected to be large. At 1 kpps
against several Mpps the probe is noise in the offered load, and since both
sides of it scale with the fanout it does not move the delivery ratio either.

## `inline-xdp-clone`

Same benchmark as `xdp-clone`, with the packet's first 12 bytes handed to the
NIC as the WQE inline header instead of being DMA'd
(`mellanox-clone-xdp/examples/inline-clone` documents the mechanism, and the
apps here include its `axdp_tx.h`).

It stamps the TX descriptor on the **original**, which is what puts the driver
on its shared-page clone path: all n+1 frames are emitted out of the one RX
page, with no page allocation and no 320-byte memcpy per copy. `xdp-clone`
allocates and copies. That difference is what this pair measures.

By default (`MODE 0`) it stamps **no inline header at all** — just the
descriptor. Every frame that leaves is byte-identical to what `xdp-clone` would
have sent: same length, same bytes, same fanout, so the two are directly
comparable and what shows up in the numbers is the page and the memcpy.
`MODE 1` pushes a 12-byte header as well, copied from the packet's own first
bytes; it measures the header on top of the shared page, but the frames leave 12
bytes longer, so read those rates against `MODE 0` of the same program and not
against `xdp-clone`.

The rule that comes with the shared page: the program may touch nothing but the
metadata. `bpf_xdp_adjust_head()` is out, since its memmove of the metadata
lands on the packet's first bytes and the other emissions share that page — so
this pushes and cannot replace. That is also why the header cannot be made
byte-identical *and* keep the frame length, which is what the earlier version of
this app did with a per-copy page.

**`inline-xdp-clone-tstamp` stays on the copy path** — for now only out of
inertia. It used to have no choice: the latency trick it carried, editing the
payload of one copy so that TRex saw one sample per packet instead of n+1
duplicates, needed a page per copy, because on a shared page writing the magic
for the last copy changes the frames already queued for the earlier ones. That
write is gone (see *How latency is measured* above), so nothing stops this app
from stamping the original and being measured on the shared page like the
throughput one. Switching it would make the latency and throughput columns
describe the same datapath, and is the obvious next step here.

At `copies=0` every application here returns a plain `XDP_TX` rather than
`XDP_CLONE_TX(0)`. It is the same one frame out either way, but the clone action
costs the copy-count write and the whole `XDP_CLONE_TX` tail in the driver, and
it costs it measurably: on this NIC the `copies=0` row went from 6.7 to 10.3
Mpps of output when the plain action was used instead. So that row is now the
plain-transmission reference, and the same code path in all of them.

Worth keeping in mind when reading `copies=0` against the rest of a column: at
one frame in and one frame out there is nothing to amortise the per-RX-packet
cost over, which is why `xdp-clone` emits only ~6.7 Mpps there and ~10.6 Mpps at
`copies=2`.

## `gather-xdp-clone` (opt-in)

The same header as the inline apps, handed to the NIC by **gather** instead:
the driver copies it into a per-SQ header ring and gives the WQE an extra data
segment pointing at it, in front of the packet's (`AXDP_TX_GATHER`, driver
branch `gather` of `mellanox-clone-xdp`).
The trade: the WQE stays one WQEBB at any header length, where an inline header
of more than 18 bytes makes it two, and headers go up to 128 bytes instead of
64; but the NIC makes one more PCIe read per frame. Which way that nets out is
what these apps measure.

Each app directory builds one source twice, at the same `HDR_LEN`:
`gather_xdp_clone` (gather) and `gather_xdp_clone_inline` (inline, the
reference). Same program, same header, byte-identical frames, so the pair
isolates the mechanism. Both stamp the original, i.e. both are on the
shared-page path.

* `gather-xdp-clone` pushes an `HDR_LEN`-byte header (default 12) copied from
  the packet: the frames are `HDR_LEN` bytes longer than `xdp-clone`'s, so read
  it against its own inline reference, not against `inline-xdp-clone`.
* `gather-xdp-clone-tstamp` *replaces* the packet's first 12 bytes (the MAC
  pair) with themselves, through the driver-side `AXDP_TX_REPLACE` rather than
  `bpf_xdp_adjust_head()`, so it never writes the packet and can stamp the
  original. The frames are byte-identical to `xdp-clone-tstamp`'s. This is
  also the move to the shared page that the note on `inline-xdp-clone-tstamp`
  above calls the obvious next step, though only for the gather pair:
  `inline-xdp-clone-tstamp` itself is unchanged.

They are not in the default tables. `BENCH_GATHER=1` adds them to
`THROUGHPUT_APPS`, `LATENCY_APPS` and `CYCLES_APPS` (as `gather-xdp-clone` and
`gather-inline-ref`); `BENCH_GATHER=only` runs them alone. `launch_app()`
refuses to start them unless the loaded `mlx5_core` has the srcversion of the
gather build (`BENCH_GATHER_KO`, default the `.ko` in `mellanox-clone-xdp`,
which must be built from the `gather` branch and loaded): a driver
without the flag masks it off and inlines the header, which would give a full
set of plausible numbers for the wrong mechanism. With `BENCH_GATHER` set every
script writes its CSVs under `results/gather/` instead of `results/`, so a
gather run never overwrites the reference ones.

`gather-ab.py` sweeps the header length (12, 16, 20, 64, 128 by default; 16 vs
20 is where the inline WQE doubles, 128 is gather only), rebuilding the pair
for each, at 128-byte frames so the input is the same at every point. It
records NDR, cycles per frame and the counters of an overload probe, including
`rx_xdp_tx_err`, which moves if the driver refuses a descriptor.

    export ETH=enp52s0f1np1
    (cd apps/gather-xdp-clone && make) && (cd apps/gather-xdp-clone-tstamp && make)
    python3 gather-ab.py                              # results/gather_ab.csv
    BENCH_GATHER=only python3 lat.py                  # latency, the pair alone
    BENCH_GATHER=only python3 no-drop-throughput.py   # NDR, the pair alone

## Frame size (`size-sweep.py`)

Every other test sends one frame size, which hides the one thing the size
changes. `xdp-clone` and `xdp-bpf-f-broadcast` pay a page and a memcpy of the
whole frame per copy. `tc-clone` pays an skb per copy but shares the data.
`inline-xdp-clone` on its shared-page path copies nothing. The sweep measures
how each one scales with the size, at 64 to 3512 B (3512 is the largest frame a
non-multi-buffer XDP program sees on mlx5: MTU 3498 + 14).

Two numbers per point:

* **NDR**, the same search as `no-drop-throughput.py`, but capped at the line
  rate *for that size* (`link speed / ((size + 24) * 8)`, egress being
  `copies + 1` times ingress). For large frames every application may reach
  that cap, and then the NDR no longer tells them apart.
* **CPU per emitted frame** at a fixed `--load-fps` (500k frames/s by default,
  the latency test's constant), in unhalted cycles. It comes from
  `perf stat -a -e cycles`, minus what the same cores do with the application
  attached and no traffic. `/proc/stat` cannot be used here: without
  `CONFIG_IRQ_TIME_ACCOUNTING` it misses softirq that runs on an otherwise idle
  core.
  This number still separates the mechanisms once the link is the limit.

It has to run on the DUT, and anything else busy there gets charged to the
fan-out. Above 1514 B the MTU has to be raised on both sides. The script checks
the DUT. It cannot check TRex, and a TRex port that drops oversized frames shows
up as `measured_fanout` 0.

```bash
sudo ip link set $ETH mtu 3498
python3 size-sweep.py                                   # everything, ~hours
python3 size-sweep.py --apps inline-xdp-clone,xdp-clone --copies 4 --sizes 64,1514,3512
python3 plot_size_sweep.py        # results/figures/size-cpu.* and size-ndr.*
```

`results/size_sweep_summary.csv` has one row per (size, app, copies). A
`fixed_lossy=True` row means the fixed load was more than that point could
carry. Its CPU figure then describes a saturated datapath, not the cost of the
load, and the plot draws it hollow.

## Where the cycles go

`cycles.py` is the only script here that measures the machine rather than the
wire. It puts the same fan-out load on the device, samples the CPUs that serve
the NIC's queues with `perf`, and reports cycles per kernel function — the
information a flame graph carries, as a table that can be read across copy
counts.

```bash
python3 cycles.py
```

The sweep is **8, 16 and 32 copies** for the three plain applications
(`bench_common.CYCLES_APPS`, one `clones` list per application, edit it like the
other matrices). That is the range where the mechanisms have separated and where
the per-copy work is what the machine is doing; `copies=0` is mostly the fixed
cost of an RX cycle and 64 is past tc-clone.

What it writes, all under `results/`:

| file | what is in it |
|---|---|
| `cycles_summary.csv` | one row per point: the load, the fan-out actually observed, how busy the datapath CPUs were, cycles per packet in and per frame out |
| `cycles_phases.csv` | the same cycles grouped into the stages of the path — the table to read first |
| `cycles_symbols.csv` | every symbol, with its self cycles, its share, and its cycles per packet and per frame |
| `flamegraphs/*.folded`, `*.svg` | collapsed stacks weighted by cycles, rendered when FlameGraph is on the machine (`/opt/FlameGraph` here) |
| `flamegraphs/*-8to32copies-diff.svg` | the differential graph per application: red is what 32 copies spends and 8 does not |
| `annotate/*.txt` | `perf annotate` of the three hottest symbols of each point |

### How it is measured

- **Every point is profiled at its own no-drop rate.** The rate is searched for
  first, the way `no-drop-throughput.py` searches for the device's: double the
  publish rate until the fan-out stops coming back whole, binary-search the
  interval that broke, and read the counters after the traffic stops and a
  `DRAIN_SECONDS` pause so what is measured is the device's loss and not the
  depth of the queues in front of it. The profile then runs at
  `PROFILE_AT_FRACTION` of that rate, confirmed over a window as long as the
  profile's — a two-second probe accepts rates a ten-second window does not, and
  the first saturated run had four points losing 1-7% of their fan-out because
  of it. `no_drop_pps`, `publish_pps`, `confirm_backoffs` and `delivered_pct` in
  the summary are the whole of it.

  This is not a detail of the operating point, it *is* the measurement. At a
  fixed 1 Mframe/s — a tenth of what xdp-clone can do and a twelfth of
  inline-xdp-clone — the two XDP applications cost the same 353 cycles a frame
  and the profile says nothing: what the shared page saves is a page and a copy
  the machine has plenty of room for. At their own no-drop rates they are 397
  and 175. **A cycle profile of a datapath under a tenth of its load is a
  profile of an idle machine.**

- **The rate found here is one core's, not the device's.** `cloneload.py` sends
  a single flow — one 5-tuple, so RSS puts it on one queue and one core, which
  is what makes every cycle attributable to the path instead of averaged over
  cores. `ndr_summary.csv`'s rates come from `zipf-profile.py`'s ten thousand
  flows across every queue. For tc-clone and xdp-clone the two agree (0.244
  against 0.240 Mpps, 1.075 against 1.076), so those were already core-bound
  with every queue in play; inline-xdp-clone's 1.55 against 2.61 says it is the
  one that scales with queues.
- **The CPUs are the ones that took the NIC's interrupts** during a one-second
  probe with the load already running, not a list written down somewhere. The
  summary carries `nic_irqs`, `datapath_cpus` and `busiest_cpus` — the four CPUs
  with the most cycles in the window, counted rather than sampled — so the
  choice can be checked: when a CPU outside the set is busier than one inside
  it, the run says so.
- **The sampling runs only on those CPUs.** `perf record -a` at 5 kHz puts a
  sampling interrupt on all 32 cores, and on a machine whose other 31 are idle
  that is not a small bias: it was 20 to 40 times the datapath's own cycles and
  it pushed the kernel into throttling the sampling interrupt. What happens
  outside the datapath CPUs is counted instead, by a `perf stat -a -A` that
  costs no interrupt at all (`off_datapath_cycles`).
- **A fixed period, and the kernel's sampling ceiling raised to allow it.** In
  frequency mode the sum of the sample periods came out 5 to 7 times under the
  counter, because the kernel throttles the sampling interrupt — 191
  `PERF_RECORD_THROTTLE` records in ten seconds at `-F 4999` — and the cycles
  that pass while the PMU is stopped are in no sample's period. It is not
  multiplexing: a counter running beside it reported 100% of the time
  throughout. The run raises `perf_event_max_sample_rate` to 1M and turns the
  dynamic throttle off for its duration (restored in the `finally`, like the
  governor), and samples one in every 100 000 cycles: 32k samples per point,
  zero throttle records, and a period sum within 0.3% of the counter. Both
  numbers are in the summary as `throttled` and `sample_scale`, and a point
  where either moves is a point whose *shares* are biased, not just its totals.
- **Kernel symbols come from `/proc/kallsyms`** (`--kallsyms=`), because perf
  resolves a module's symbols out of its ELF file and the one DKMS installed is
  a `.ko.zst` it will not read. Without it every frame in the driver came back
  as `[unknown]` in `[mlx5_core]` — 10418 of them in a ten-second window, which
  is most of the datapath.
- **The application is pinned off the datapath CPUs.** They end in `while (1);`
  after attaching, so each one holds a core busy for the whole measurement;
  which core is the scheduler's choice, and nothing stopped it choosing the one
  under the profile. `app_cpus` in the summary says where it went.
- **The shares come from the samples, the scale from a counter.** Summing the
  sample periods estimates the cycles and lands within ~2% of `perf stat` on an
  unthrottled run, but when the kernel throttles the sampling interrupt (it does
  this on its own, lowers `perf_event_max_sample_rate`, and says so in `dmesg`)
  the PMU is stopped for the rest of the tick and those cycles are in nobody's
  period. So a `perf stat -e cycles,instructions` runs on the same CPUs over the
  same window, every number is scaled to it, and `sample_scale` in the summary
  says how far apart the two were.
- **How busy the CPUs were comes from the reference cycles**, which tick at the
  TSC rate whenever the core is not halted: `datapath_util` is `ref-cycles` over
  what the window could have held, and `busy_mhz` is `cycles / ref-cycles` times
  the TSC frequency, the clock the core really held. Neither of the two obvious
  sources works here — the cycle counter does not tick while halted at all, and
  `scaling_cur_freq` reported 791 MHz on this machine while the core ran at
  3.56 GHz — and `/proc/stat` is no better: it samples at the tick, and against a
  softirq that runs in short bursts it reported 1.3% where the counters saw 13%.
- **Traffic is stopped between points.** Unlike `lat.py` — see the flagged list
  — there is nothing on the wire while no XDP program is attached.

### What the run says

Each point at its own no-drop rate, ten seconds, one core, every point at
100.00% of its fan-out delivered and `sample_scale` within 0.2% of the counter.
Cycles per frame that left the machine, by stage:

```
application       cp  Mfr/s  cpu  ipc  drvRX  xdp-TX  memcpy  pagepool  dma  bpf  locks  other  BUSY
xdp-clone          8   8.71  94%  2.35  121.5   161.0    20.5      26.9 19.9 23.2   21.1    2.5   397
xdp-clone         16   5.26  58%  2.45  126.8    92.4    49.2      31.7 13.0 11.3   21.5   18.0   364
xdp-clone         32   4.18  60%  2.20   68.2    99.2   135.5      58.5 19.4  8.4   27.3   61.1   478
inline-xdp-clone   8  12.55  68%  3.88   29.9   106.0     0.0       1.7  7.6 19.7    0.7    6.3   175
inline-xdp-clone  16  12.62  58%  4.17   23.4   107.7     0.0       1.8  7.0 12.9    0.5    2.7   159
inline-xdp-clone  32  12.62  56%  4.29   17.0   107.7     0.0       1.0  6.8  9.9    0.5    4.3   151
tc-clone           8   1.97  88%  2.30   72.8     0.4    68.8       4.7 26.4  1.9  544.2  918.4  1638
tc-clone          16   1.96  84%  2.36   46.5     0.5    63.2       4.0 26.0  1.7  499.2  911.4  1553
tc-clone          32   1.95  78%  2.45   34.6     0.5    58.1       3.1 25.8  1.3  430.5  915.2  1469
```

(tc-clone's "other" is its skb path: 293 cycles a frame allocating and freeing
the skb, 156 in the stack, 152 posting it to the NIC, 133 in
`bpf_clone_redirect()` itself. The stage table in `cycles_phases.csv` has them
apart.)

* **The page and the copy are the whole difference, and they get worse.**
  `page + memcpy` costs xdp-clone 47, 81 and **194** cycles a frame at 8, 16 and
  32 copies; inline-xdp-clone pays 1.7, 1.8 and 1.0. At 32 copies that single
  pair is 41% of everything xdp-clone spends. It grows with the fan-out because
  the page pool stops keeping up — `page_pool` itself goes 27 → 59 — so the
  copies increasingly land in memory the cache has not seen.
* **Which is why one sustains 3x the other.** inline-xdp-clone holds
  12.6 Mframes/s at every copy count; xdp-clone falls 8.7 → 5.3 → 4.2 as the
  fan-out grows. Per packet in, that is 1.55 against 1.08 Mpps at 8 copies and
  0.43 against 0.14 at 32 — a factor of three.
* **The instruction-level cost says the same thing.** IPC is 3.9-4.3 for
  inline-xdp-clone and 2.2-2.5 for xdp-clone: the shared page keeps the core
  fed, the per-copy page and memcpy stall it.
* **What they spend equally is the WQE.** `driver TX` is ~100-110 cycles a frame
  for both — one descriptor per frame is one descriptor per frame, and that is
  the floor this mechanism has.
* **tc-clone is 4x xdp-clone and 10x inline**, flat at ~1.95 Mframes/s whatever
  the fan-out, and its largest single item is neither the clone nor the skb but
  `locks` — 430-544 cycles a frame in the qdisc and the RCU read side.
* **Only three points are actually CPU-bound** (xdp-clone at 8 copies, 94%, and
  the tc-clone points, 78-88%). The rest stop at 56-68% with the whole fan-out
  still arriving, which puts their limit downstream of the core — the XDP send
  queue's drain rate, at a flat ~12.6 Mframes/s for inline-xdp-clone whatever
  the copy count. `datapath_util` in the summary is what says which is which.

### The figures

`plot_cycles.py` reads the CSVs and writes `results/figures/`, as `.png` to look
at and `.pdf` to put in a paper. It measures nothing, so it can be re-run after
any run, and the numbers on it are the numbers in `cycles_phases.csv`.

`--tex` additionally writes each figure as PGFPlots/TikZ, through
[tikzplotlib](https://github.com/nschloe/tikzplotlib) (`pip install
tikzplotlib`, not a default dependency). `functions.tex` carries kernel symbol
names with literal underscores that pgfplots' text nodes do not escape, so a
document that includes it needs `\usepackage{underscore}` **after**
`\usepackage{pgfplots}` — before it, `underscore` renames a file pgfplots
loads internally and pgfplots fails to start. The other five figures have no
underscores in their text and need nothing extra.

| figure | what it is for |
|---|---|
| `stages-absolute` | the nine points side by side. tc-clone's column is the story and it flattens the other two |
| `stages-xdp-zoom` | the same without tc-clone, which is where the page-and-memcpy against the shared page can actually be read |
| `stages-share` | each point as a share of itself — the composition, with the total written above the bar |
| `stages-horizontal` | the same absolute numbers as rows; the most readable of the four |
| `functions` | one level down: the eight hottest **functions** of each application, one panel each |
| `delta-8-to-32` | 32 copies minus 8, per stage, diverging — the question the sweep asks, drawn |

Three things about them are decisions rather than defaults:

* **Fourteen phases are folded into eight stages and a grey "other".** Past eight
  categorical hues adjacent pairs stop being separable under colour-vision
  deficiency, so the ninth slot holds everything too small to name. The grouping
  is by what a stage costs — the page and the memcpy together, the skb and its
  clone together — not by which file the symbol came from. `cycles_symbols.csv`
  is still the record, and `cycles_phases.csv` can be re-derived from it if the
  grouping needs to change.
* **The per-function figure gives each panel its own y scale.** Shared,
  tc-clone's 1734 leaves the two XDP panels a centimetre tall and the figure
  answers nothing; the total on each column carries the comparison instead.
* **The palette is checked, not chosen.** The stack order is the order the
  validator passed (worst adjacent ΔE 9.1 under protanopia, 19.6 with normal
  vision); three of its hues sit below 3:1 against the surface, which is why
  every segment big enough to hold one carries its value as a label.

### What the profile cannot resolve

**The clone loop is one symbol.** It is inlined into
`mlx5e_skb_from_cqe_linear()`, ~10 KB of text in the loaded module, so every
copy the driver builds is charged there and no per-copy function appears. What
the loop *calls* still comes out separately — the page pool, the memcpy, the WQE
posting — which is enough to separate `xdp-clone`'s page-and-memcpy from
`inline-xdp-clone`'s shared page. To get inside that one symbol there is
`results/annotate/`, which is instruction-level; the module carries no debug
info, so it is assembly against offsets rather than source lines. Building the
driver with `CONFIG_DEBUG_INFO` and pointing `perf` at it is what would give
source lines, and nothing here does that yet.

**The BPF program is one symbol too**, `bpf_prog_<tag>_<name>`, and only when
`net.core.bpf_jit_kallsyms` is 1. The preflight says so when it is not.

**The stage names are a guess.** `PHASES` in `cycles.py` is a table of patterns
over symbol names; the raw symbol is kept in `cycles_symbols.csv` either way, and
every run prints the largest symbols that fell through into `other`. A big one
there means the table needs a line, not that the numbers need explaining.

## What the flags are for

Both mistakes produce a complete set of plausible numbers that measure
something else, which is why the preflight is a hard failure:

- `rx_striding_rq off` — the `XDP_CLONE_*` actions only exist in
  `mlx5e_skb_from_cqe_linear()`, the legacy-RQ path. With striding RQ the RX
  path goes through `mlx5e_xdp_handle()`, which does not know the actions and
  drops the packets.
- `xdp_tx_mpwqe off` — the TX descriptor is only read on the regular-WQE path.
  An MPWQE session shares one eseg between many packets, so the inline header
  is ignored: the packet still goes out, just without the header, and
  `inline-xdp-clone` measures a plain clone. The driver logs
  `XDP TX descriptor ignored, xdp_tx_mpwqe is on` if this happens.

## Problems found in the tests

### Fixed

1. **`set_governor` only covered 9 cores** (`range(9)`) on a 16-core machine, so
   seven cores stayed on `schedutil` for the whole run. It now enumerates the
   CPUs that actually have a `cpufreq` governor.
2. **`lat.py` never pinned the governor at all.** A latency benchmark on
   `schedutil` is largely measuring the governor. It now pins `performance` and
   restores `schedutil`, like the throughput tests already did — so latency
   numbers from before the move are not comparable with new ones.
3. **Everything was relative to the working directory.** Run from anywhere but
   `lat-tests/` and the profile was not found and the CSVs landed elsewhere.
4. **`stderr` was a pipe nobody read.** A program that talked on stderr would
   block on a full pipe forever, and a program that failed to start reported
   nothing but "timeout". Output is now folded into stdout and the last 20 lines
   are printed when the ready signal never arrives.
5. **`terminate()` had no deadline.** A program that does not exit leaves its
   XDP program attached and the next measurement runs against it. There is now
   a 5 s deadline followed by `kill()`.
6. **`no-drop-throughput.py` mislabelled every `per_application` summary row.**
   The dict was `{"configured_copies": "ALL", **row_fields}`, and the expansion
   came last, so `row`'s own copy count overwrote `"ALL"`. Visible in
   `results/archive/ndr_summary.csv`: the `per_application` line says
   `configured_copies=0`.
7. **The artificial rate cap was invisible in the output.** `tx_cap =
   RX_CAP_MPPS / (copies + 1)` clamps the requested rate, and a probe that
   succeeds while clamped was written out as if it were the measured maximum.
   Both CSVs now carry a `rate_capped` column.
8. Three identical copies of `launch_program`/`stop_program`/`set_governor` had
   already drifted apart (only `throughput.py` set the governor). One copy now,
   in `bench_common.py`.
9. **The percentile columns were wrong.** Nine of the seventeen rows in
   `results/archive/latency_results.csv` have percentiles *above* the maximum,
   which cannot happen for one consistent set of samples:

   ```
   application,configured_copies,repetition,min,avg,max,p50,p90,p95,p99,...
   xdp-clone,0,2,5.0,8.0,8.0,400.0,2000.0,2000.0,2000.0,...
   ```

   The histogram was never the problem: `clear_pgid_stats()` does make it
   relative to the window, bucket by bucket. `total_max` is what lied — the
   client zeroes it at the clear and then rebuilds it from `last_max`, the
   server's most recent sampling interval, and only at the moments
   `get_pgid_stats()` is called. Clear, sleep five seconds, read once, and
   `total_max` describes the last fraction of a second while the histogram
   describes all five; the old code passed it in as the top of the range and
   clamped every bucket to it. Percentiles and the maximum now come out of the
   histogram alone, in one implementation shared by both scripts
   (`bench_common.histogram_percentiles()`).

10. **`ndr_summary.csv` was mostly noise.** A `scope` column that read
    `per_copies` on every row, a trailing `per_application` row holding
    whichever copy count happened to score highest, and eight `confirm_*`
    columns beside the numbers they summarised. It is now one row per
    (application, copy count) with `application`, `configured_copies`,
    `tx_cap_mpps`, `rate_capped`, `ndr_tx_mpps`, `ndr_rx_mpps` and their
    standard deviations, `ndr_fanout`, `ndr_lost_pkts`, and the latency
    percentiles.
    `fanout_multiplier` and `ndr_input_equiv_mpps` went too: both are functions
    of `configured_copies` alone — fanout is `copies + 1`, input-equivalent is
    `ndr_rx_mpps / fanout` — so nothing is lost. `ndr_tx_mpps` and
    `ndr_rx_mpps` are now the **mean over the confirmation probes** rather than
    the single search probe that found the rate, which is what makes a standard
    deviation next to them mean anything.

11. **The NDR was not a no-drop rate.** `SUCCESS_THRESHOLD = 0.99` accepted one
    packet in a hundred going missing and still called the rate an NDR, and two
    things in the measurement made a stricter criterion impossible anyway. The
    probe read its final counters *while the generator was still sending*, so
    every frame in the XDP SQ and on the wire counted as transmitted but not
    received — a whole pipeline's worth of systematic loss. And the criterion
    was a ratio of rates, which cannot express "not one frame".

    The measurement is fixed: the counters are read after the traffic stops and
    a `DRAIN_SECONDS = 1.0` pause lets everything in flight come back, so the
    delivered fraction is now the device's and not the pipeline's. The
    criterion stays a percentage — `MIN_DELIVERED_PCT`, default **99.9** — but
    it is computed in packets against the whole fanout, original included, and
    the frames actually lost by the accepted rate are reported as
    `ndr_lost_pkts`. So the claim is auditable rather than implied: at 99.9%
    over a 4 s window at 3.5 Mpps with three-way fanout, the threshold allows
    up to ~42.000 frames out of 42 million, and the column says how many really
    went missing. Set it to `100.0` for a strict no-drop rate.

    `throughput.py` still uses the 0.99 ratio: it asks a different question —
    the highest rate at which the device keeps up — and a tolerance there is a
    choice, not a bug. Do not read its numbers as no-drop rates.

12. **Nothing checked that the cloning happened.** The fanout was assumed
    everywhere: `expected_rx = tx * (copies + 1)`. A device that silently
    stopped cloning would return `rx ≈ tx`, fail at every rate, and report "no
    NDR found" — which is what the empty rows in
    `results/archive/ndr_summary.csv` look like, and it is indistinguishable
    from a device that simply cannot keep up. `measured_fanout` (`rx / tx`) is
    now recorded per probe and averaged into the summary as `ndr_fanout`: at
    1.0 the device never cloned, at `copies + 1` with `ndr_lost_pkts` at zero
    every frame of the fanout came back. That pair is the whole claim an NDR
    makes, and it is now in the table.

13. **The cycle profile measured its own instrument.** The first run of
    `cycles.py` sampled machine-wide (`perf record -a -F 4999`) and read how
    busy the CPUs were out of `/proc/stat`. Both were wrong in the same
    direction and neither was quiet about it once there was a column for it:
    the sampling interrupt on 31 otherwise-idle cores came to 1855-3901% of the
    datapath's own cycles and made the kernel throttle the sampling, so the
    samples caught only a third to a half of the cycles the counter saw
    (`sample_scale` 2.3 and 3.0); and `/proc/stat` put the datapath CPU at 1.1%
    busy while its unhalted cycles said ~13%, which came out as a reported clock
    of 36 GHz. The sampling is now restricted to the datapath CPUs, what happens
    elsewhere is counted by `perf stat -a -A` instead of sampled, and the duty
    cycle comes from `ref-cycles`. `sample_scale` came back at 1.0002.

    The fan-out and delivery columns of that run were right — 9.00 of 9, 17.00
    of 17, 33.001 of 33, all at 100% delivered — which is the argument for
    having written them down beside the numbers they qualify.

### Flagged — these need a decision, so nothing was changed

1. ~~**`lat.py` cannot tell whether the cloning happened at all.**~~ Fixed: the
   fan-out is now read from the *load* stream's own pg_id, which is the one that
   gets cloned, so `copies` reports 1, 2, 4 … and a driver that silently stopped
   cloning shows up as a zero. The old rows all read `rx_tx_ratio=1, copies=0`
   whatever the configured count, because the probe and the load were the same
   stream.

2. **The baseline apps probably will not load on the patched kernel.**
   `apps/xdp-clone` and `apps/xdp-clone-tstamp` have a metadata-check block that
   can fall through to the clone action:

   ```c
   if (ctx->data_meta + sizeof(__u32) <= ctx->data) {
       num_copy = *(__u32 *)data_meta;
       if (num_copy > 0 && num_copy <= n_clone) return XDP_TX;
   }   /* num_copy == 0, or > n_clone, falls through */
   ...
   return XDP_CLONE_TX(n_clone);
   ```

   On that fall-through the verifier state is `BPF_XDP_META_PRESENT`, and
   `check_xdp_clone_retval()` refuses it: *"returns XDP_CLONE_TX on a packet
   carrying 4 bytes of metadata, this is a copy and nested clones are not
   allowed"*. All four apps load on the stock kernel, which is what is running
   here, so this has not been observed yet. The fix is a `return XDP_DROP;` at
   the end of the block — semantically a no-op, because that fall-through is a
   nested clone the driver would abort anyway. Left alone because it touches the
   baseline; the `inline-*` apps are written so the block always returns.

3. **The throughput search saturates at high copy counts.** With
   `RX_CAP_MPPS = 30` and `START_TX_MPPS = 0.25`, `copies=64` gives a search
   range of 0.25 → 0.46 Mpps, so the reported maximum is the cap and not a
   measurement. `rate_capped` now says so, but the real fix is to raise
   `RX_CAP_MPPS` to the receiver's actual capability, or to read those points as
   lower bounds. The archived NDR run shows the neighbouring failure mode too —
   no rate met the threshold at all for `copies >= 1`, so those rows are empty
   — and with `ndr_fanout` now in the table, a repeat of that would say whether
   it was loss or a device that never cloned.

4. **`profiles/zipf-profile.py` hardcodes a destination MAC**
   (`58:a2:e1:d0:69:ce`, which is `enp52s0f0np0`) while the tests run on `$ETH`.
   It works only because `enp52s0f1np1` happens to be in `PROMISC`. Take the
   interface out of promiscuous mode and the throughput goes to zero with no
   explanation. The profile should take the MAC as a tunable.

5. **Trial length.** `WARMUP_SECONDS = 2`, `MEASURE_SECONDS = 4`. RFC 2544 asks
   for 60 s trials; 4 s is fine for a microbenchmark but the numbers carry that
   caveat: the decision is taken on a single 4 s window, and at
   `MIN_DELIVERED_PCT = 100.0` one stray drop anywhere in it fails the rate.

6. **Traffic runs across the attach/detach of every configuration.** `lat.py`
   starts TRex once and stops it at the very end, so between `stop_program` and
   the next `launch_program` there is no XDP program and the packets go up the
   stack. The 2 s sleep before `clear_pgid_stats` covers it, but only by
   accident of timing.

7. **The five latency repetitions share one program instance**, so they repeat
   the measurement and not the setup: they say nothing about run-to-run variance
   in attaching the program or in the page-pool state.

8. **`cycles.py` takes one window per point and no repetitions.** Ten seconds at
   ~5 kHz is tens of thousands of samples, so a symbol worth reading is not
   noisy, but there is no spread next to any of it and nothing says whether a
   second attach of the same program would land in the same place. The other
   scripts at least repeat.

9. **`irq+softirq` grows per frame with the copy count in the cycle profile**,
   55.6 → 78.7 cycles for xdp-clone and 71.5 → 127.1 for inline-xdp-clone from 8
   to 32 copies, while the frame rate is held constant so there are four times
   *fewer* NAPI entries to pay for per frame. Either the bucket is catching work
   that belongs to the TX path (it holds `napi_complete_done`, the doorbell and
   the tasklet) or the driver does something per clone batch that this profile
   charges to the softirq. Nothing was changed on the strength of a guess.

10. **Ambient user-space processes land on the datapath CPU.** The `user` bucket
    is 40.3 and 30.2 cycles per frame in the two inline points taken while this
    machine was being used interactively, against 2.3-9.6 elsewhere. The
    application's own spin loop is pinned away, ordinary desktop processes are
    not. Leave the machine alone during a run, and read the `user` column before
    reading the rest.

11. **The high-fan-out points move between runs.** xdp-clone at 32 copies came
    out at 416 and then 478 cycles a frame in two runs, because the rate the
    search lands on differs and those points are not CPU-bound, so the cost per
    frame still carries some of the idle it leaves. One ten-second window per
    point, no repetitions: the 2.3-3.2x between the XDP applications is far
    outside that spread, the 15% is not.

12. **Three of the nine points are not saturated.** At 56-68% busy with no loss,
    the no-drop rate is set by something after the core, and a per-frame cost
    measured there still includes the cost of the core waking up. Reading the
    stage table of those points as "the cost at capacity" overstates the fixed
    part.

13. **The load `cycles.py` runs at is a choice.** Every point is measured at a
   rate that keeps it lossless, which is the only way the per-packet arithmetic
   is exact — but it is also a fifth to a tenth of what the XDP applications can
   do, so the fixed per-NAPI-cycle costs (`irq+softirq`) are amortised over fewer
   packets than they would be at capacity, and they will read high. The
   alternative, running each application at its own NDR, measures the cost
   structure at the limit and makes the per-frame columns an upper bound instead.
   Both are worth having; only the first is implemented.
