"""Gather vs inline header A/B: what the header's way to the NIC costs.

Both applications are builds of one program (apps/gather-xdp-clone): on the
driver's shared-page clone path, every emission pushes an HDR_LEN-byte header
copied from the packet's first bytes. The only difference is how the driver
hands that header to the NIC:

  gather-xdp-clone   AXDP_TX_GATHER: copied into the SQ's header ring, own
                     data segment. WQE = 1 WQEBB at every HDR_LEN, plus one
                     extra PCIe read per frame for the header.
  gather-inline-ref  WQE inline header. WQE = 1 WQEBB up to 18 bytes of header,
                     2 above; no extra read. Up to 64 bytes only.

Same frames on the wire, byte for byte, so the columns compare directly. The
interesting HDR_LEN points are 16 vs 20 (where the inline WQE doubles), 64
(the inline ceiling) and 128 (gather alone).

For each HDR_LEN, application and copy count this records:

  ndr_rx_mpps        the no-drop rate (no-drop-throughput.py's search)
  cycles_per_frame   unhalted cycles of all CPUs per emitted frame at the NDR
  over_*             counter deltas in one probe 25% above the NDR. On top of
                     ring-ab.py's, rx_xdp_tx_err: a descriptor the driver
                     refused (too long, no header ring, min-inline mode) is
                     counted there and the frame goes out without its header,
                     so any non-zero value means the point is not measuring
                     what it says.

The app is rebuilt for every HDR_LEN (make -C apps/gather-xdp-clone) and put
back to the default (12) at the end, which is what bench_common's tables run.

Every point sends --size-byte frames, the same for all HDR_LEN, so the input is
the same everywhere. It has to be at least the largest HDR_LEN: the program
copies the header from the packet and drops what is shorter. The default, 64,
covers every HDR_LEN the inline reference can take. The gather-only 128 point
needs --size 128 and fewer flows: TRex's cfg_mlx.yaml sizes its pools for
64-byte frames, and 10000 streams of 128 bytes on 30 cores run mbuf_128 dry and
abort the server. --flows 1000 is fine:

    python3 gather-ab.py --hdr-lens 128 --copies 8 --size 128 --flows 1000

Needs the gather driver loaded (launch_app() checks it against
bench_common.GATHER_KO) and the usual setup: one RX queue, promisc on,
rx_striding_rq and xdp_tx_mpwqe off.

    export ETH=enp52s0f1np1
    python3 gather-ab.py                                    # default matrix
    python3 gather-ab.py --hdr-lens 16,20 --copies 8 --size 128

Output: results/gather_ab.csv (results/gather/gather_ab.csv with BENCH_GATHER
set, like every other script).

The TRex stream set is the zipf profile without no-drop-throughput.py's
latency stream: only port counters are read here. Mind the link at the large
points: 256-byte frames (128 + a 128-byte header) at the 30 Mpps RX cap are
~66 Gb/s, so on a slower link the high copy counts measure the wire.
"""

import argparse
import csv
import importlib.util
import os
import subprocess as sp

import bench_common as bench

HERE = os.path.dirname(os.path.abspath(__file__))


def _load(name, filename):
    spec = importlib.util.spec_from_file_location(name, os.path.join(HERE, filename))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ndt = _load("ndt", "no-drop-throughput.py")
ring_ab = _load("ring_ab", "ring-ab.py")
# The same TRex client classes no-drop-throughput.py set up the path for.
STLClient, STLProfile = ndt.STLClient, ndt.STLProfile

OUT_CSV = bench.result("gather_ab.csv")
APP_DIR = os.path.join(bench.APPS_DIR, "gather-xdp-clone")
DEFAULT_HDR_LEN = 12
MAX_INLINE = 64
MAX_GATHER = 128
COUNTERS = ring_ab.COUNTERS + ("rx_xdp_tx_err", "rx_xdp_tx_xmit")
OVER_FACTOR = 1.25

# The pair, whatever BENCH_GATHER says: this script is about these two alone.
APPS = bench.GATHER_THROUGHPUT_APPS


def ethtool_stats(eth):
    out = sp.run(["ethtool", "-S", eth], capture_output=True, text=True).stdout
    stats = {}
    for line in out.splitlines():
        name, _, value = line.strip().partition(":")
        if name in COUNTERS:
            stats[name] = int(value)
    return stats


def build(hdr_len):
    """Rebuild the pair (or the gather build alone, past the inline ceiling)."""
    target = "all" if hdr_len <= MAX_INLINE else "gather-only"
    print(f"[build] HDR_LEN={hdr_len} ({target})", flush=True)
    sp.run(["make", "-s", "-C", APP_DIR, f"HDR_LEN={hdr_len}", target], check=True)


def setup_trex(size, flows):
    """no-drop-throughput.py's setup_trex(), at @size-byte frames, @flows flows."""
    client = STLClient(server=ndt.TREX_SERVER)
    client.connect()
    client.acquire(ports=ndt.PORTS, force=True)
    client.reset(ports=ndt.PORTS)
    streams = STLProfile.load_py(
        ndt.PROFILE_FILE,
        direction=0,
        port_id=0,
        packet_size=size,
        num_flows=flows,
    ).get_streams()
    client.add_streams(streams, ports=ndt.PORTS)
    return client


