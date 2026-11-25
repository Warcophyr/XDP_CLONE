# spirit

The SPIRIT use case (Qian et al., ISCC 2024) on top of XDP_CLONE: a
one-armed duplicator that turns each packet into one frame per active path,
marks each frame with its path index in the DSCP field, and sends them all
back out of the one NIC. The full plan is in [`idea.md`](idea.md); this is the
simplified version, which reuses `microbenchmark/` for everything that is
not SPIRIT-specific.

```
spirit/
├── common/spirit.h        policy map, stats, DSCP + RFC 1624 checksum, path selection
├── common/loader_util.h   the loaders' shared CLI
├── apps/
│   ├── tc-clone-dscp/     V1  TC ingress + bpf_clone_redirect (the SPIRIT mechanism)
│   ├── xdp-clone-dscp/    V2  XDP_CLONE_TX(n), each copy re-marks itself
│   └── devmap-dscp/       V3  devmap + BPF_F_BROADCAST, egress program marks
├── tests/
│   ├── test_run.c         V2 offline, BPF_PROG_TEST_RUN (both branches)
│   └── veth_smoke.py      V1 and V3 on a veth pair between two netns
└── benchmark/
    ├── spirit_bench.py    runs microbenchmark/*.py against the variants above
    ├── check_dscp.py      correctness on the wire, TRex capture
    ├── plot_spirit.py     figures from `spirit_bench.py size`
    └── profiles/spirit_check.py
```

V0 is `microbenchmark/apps/xdp-clone`, unchanged. At n=0 it is the plain
`XDP_TX` reference. At n>0 it is XDP_CLONE with no policy and no marking, so
V2 − V0 is what the SPIRIT logic costs.

## Behaviour

- **Policy.** `dup_policy` is a hash map from IPv4 destination to a u8 path
  mask, as in SPIRIT: bit k set means path k+1 is active, and 0x00 or 0xff
  means duplication off. A destination that is not in the map gets
  `default_mask`, which the loader sets. Every packet still pays SPIRIT's
  lookup, and the 10k-flow Zipf profile works without 10k entries.
- **Paths.** The original leaves on the lowest active path, and copy i on the
  i-th active path after it. For example 0x15 gives paths 1, 3, 5, and 0x06
  gives paths 2, 3.
- **Addresses.** They are never rewritten: frames go back to TRex as they
  came, like every app in `microbenchmark/`. As a result the policy key
  (`daddr`) is still intact when a copy looks it up.
- **CLI.** It is the same as the microbenchmark apps, so their scripts can
  drive these: `<app> <ifname> [n] [--mask 0xNN] [--probe]`.
  - `n` becomes the mask `(1<<(n+1))-1`, and `--mask` overrides it.
  - `--probe` bounces UDP 8902 back uncloned, for `lat.py`. It is off by
    default because one of the Zipf flows uses that port.
- **Max copies.** A u8 mask means at most 8 paths, so at most 7 copies.

### What the driver does with a copy

In the patched mlx5 (`en_rx.c`, case `XDP_CLONE_TX`), the driver:
1. transmits the original;
2. `memcpy`s the original's page into each copy, *after* the program has
   modified it;
3. re-runs the program on each copy with the copy index in `data_meta`.

So a copy starts out carrying the original's DSCP. V2 writes the DSCP
absolutely and updates the checksum incrementally from the header as it is,
so it is right either way; `test_run` checks both orders. The wire output is
therefore identical in both cases. To see what the *loaded* module does (its
srcversion matches neither source tree found on the DUT),
`check_dscp.py`'s `copy-semantics` case runs V2 with `--no-copy-mark`:
1. copies coming back with DSCP 1 mean the page is copied after the verdict;
2. copies with the generator's DSCP 0 mean it is copied before.

### V3: per-slot egress programs do not work on one NIC

The obvious upstream design gives each devmap slot the same ifindex and its
own egress program that writes that slot's DSCP. It does not work:

- **Native mode:** the per-CPU bulk queue is per *device*, and `bq_enqueue()`
  (`kernel/bpf/devmap.c`) records the egress program of the first frame
  queued. Every copy runs slot 0's program, so every copy carries the lowest
  path.
- **Generic mode:** the copies are `skb_clone()`s sharing the data, so the
  last egress program to run wins.

`tests/veth_smoke.py --variants v3-perslot-native,v3-perslot-generic` shows
both cases (all frames DSCP 1 and all frames DSCP 5 respectively, at mask
0x1f). `--per-slot` keeps that mode.

V3 therefore uses one *rotating* egress program in every slot. It hands out
the active paths in turn from a per-CPU counter. This is correct because
broadcast queues a packet's n+1 frames back to back, and any n+1 consecutive
turns give n+1 distinct paths.

The price is that V3 only honours `default_mask`: broadcast has no per-packet
slot selection, so per-destination masks do not apply to it.

## Running

```bash
make -C spirit                   # apps + tests
sudo spirit/tests/test_run       # V2 offline: 209 checks
sudo python3 spirit/tests/veth_smoke.py   # V1, V3 on veth
```

On the DUT, with TRex up on the generator as for `microbenchmark/`:

```bash
export ETH=enp52s0f1np1
sudo ethtool --set-priv-flags $ETH rx_striding_rq off
sudo ethtool --set-priv-flags $ETH xdp_tx_mpwqe off
cd spirit/benchmark
python3 check_dscp.py                               # correctness first
python3 spirit_bench.py size --sizes 64,1514        # NDR + cycles/frame, n = 0..4
python3 spirit_bench.py lat                         # latency, n = 0..4
python3 plot_spirit.py                              # results/figures/spirit_size_*.png
```

`spirit_bench.py` swaps the app tables of `bench_common` for the four variants
and sends the results to `spirit/benchmark/results/`. Anything after the
subcommand goes to the microbenchmark script. `bench_common.py` itself is not
touched.

The TRex client is looked up at `/trex/v3.08/...`; override it with
`TREX_CLIENT`.

## Limits to state with the numbers

- **Same NIC, `XDP_TX`.** The copies leave with `XDP_TX`, which is cheaper
  than a redirect to a NIC per path, so V2 is an upper bound for that
  deployment.
- **V1 runs on TC ingress.** SPIRIT duplicates on egress, on skbs that
  already exist. V1 also pays for the RX skb.
- **One shared link.** At 1514 B and n=4, the 100G link saturates (about
  8.1 Mframes/s out) before the CPU does. Past that point the cycles per frame
  at fixed load are what separate the variants, not the NDR.
- **Traffic scope.** UDP only, frames of at most 1514 B, no deduplication and
  no real paths. That is phase 2 of `idea.md`, where receivers in network
  namespaces on grecale fit naturally.
- **veth and `XDP_TX`.** In the smoke-test setup, native `XDP_TX` frames do
  not reach the peer veth. veth counts them in `xdp_tx` / `xdp_tx_errors`
  and they never show up in the capture. This was observed with V3 and with
  V2 at n=0 and not investigated further. The smoke test therefore skips
  V3's single-path masks. On mlx5, `XDP_TX` is the path every
  microbenchmark app uses.
