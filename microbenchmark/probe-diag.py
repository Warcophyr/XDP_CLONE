"""Where do the latency probes go? One short test per case, with both ends' counters.

core-sweep.py's latency test sends an uncloned 1 kpps probe next to the fan-out
load and counts the probes that come back. At 64 B a lot of them do not, and the
latency of the survivors is all the percentiles describe. This runs single
cases and puts side by side:

  TRex   probe packets sent and received (flow stats), the histogram's samples,
         and the latency error counters (dropped, out-of-order, duplicate,
         sequence jumps), so a probe that never arrived can be told from one
         that arrived and was not timed.
  DUT    the NIC's counters over the same window: frames dropped for lack of a
         buffer, dropped by the XDP program, XDP TX queue full or failed,
         discards at the PHY.

    export ETH=enp52s0f1np1
    python3 probe-diag.py                       # every case
    python3 probe-diag.py --only 3,4            # a few of them
    python3 probe-diag.py --list
"""

import argparse
import os
import subprocess as sp
import sys
import importlib.util
from time import sleep

from tqdm import tqdm

sys.path.append("/trex/v3.08/automation/trex_control_plane/interactive")
from trex.stl.api import STLProfile

import bench_common as bench


def _load(name, filename):
    spec = importlib.util.spec_from_file_location(name, os.path.join(bench.BASE_DIR, filename))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


cs = _load("core_sweep", "core-sweep.py")
sweep = cs.sweep

PORTS = [0]
SETTLE = 2
WINDOW = 5

# (cores, application, copies, load frames/s on the wire, load size, probe size, probe pps)
CASES = [
    (1, "xdp-clone",           1,  500_000,  64,  64, 1000),   # control, returns every probe
    (1, "xdp-bpf-f-broadcast", 1,  500_000,  64,  64, 1000),
    (1, "xdp-bpf-f-broadcast", 16, 500_000,  64,  64, 1000),
    (1, "xdp-bpf-f-broadcast", 16, 0,        64,  64, 1000),   # probe alone
    (1, "xdp-bpf-f-broadcast", 16, 100_000,  64,  64, 1000),
    (1, "xdp-bpf-f-broadcast", 16, 500_000,  128, 128, 1000),  # size
    (1, "xdp-bpf-f-broadcast", 16, 500_000,  64,  64, 100),    # probe rate
    (1, "xdp-bpf-f-broadcast", 16, 500_000,  64,  256, 1000),  # probe size alone
    (1, "xdp-bpf-f-broadcast", 16, 500_000,  256, 256, 1000),
    (4, "xdp-clone",           1,  2_000_000, 64, 64, 1000),   # the multi-core case
    (4, "xdp-clone",           1,  0,        64,  64, 1000),
    (1, "xdp-clone",           1,  0,        64,  64, 1000),   # 12: probe alone, the app that returns everything
    (1, "xdp-bpf-f-broadcast", 16, 0,        256, 256, 1000),  # 13: probe alone, larger
    (1, "xdp-bpf-f-broadcast", 16, 0,        1400, 1400, 1000),
    (1, "xdp-bpf-f-broadcast", 16, 0,        64,  64, 100),    # 15: probe alone, slow
    (1, "tc-clone",            1,  0,        64,  64, 1000),
    (1, "inline-xdp-clone",    1,  0,        64,  64, 1000),
    (1, "xdp-clone",           0,  500_000,  64,  64, 1000),   # 17: no clones at all, load just bounced
    (1, "xdp-clone",           0,  0,        64,  64, 1000),   # 18: no clones, probe alone
]

# What to show from ethtool -S: any counter with one of these in its name.
KEYS = ("out_of_buffer", "discards_phy", "xdp_drop", "xdp_tx_full", "xdp_tx_err",
        "xdp_tx_xmit", "xdp_redirect", "xdp_tx_cqe", "dropped", "buff_alloc_err",
        "pp_alloc_empty", "rx_crc_errors", "xdp_xmit", "xdp_nops", "xdp_full", "xdp_err")


