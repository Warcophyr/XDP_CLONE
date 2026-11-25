# VXLAN replication node (RFC 9574 AR-REPLICATOR)

The use case picked in `docs/use-cases.md` §3.15 for the shared-page clone
path. A leaf VTEP sends each BUM frame once, VXLAN-encapsulated, to this node.
The node sends it on to every other VTEP on that VNI's flood list, changing
only the outer Ethernet/IP/UDP header. The VXLAN header and the inner frame are
the same bytes for every copy, and no userspace process is on the path, so
the replication is all that gets measured.

```
bpf/
├── vrep.bpf.c        XDP: copy path, or -DAXDP_INLINE for the shared-page path
├── vrep_tc.bpf.c     the same job at TC ingress with bpf_clone_redirect()
├── vrep_bcast.bpf.c  the same job with upstream XDP: devmap + BPF_F_BROADCAST
├── vrep.c            one loader for all three builds; the object picks the hook
├── vrep_common.h     maps, flood list, VXLAN header
├── selftest.c        BPF_PROG_TEST_RUN check of both XDP builds (make check)
└── axdp_tx.h         the inline TX descriptor (copy of mpi-clone/bpf/axdp_tx.h)
scripts/
├── trex-vxlan.py     the sweep: TRex as leaf and as every VTEP
├── linux-vxlan.sh    stock-kernel replicator: vxlan + bridge flood
├── netns-check.py    functional check of tc, xdp-bcast and linux on a veth pair
├── vxlan-cycles.py   cycle breakdown per mode (perf, the PHASES of microbenchmark/cycles.py)
├── plot_vxlan.py     figures out of results/vxlan_summary.csv
├── report.py         docs/vxlan-replicator.html from the summaries
└── report_tpl.html   its template
```

## Design

- **Per-copy change:** destination VTEP address, next-hop MAC, source MAC, IP
  checksum and a zeroed UDP checksum. That is 42 bytes, so the inline build
  puts it in the WQE (`AXDP_TX_REPLACE`) and never writes the packet.
- **Outer source address:** stays the ingress leaf's. The extended-AR draft
  requires this for multihomed leaves, and the copies use it to recognise the
  leaf.
- **Split horizon:** the leaf gets nothing back. The original counts the list
  minus the leaf. Copy *k* goes to entry *k*, or to the last entry if entry *k*
  is the leaf. That is O(1) per copy, and a copy only needs its index.
- **Limits:** at most 65 frames out per frame in (the original plus
  `MLX5E_MAX_XDP_CLONES` = 64), so a flood list holds up to 66 entries if the
  leaf is on it. Outer IPv4 without options only.
- **Config** (`vteps.conf`): `<vni>[-<vni>] <ipv4> <next-hop mac>` per line. A
  VNI's flood list is its lines, in file order.

## Modes compared

| mode | what does the replication |
|---|---|
| `xdp-inline` | `XDP_CLONE_TX`, every frame from the one RX page, header inline |
| `xdp` | `XDP_CLONE_TX`, a page plus a memcpy per copy |
| `xdp-bcast` | upstream XDP, no patch: `bpf_redirect_map(BPF_F_BROADCAST)` over a devmap whose slots all hold this interface. A page plus a copy of the whole frame per slot (`xdpf_clone`); the devmap egress program rewrites each header |
| `tc` | TC ingress, `bpf_clone_redirect()` per copy. The original is uncloned after every clone, so each copy also copies the linear data |
| `linux` | vxlan decap → bridge flood → vxlan encap per VTEP (`skb_clone`, route, neighbour, qdisc) |

`xdp-bcast` has one per-copy hook, the devmap egress program, and the kernel
runs one program per bulk queue rather than per slot (`bq_enqueue()` keeps the
first frame's), so the program cannot be told its slot. It counts instead: the
ingress program stamps a per-CPU sequence number into the metadata, the clones
carry it, and the egress program sees one broadcast's frames in slot order on
the receiving CPU. The devmap has as many slots as the longest flood list;
slots past a shorter list, or the leaf, are dropped there.

`linux` differs from the others in two ways. Both are inherent to building
the node from stock devices:
- the outer source becomes the replicator's own address, not the leaf's;
- it has no split horizon towards the leaf, because the bridge does not know
  which VTEP a frame came from. The sweep keeps the leaf off every flood list,
  so all four modes send the same frames.

Because it re-originates the outer header, `linux` also has no latency figure:
TRex recognises its latency frames by the outer IP ID, which the XDP and TC
paths keep and the vxlan device rewrites.

## Running

Without traffic, on any machine (a few dozen frames, safe beside a benchmark):

```sh
make && make check                       # XDP builds: BPF_PROG_TEST_RUN
sudo python3 scripts/netns-check.py      # tc and linux: real frames on a veth pair
```

On the testbed: maestrale with the patched mlx5 driver loaded (driver Makefile
`reload`), and TRex on grecale running `cfg_mlx.yaml` (port ac:00.0, cabled to
enp52s0f1np1):

```sh
export ETH=enp52s0f1np1
python3 scripts/trex-vxlan.py --modes xdp-inline --vteps 8 --frames 512 --no-ndr   # smoke test
python3 scripts/trex-vxlan.py                                                      # full sweep
python3 scripts/trex-vxlan.py --vnis 1,256 --modes xdp-inline,xdp,tc               # many flood lists
```

Every VTEP 10.200.0.(i+1) gets TRex's MAC as its next hop, so all copies return
to TRex. The leaf is 10.200.1.1 and the replicator 192.168.101.1. The receive
queue is narrowed to one core (`electrode/scripts/dut-cores.sh one`).

The TX ring should be the driver Makefile's 32768: at 64 VTEPs a smaller ring
drops on `rx_xdp_tx_full` before the core saturates (`docs/tx-ring.html`).

Output: `results/vxlan_summary.csv` and `results/vxlan_probes.csv`. Each point
records:
- the no-drop rate in input frames/s, capped where the DUT's egress reaches line
  rate or TRex's 30 Mpps;
- at a fixed 500k output frames/s, the unhalted kernel cycles per output frame
  (`perf -e cycles:k`, all CPUs minus their idle count, and the receive core
  alone). Kernel only, because the DUT's background is bursty userspace
  (desktop, editor server) that, summed over 16 CPUs, was as large as the XDP
  signal. In the smoke test the other cores stayed at idle in every mode, so the
  two figures agree;
- TRex's latency histogram, one sample per copy.

`python3 scripts/plot_vxlan.py` turns the summary into three figures in
`results/figures/`:
- `vxlan-cpu`: cycles per output frame against the number of VTEPs;
- `vxlan-size`: the same metric against frame size;
- `vxlan-ndr`: no-drop Gbit/s.