def main():
    ints = lambda s: [int(x) for x in s.split(",") if x]  # noqa: E731
    ap = argparse.ArgumentParser(description="Gather vs inline header A/B.")
    ap.add_argument("--hdr-lens", type=ints, default=[12, 16, 20, 64],
                    help="multiples of 4; above 64 only the gather build runs")
    ap.add_argument("--apps", default=",".join(APPS),
                    help=f"comma-separated, of: {', '.join(APPS)}")
    ap.add_argument("--copies", type=ints, default=[1, 8, 64])
    ap.add_argument("--size", type=int, default=64,
                    help="L2 frame size without FCS; at least max(--hdr-lens)")
    ap.add_argument("--flows", type=int, default=10000,
                    help="flows in the Zipf profile; lower it above 64-byte frames")
    args = ap.parse_args()

    if not args.hdr_lens:
        ap.error("--hdr-lens is empty")
    bad = [h for h in args.hdr_lens if h <= 0 or h % 4 or h > MAX_GATHER]
    if bad:
        ap.error(f"HDR_LEN must be a positive multiple of 4, at most {MAX_GATHER}: {bad}")
    if max(args.hdr_lens) > args.size:
        ap.error(f"--size {args.size} is shorter than HDR_LEN {max(args.hdr_lens)}: "
                 "the program would drop every packet")
    names = args.apps.split(",")
    unknown = [n for n in names if n not in APPS]
    if unknown:
        ap.error(f"unknown app(s) {unknown}; known: {', '.join(APPS)}")

    # Only the gather build needs the gather driver; the inline reference
    # runs on any A-XDP driver (that is how the gather patch's cost to the
    # inline path is measured: the same build on both drivers).
    if any(APPS[n].get("gather") for n in names):
        bench.check_gather_driver()
    eth = bench.check_nic(need_inline=True)
    client = setup_trex(args.size, args.flows)
    bench.set_governor("performance")
    rows = []
    fields = ["hdr_len", "application", "frame_size", "configured_copies",
              "ndr_tx_mpps", "ndr_rx_mpps", "ndr_fanout", "cycles_per_frame",
              "core_ghz_sum", "over_tx_mpps", "over_delivered",
              *[f"over_{c}" for c in COUNTERS]]

    def save():
        with open(OUT_CSV, "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=fields, restval="", extrasaction="ignore")
            w.writeheader()
            w.writerows(rows)

    try:
        for hdr_len in args.hdr_lens:
            build(hdr_len)
            print(f"\n######## HDR_LEN {hdr_len} ########", flush=True)
            for name in names:
                if name == "gather-inline-ref" and hdr_len > MAX_INLINE:
                    print(f"  skip {name}: HDR_LEN {hdr_len} is over the inline "
                          f"ceiling ({MAX_INLINE})", flush=True)
                    continue
                for copies in args.copies:
                    print(f"\n=== HDR_LEN {hdr_len} | {name} | copies={copies} ===",
                          flush=True)
                    proc = bench.launch_app(APPS[name], copies)
                    if proc is None:
                        raise RuntimeError(f"{name} did not start")
                    try:
                        best, rate, _ = ndt.find_ndr(client, copies)
                        row = {"hdr_len": hdr_len, "application": name,
                               "frame_size": args.size,
                               "configured_copies": copies}
                        if best:
                            row.update(ndr_tx_mpps=best["measured_tx_mpps"],
                                       ndr_rx_mpps=best["measured_rx_mpps"],
                                       ndr_fanout=best["measured_fanout"])
                            at = ring_ab.cycles_during(client, copies, rate)
                            row.update(cycles_per_frame=at["cycles_per_frame"],
                                       core_ghz_sum=at["core_ghz_sum"])
                            over_rate = rate * OVER_FACTOR
                            c0 = ethtool_stats(eth)
                            over = ring_ab.cycles_during(client, copies, over_rate)
                            c1 = ethtool_stats(eth)
                            row.update(over_tx_mpps=min(over_rate, ndt._tx_cap_mpps(copies)),
                                       over_delivered=over["delivered"])
                            for c in COUNTERS:
                                row[f"over_{c}"] = c1.get(c, 0) - c0.get(c, 0)
                            print(f"  NDR rx={row['ndr_rx_mpps']:.2f} Mpps  "
                                  f"{row['cycles_per_frame'] or 0:.0f} cyc/frame  "
                                  f"over: delivered={over['delivered'] * 100:.1f}% "
                                  f"tx_full={row['over_rx_xdp_tx_full']} "
                                  f"tx_err={row['over_rx_xdp_tx_err']}", flush=True)
                            if row["over_rx_xdp_tx_err"]:
                                print("  WARNING: rx_xdp_tx_err moved -- the driver "
                                      "refused descriptors, see dmesg", flush=True)
                        rows.append(row)
                        save()
                    finally:
                        bench.stop_program(proc)
    finally:
        bench.set_governor("schedutil")
        save()
        # Drop the streams before letting go of the port: a release with the
        # profile's streams still loaded leaves the server unable to serve the
        # next session's acquire.
        try:
            client.reset(ports=ndt.PORTS)
            client.release(ports=ndt.PORTS)
            client.disconnect()
        except Exception as e:  # the server may be the reason we are here
            print(f"[trex] cleanup failed: {e}", flush=True)
        build(DEFAULT_HDR_LEN)


if __name__ == "__main__":
    main()