def ethtool_stats(iface):
    out = sp.run(["ethtool", "-S", iface], capture_output=True, text=True).stdout
    d = {}
    for line in out.splitlines():
        if ":" not in line:
            continue
        k, _, v = line.partition(":")
        k, v = k.strip(), v.strip()
        if v.lstrip("-").isdigit():
            d[k] = int(v)
    return d


def total_of(d, name):
    """Sum a per-queue counter over every queue plus the aggregate, once."""
    if name in d:
        return d[name]
    return sum(v for k, v in d.items() if k.startswith("rx") and k.endswith("_" + name))


CAPTURE = False
NOCLEAR = False
TIMELINE = False
ORIGINAL = False
SNAPSHOT = False
FRESH = False
_pg_next = [1000]


def show_frames(frames):
    """The probe frames TRex received: their length and bytes."""
    import base64
    probes = []
    for fr in frames:
        b = fr.get("binary")
        if isinstance(b, str):
            b = base64.b64decode(b)
        b = bytes(b or b"")
        if len(b) > 38 and b[12:14] == b"\x08\x00" and int.from_bytes(b[36:38], "big") == 8902:
            probes.append(b)
    tqdm.write(f"  captured {len(frames)} frames, {len(probes)} of them probes")
    lens = sorted({len(b) for b in probes})
    tqdm.write(f"  probe frame lengths seen: {lens}")
    for b in probes[:2]:
        tqdm.write("  probe frame: " + b.hex(" ", 2))


