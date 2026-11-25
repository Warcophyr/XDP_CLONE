# XDP_CLONE

## Testing the A-XDP header: gather vs inline in the WQE

The driver can hand a program-supplied header to the NIC in two ways. A
program picks one per frame through the A-XDP TX descriptor
(`mellanox-clone-xdp/examples/inline-clone/axdp_tx.h`):

- **inline in the WQE** (`axdp_stamp_tx`, `axdp_stamp_tx_replace`): the header
  is copied into `eseg->inline_hdr`. Up to 64 B. The WQE takes two WQEBBs
  above 18 B.
- **gather** (`axdp_stamp_tx_gather`, `axdp_stamp_tx_gather_replace`, flag
  `AXDP_TX_GATHER`): the header is copied into a per-SQ header ring and gets
  its own data segment. Up to 128 B. The WQE is always one WQEBB, at the cost
  of one more PCIe read per frame.

A third mode, the **copy** path, is untouched by any of this: no stamp on the
original, so each copy gets its own page and a memcpy (`apps/xdp-clone`).

### Drivers

- `mellanox-clone-xdp` branch `gather` is the driver with the gather mode. It
  also carries Vladimiro's copy-page leak fix (`3878b06`).
- `554d70a`, the commit the `conext` branch pins, is the driver without
  gather and without the leak fix.

The inline mode works on both drivers. Only gather needs the `gather` branch.
On the old driver the gather flag is masked off and the header is silently
inlined instead.

Build a driver other than the checked-out one outside the tree, without
switching the submodule's branch:

    git -C mellanox-clone-xdp archive 554d70a mellanox-out-of-tree-clone | tar -x -C <dir>
    cd <dir>/mellanox-out-of-tree-clone/mlx5/core && make all PWD=$PWD

Load a driver with its own Makefile. This also sets the NIC up as every test
expects: TX ring 32768, `rx_striding_rq off`, `xdp_tx_mpwqe off`, one RX
queue, promisc.

    make reload ETH=enp52s0f1np1 IP=192.168.101.1

To check which one is loaded, compare `cat /sys/module/mlx5_core/srcversion`
with `modinfo -F srcversion <dir>/mlx5_core.ko`.

### Apps (`microbenchmark/apps/`)

Each gather app directory builds one source twice, at the same `HDR_LEN`
(default 12, a multiple of 4):

| binary | mode | bench key |
|---|---|---|
| `gather-xdp-clone/gather_xdp_clone` | gather, push, throughput | `gather-xdp-clone` |
| `gather-xdp-clone/gather_xdp_clone_inline` | inline in the WQE, same header | `gather-inline-ref` |
| `gather-xdp-clone-tstamp/…` | same pair, replace of the MAC pair, latency | same keys in `LATENCY_APPS` |

Both builds stamp the original, so both run on the shared-page path and their
frames are byte-identical. Compare gather against `gather-inline-ref`, never
against `inline-xdp-clone`, whose frames carry no header.

- Build with `make` (the pair) or `make gather-only HDR_LEN=128` (above 64,
  only gather can take the header).
- `axdp_tx.h` must have `AXDP_TX_GATHER`. That means the submodule is on
  `gather`, or `AXDP_INCLUDE=` points at a copy that has it.

### Running

Throughput A/B, header length sweep (NDR, cycles/frame, overload counters):

    export ETH=enp52s0f1np1
    python3 microbenchmark/gather-ab.py --hdr-lens 20,64 --copies 8
    python3 microbenchmark/gather-ab.py --hdr-lens 64,128 --copies 8 --size 128 --flows 1000
    python3 microbenchmark/gather-ab.py --apps gather-inline-ref --hdr-lens 64 --copies 8   # inline only, any driver

The repo scripts (`lat.py`, `no-drop-throughput.py`, `throughput.py`,
`cycles.py`, …) take the gather apps through environment variables. Unset,
nothing changes:

- `BENCH_GATHER=1` adds the gather apps to the tables; `BENCH_GATHER=only`
  runs them alone. Results then go to `results/gather/`.
- `BENCH_APPS=a,b` keeps only those table keys.
- `BENCH_CLONES=0,8` keeps only those copy counts.
- `BENCH_RESULTS_SUBDIR=name` writes under `results/[gather/]name/`. Use it
  for every run that must not overwrite the reference CSVs, such as the same
  apps on another driver.
- `BENCH_GATHER_KO=path` is the `.ko` the gather-driver check compares
  against. It defaults to the in-tree build in `mellanox-clone-xdp`.

For example, latency of the inline reference on whatever driver is loaded:

    BENCH_GATHER=only BENCH_APPS=gather-inline-ref BENCH_CLONES=0,8 \
      BENCH_RESULTS_SUBDIR=conext-driver python3 microbenchmark/lat.py

`launch_app()` refuses to start an app marked `"gather": True` unless the
loaded `mlx5_core` is a gather build and is the `.ko` at `BENCH_GATHER_KO`.
A `.ko` rebuilt but not reloaded is refused too. `gather-inline-ref` is not
marked, so it runs on any A-XDP driver.

### Pitfalls met so far

- **TRex hangs between sessions.** A client that releases the port with the
  Zipf profile's streams still loaded leaves the server unable to serve the
  next `acquire`, until the server is restarted. `gather-ab.py` resets before
  releasing; the other scripts do not. If `connect`/`acquire` times out,
  restart TRex in grecale's `trex-mlx` tmux session:

      ssh grecale 'sudo -n kill $(pgrep _t-rex-64); sleep 8; \
        tmux send-keys -t trex-mlx "sudo -n ./t-rex-64 -i --no-watchdog --cfg cfg/cfg_mlx.yaml 2>&1 | tee /tmp/trex_mlx_cizzo.log" Enter'

- **TRex mbufs.** `cfg_mlx.yaml` now has `mbuf_128: 524288` (was 65536,
  backup in `cfg_mlx.yaml.bak-2026-11-25`). With the old value, 10000 flows
  of 128 B frames aborted the server.
- **Frame size against header length.** The gather apps copy the header out
  of the packet and drop anything shorter than `HDR_LEN`, so `--size` must
  be at least the largest `--hdr-lens`.
- **Memory.** On 25-11-2026 maestrale went OOM: about 124 GB were page_pool
  pages nobody counted. That was before the leak fix. While testing, keep an
  eye on `MemAvailable` and on `ethtool -S $ETH | grep rx_pp_alloc_slow`;
  a steadily growing `rx_pp_alloc_slow` means the pool is taking fresh pages.
  After the fix, 1.9 billion frames left both flat.
- **Latency is not comparable across driver loads.** The probe's p50 sits on
  TRex's 10 µs bucket, and it moved from 7 to 17 µs between two loads of the
  *same* driver running the same code. To compare drivers, alternate them
  over several runs.
- **One run per throughput point varies up to ~8%** on the same point.
  Differences below that are not results.
- **`pkill -f` with a pattern that also appears in your own command line
  kills your shell.** Use `pgrep -af` to look, then kill by PID.