def run_case(client, iface, case, i):
    cores, app, copies, load_fps, lsize, psize, ppps = case
    tqdm.write(f"\n##### case {i}: {cores} core(s) {app} copies={copies} load={load_fps} fps "
               f"load {lsize} B probe {psize} B at {ppps} pps")
    cs.set_cores(iface, cores, cs.tx_ring(iface))
    proc = bench.launch_app(bench.LATENCY_APPS[app], copies)
    if proc is None:
        raise RuntimeError("cannot start " + app)
    try:
        load_pps = max(1, load_fps // (copies + 1)) if load_fps else 0
        pg_probe, pg_load = (_pg_next[0], _pg_next[0] + 1) if FRESH else (1, 2)
        _pg_next[0] += 2
        os.environ.update({"MCL_PG_PROBE": str(pg_probe), "MCL_PG_LOAD": str(pg_load),
                           "MCL_LOAD_PPS": str(load_pps), "MCL_PROBE_PPS": str(ppps),
                           "MCL_SIZE": str(lsize), "MCL_PROBE_SIZE": str(psize), "MCL_FLOWS": "1024"})
        client.stop(ports=PORTS)
        client.reset(ports=PORTS)
        if ORIGINAL:
            os.environ.update({"CLONLAT_LOAD_PPS": str(load_pps), "CLONLAT_PROBE_PPS": str(ppps)})
            prof = bench.profile("clonlat.py")
        else:
            prof = cs.LAT_PROFILE
        client.add_streams(STLProfile.load_py(prof, direction=0, port_id=0).get_streams(), ports=PORTS)
        client.start(ports=PORTS, force=True)
        sleep(SETTLE)
        try:
            u = client.get_util_stats()
            busy = sorted((c["id"], max(c["history"][-3:])) for c in u.get("cpu", []) if c.get("history"))
            act = [f"{i}:{v}%" for i, v in busy if v and v > 0]
            tqdm.write("  TRex busy threads (id:%): " + (" ".join(act) or "none"))
        except Exception as exc:
            tqdm.write(f"  util stats: {exc}")
        cap = None
        if CAPTURE:
            cap = client.start_capture(rx_ports=PORTS, limit=400, mode="fixed")["id"]
        if not NOCLEAR:
            client.clear_pgid_stats(clear_flow_stats=True, clear_latency_stats=True)
        snap0 = None
        if SNAPSHOT:
            snap0 = client.get_pgid_stats([pg_probe, pg_load])
        port0 = client.get_stats(ports=PORTS)[0]
        dut0 = ethtool_stats(iface)
        if TIMELINE:
            prev_rx = prev_t = None
            row = []
            for _ in range(20):
                sleep(0.5)
                st = client.get_pgid_stats([pg_probe, pg_load])
                le = st.get("latency", {})
                en = le.get(pg_probe, le.get(str(pg_probe), {}))
                tot = sum(int(v) for v in en.get("latency", {}).get("histogram", {}).values())
                fl = st.get("flow_stats", {})
                fe = fl.get(pg_probe, fl.get(str(pg_probe), {}))
                rx = int(bench.counter_total(fe.get("rx_pkts", {}), "rx_pkts")) if fe else 0
                if prev_rx is not None:
                    row.append((rx - prev_rx, tot - prev_t))
                prev_rx, prev_t = rx, tot
            tqdm.write("  per 0.5 s (arrived/timed): " + " ".join(f"{a}/{b}" for a, b in row))
        sleep(WINDOW)
        if cap is not None:
            frames = []
            client.fetch_capture_packets(cap, frames, pkt_count=400)
            client.stop_capture(cap)
            show_frames(frames)
        stats = client.get_pgid_stats([pg_probe, pg_load])
        port1 = client.get_stats(ports=PORTS)[0]
        dut1 = ethtool_stats(iface)
    finally:
        client.stop(ports=PORTS)
        bench.stop_program(proc)

    PG1, PG2 = pg_probe, pg_load
    if SNAPSHOT:
        def hist_of(st):
            le = st.get("latency", {})
            en = le.get(PG1, le.get(str(PG1), {}))
            return {float(k): int(v) for k, v in en.get("latency", {}).get("histogram", {}).items()}
        h0, h1 = hist_of(snap0), hist_of(stats)
        win = {k: h1.get(k, 0) - h0.get(k, 0) for k in set(h0) | set(h1)}
        neg = {k: v for k, v in win.items() if v < 0}
        samples_win = sum(v for v in win.values() if v > 0)
        def flows(st, key):
            fl = st.get("flow_stats", {})
            e = fl.get(PG1, fl.get(str(PG1), {}))
            return int(bench.counter_total(e.get(key, {}), key)) if e else 0
        ptx_w = flows(stats, "tx_pkts") - flows(snap0, "tx_pkts")
        tqdm.write("  window buckets (us:count): " + " ".join(f"{k:g}:{v}" for k, v in sorted(win.items()) if v > 0))
        tqdm.write(f"  SNAPSHOT window: probes sent {ptx_w}  timed {samples_win}  "
                   f"({100.0 * samples_win / ptx_w:.0f}% of sent)  negative buckets: {neg or 'none'}")
    flow = stats.get("flow_stats", {})
    lat = stats.get("latency", {})
    def f(pg, key):
        e = flow.get(pg, flow.get(str(pg), {}))
        return int(bench.counter_total(e.get(key, {}), key)) if e else 0
    entry = lat.get(PG1, lat.get(str(PG1), {}))
    hist = entry.get("latency", {}).get("histogram", {})
    samples = int(sum(int(v) for v in hist.values()))
    err = entry.get("err_cntrs", {}) or {}
    ptx, prx = f(PG1, "tx_pkts"), f(PG1, "rx_pkts")
    ltx, lrx = f(PG2, "tx_pkts"), f(PG2, "rx_pkts")
    tqdm.write(f"  TRex probe: sent {ptx}  received {prx}  timed {samples}  "
               f"({100.0 * samples / ptx:.0f}% of sent)" if ptx else "  TRex probe: nothing sent")
    tqdm.write(f"  TRex load : sent {ltx}  received {lrx}  fan-out {lrx / ltx:.2f}" if ltx else "  TRex load : none")
    lv = entry.get("latency", {})
    top = sorted(((float(k), int(v)) for k, v in hist.items() if int(v) > 0))
    tqdm.write(f"  TRex latency: min={lv.get('total_min')} avg={lv.get('average')} max={lv.get('total_max')} "
               f"last_max={lv.get('last_max')}  buckets(us:count)=" +
               " ".join(f"{k:g}:{v}" for k, v in top[:12]) + (" ..." if len(top) > 12 else ""))
    tqdm.write("  TRex latency errors: " + (", ".join(f"{k}={v}" for k, v in err.items()) or "none"))
    tqdm.write(f"  TRex port: tx {port1['opackets'] - port0['opackets']:.0f} rx {port1['ipackets'] - port0['ipackets']:.0f} packets")
    diffs = {k: dut1[k] - dut0.get(k, 0) for k in dut1
             if any(w in k for w in KEYS) and dut1[k] - dut0.get(k, 0) != 0}
    # collapse the per-queue copies of a counter into one line
    shown = {}
    for k, v in diffs.items():
        base = k
        if k.startswith("rx") and "_" in k and k[2:k.index("_")].isdigit():
            base = "rxN" + k[k.index("_"):]
        shown[base] = shown.get(base, 0) + v
    tqdm.write("  DUT counters over the window: " + (", ".join(f"{k}={v}" for k, v in sorted(shown.items())) or "no drops or errors"))


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--only", default="", help="comma-separated case numbers")
    p.add_argument("--list", action="store_true")
    p.add_argument("--capture", action="store_true", help="also dump the probe frames TRex receives")
    p.add_argument("--fresh-pgid", action="store_true",
                   help="give each case new pg_ids and read without clearing")
    p.add_argument("--timeline", action="store_true",
                   help="sample the counters every 0.5 s for 10 s and print how many probes arrived and were timed in each step")
    p.add_argument("--original-profile", action="store_true",
                   help="use profiles/clonlat.py (52 B probe, one-flow load) as lat.py does; sizes in the case are ignored")
    p.add_argument("--snapshot", action="store_true",
                   help="never clear: read the cumulative histogram at both ends of the window and subtract it here")
    p.add_argument("--no-clear", action="store_true",
                   help="do not clear TRex's stats: read the counters since the streams started")
    p.add_argument("--repeat", type=int, default=1, help="run each selected case this many times")
    p.add_argument("--probe-pps", default="", help="run the selected cases once per probe rate")
    p.add_argument("--probe-sizes", default="", help="run the selected cases once per probe size (load size follows)")
    args = p.parse_args()
    if args.list:
        for i, c in enumerate(CASES, 1):
            print(i, c)
        return
    global CAPTURE, NOCLEAR, FRESH
    CAPTURE = args.capture
    NOCLEAR = args.no_clear or args.fresh_pgid or args.snapshot
    global SNAPSHOT, ORIGINAL, TIMELINE
    TIMELINE = args.timeline
    SNAPSHOT = args.snapshot
    ORIGINAL = args.original_profile
    FRESH = args.fresh_pgid
    only = {int(x) for x in args.only.split(",") if x.strip()}
    iface = bench.check_nic(need_inline=True)
    saved = {irq: cs.irq_affinity(irq) for irq in cs.comp_irqs(iface).values()}
    orig_ch = cs.current_channels(iface)
    client = sweep.connect_trex()
    bench.set_governor("performance")
    try:
        for i, case in enumerate(CASES, 1):
            if only and i not in only:
                continue
            if args.probe_pps:
                for pp in [int(x) for x in args.probe_pps.split(",")]:
                    c = (case[0], case[1], case[2], case[3], case[4], case[5], pp)
                    run_case(client, iface, c, i)
            elif args.probe_sizes:
                for sz in [int(x) for x in args.probe_sizes.split(",")]:
                    c = (case[0], case[1], case[2], case[3], sz, sz, case[6])
                    run_case(client, iface, c, i)
            else:
                for _ in range(args.repeat):
                    run_case(client, iface, case, i)
    finally:
        sp.run(["sudo", "ethtool", "-L", iface, "combined", str(orig_ch)])
        sp.run(["sudo", "ethtool", "-X", iface, "equal", "1"])
        cs.restore_irqs(iface, saved)
        bench.set_governor("schedutil")
        sweep.release_trex(client)


if __name__ == "__main__":
    main()
