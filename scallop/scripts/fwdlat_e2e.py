#!/usr/bin/env python3
"""The Scallop paper's Figure 15 (forwarding latency, two-party call, Scallop
against mediasoup), the same way for every SFU: an RTP sender and a receiver in
two network namespaces on grecale, the SFU on maestrale in between, one-way
latency on grecale's clock (scallop/test/rtpclock.py).

    sudo -v; python3 fwdlat_e2e.py <out dir> [pps] [seconds]

TRex must be off: the namespaces sit on grecale's port (electrode/scripts/
cluster.sh, CLIENTS_ON_DUT=0: elec-cl sends, elec-r0 receives). Each variant
twice, maestrale's interrupt moderation as found and then off. The flow to
port 3000 is steered to queue 0 on the replicating core, as in sfubench.py; the
NIC and the moderation are put back at the end, SIGINT/SIGTERM included.

Variants: fc (header-only replication), the SFU in its three builds (sfu-hi:
every receiver at full rate) and mediasoup (one worker on one core). N = 1, as
in a two-party call; their call is ~290 packets/s per participant.

FWDLAT_FANOUTS="1 2 4 ... 64" (default "1"): the same for a meeting of N+1, N
receivers in elec-r0 on N ports (rtpclock.py recvn), per packet the first and
the last copy (Onyx's overall multicast latency) and the gap between them.
Written to fwdlat_e2e_n.csv and grid-<variant>-<n>-<moderation>-<metric>.csv;
with the default the run is the earlier Figure 15 one, files and all.
"""
import csv
import os
import subprocess as sp
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
sys.path.insert(0, os.path.join(ROOT, "repbench"))
import latcpu as lc  # noqa: E402
import repbench as rb  # noqa: E402
import sfubench as sb  # noqa: E402

GRECALE = "grecale"
REMOTE = "XDP_CLONE"
PORT, RPORT, SPORT = 3000, 40000, 1234
VARIANTS = os.environ.get("FWDLAT_VARIANTS",
                          "fc fc-gather fc-bcast sfu-hi sfu-hi-gather sfu-hi-bcast ms").split()
FANOUTS = [int(x) for x in os.environ.get("FWDLAT_FANOUTS", "1").split()]
# FWDLAT_SIZES="74 1200": frame sizes of the fan-out runs (default 1200, the
# grid names then carry no size). "tc" in FWDLAT_VARIANTS is the replicator's TC
# build: maestrale's routing XDP program without -R, so port 3000 goes on to
# the TC ingress filter that clones.
SIZES = [int(x) for x in os.environ.get("FWDLAT_SIZES", "1200").split()]


def ssh(cmd, check=True):
    r = sp.run(["ssh", GRECALE, cmd], capture_output=True, text=True)
    if check and r.returncode:
        raise RuntimeError(f"{cmd}: {r.stderr.strip()}")
    return r.stdout


def kv(text):
    return dict(line.split("=", 1) for line in text.splitlines() if "=" in line)


def start(v, workdir, rcv_ip, rcv_mac, src_ip, src_mac, n=1):
    """The SFU for variant v on maestrale, n receivers on rcv_ip's ports
    RPORT.. RPORT+n-1; returns the processes to stop."""
    os.makedirs(workdir, exist_ok=True)
    procs = []
    rcv = os.path.join(workdir, "receivers.conf")
    hosts = os.path.join(workdir, "hosts.conf")
    with open(rcv, "w") as f:
        for i in range(n):
            f.write(f"{rcv_ip}:{RPORT + i} {rcv_mac}\n")
    with open(hosts, "w") as f:
        f.write(f"{src_ip} {src_mac}\n")

    def launch(cmd):
        p = rb.bench.launch_program(cmd, "")
        if p is None:
            raise RuntimeError(f"failed to start: {cmd}")
        procs.append(p)
    if v in sb.FC_OBJS:
        launch(f"sudo {rb.FCREP} xdp {rb.ETH} -o {rb.XDP_OBJS[sb.FC_OBJS[v]]} -r {rcv} -x {hosts} "
               f"-f {rb.FANOUT_IP} -p {PORT} -R")
    elif v == "tc":
        launch(f"sudo {rb.FCREP} xdp {rb.ETH} -o {rb.OBJ_XDP} -r {rcv} -x {hosts} "
               f"-f {rb.FANOUT_IP} -p {PORT}")
        launch(f"sudo {rb.FCREP} tc {rb.ETH} ingress -o {rb.OBJ_TC} -r {rcv} "
               f"-f {rb.FANOUT_IP} -p {PORT}")
    elif v == sb.MS:
        launch(f"sudo {rb.FCREP} xdp {rb.ETH} -o {rb.XDP_OBJS['xdp']} -r {rcv} -x {hosts} "
               f"-f {rb.FANOUT_IP} -p {PORT}")
        rcvs = " ".join(f"{rcv_ip}:{RPORT + i}" for i in range(n))
        launch(f"env SFU_LISTEN={rb.FANOUT_IP} SFU_PORT={PORT} SFU_RECEIVERS='{rcvs}' "
               f"taskset -c {rb.SOCK_CPU} node {sb.MS_JS}")
    else:
        conf = os.path.join(workdir, "streams.conf")
        with open(conf, "w") as f:
            f.write(f"stream {src_ip} {SPORT} 0x11223344\n")
            for i in range(n):
                f.write(f"rcv {rcv_ip} {RPORT + i} {rcv_mac} nosvc\n")
        launch(f"sudo {sb.SFUCTL} {rb.ETH} -o {sb.SFU_OBJS[sb.build_of(v)]} -c {conf} "
               f"-s {rb.FANOUT_IP}:{PORT} -d 12")
    return procs


def run_fanouts(out, pps, secs, coal, r_ip, r_mac, s_ip, s_mac):
    """Every variant at every N in FANOUTS, moderation as found and off."""
    rows = []
    for n in FANOUTS:
        for v in VARIANTS:
            procs = []
            try:
                procs = start(v, os.path.join(out, "conf", f"{v}-{n}"), r_ip, r_mac, s_ip, s_mac, n)
                time.sleep(1 + n / 16)
                for size, mode in [(z, m) for z in SIZES for m in ("default", "off")]:
                    lc.coalesce_apply(mode, coal)
                    tag = f"{v}-{n}-{mode}" if SIZES == [1200] else f"{v}-{n}-{size}-{mode}"
                    pre = f"/tmp/rtpclock-{tag}"
                    ssh(f"rm -f {pre}-*.csv", check=False)
                    rx = sp.Popen(["ssh", GRECALE, f"sudo ip netns exec elec-r0 python3 "
                                   f"~/{REMOTE}/scallop/test/rtpclock.py recvn {RPORT} {n} "
                                   f"{secs + 4} {pre}"], stdout=sp.PIPE, text=True)
                    time.sleep(1.5)
                    tx = kv(ssh(f"sudo ip netns exec elec-cl python3 ~/{REMOTE}/scallop/test/rtpclock.py "
                                f"send {rb.FANOUT_IP} {PORT} {pps} {secs} {SPORT} {size}"))
                    res = kv(rx.communicate()[0])
                    for metric in ("oml", "first", "win", "all"):
                        sp.run(["scp", "-q", f"{GRECALE}:{pre}-{metric}.csv",
                                os.path.join(out, f"grid-{tag}-{metric}.csv")])
                    row = {"variant": v, "n": n, "frame": size, "moderation": mode, "pps": pps,
                           "secs": secs, "sent": tx.get("sent", ""), **res}
                    rows.append(row)
                    rb.log(f"  N {n} {v} {size} B moderation {mode}: {res.get('complete', 0)}/{tx.get('sent', '?')} "
                           f"complete, last copy p50 {res.get('oml_p50_us', '?')} p99 "
                           f"{res.get('oml_p99_us', '?')} us, first p50 {res.get('first_p50_us', '?')}")
                lc.coalesce_apply("default", coal)
            except Exception as e:
                rb.log(f"  ERROR N {n} {v}: {e!r}")
                lc.coalesce_apply("default", coal)
            finally:
                for p in reversed(procs):
                    rb.bench.stop_program(p)
            keys = list(dict.fromkeys(k for r in rows for k in r))
            with open(os.path.join(out, "fwdlat_e2e_n.csv"), "w", newline="") as f:
                w = csv.DictWriter(f, fieldnames=keys)
                w.writeheader()
                w.writerows(rows)
    return 0


def main():
    rb.restore_on_signals()
    out = sys.argv[1]
    pps = int(sys.argv[2]) if len(sys.argv) > 2 else 300
    secs = float(sys.argv[3]) if len(sys.argv) > 3 else 20
    os.makedirs(out, exist_ok=True)
    if ssh("pgrep -f '^./_t-rex-64' || true").strip():
        sys.exit("TRex is running on grecale: stop it first")
    rb.bench.check_nic(rb.ETH, need_inline=True)
    ssh(f"sudo CLIENTS_ON_DUT=0 ~/{REMOTE}/electrode/scripts/cluster.sh up 1 > /dev/null")
    r_ip, r_mac = ssh(f"sudo ~/{REMOTE}/flexicast/scripts/receivers.sh receivers").split()[:2]
    s_ip, s_mac = ssh(f"sudo ~/{REMOTE}/flexicast/scripts/receivers.sh source").split()[:2]
    ssh(f"mkdir -p {REMOTE}/scallop/test")
    sp.run(["scp", "-q", os.path.join(ROOT, "scallop/test/rtpclock.py"),
            f"{GRECALE}:{REMOTE}/scallop/test/rtpclock.py"], check=True)
    rb.log(f"sender {s_ip} (elec-cl), receiver {r_ip} (elec-r0), {pps} packets/s, {secs:.0f} s")

    snap = rb.nicstate.snapshot(rb.ETH)
    rb.nicstate.save(os.path.join(out, "nic_before.json"), snap)
    coal = lc.coalesce_snapshot()
    added, rows = [], []
    try:
        added = rb.nicstate.steer(rb.ETH, snap, rb.REP_CPU, [PORT])
        rb.bench.set_governor("performance")
        if FANOUTS != [1]:
            return run_fanouts(out, pps, secs, coal, r_ip, r_mac, s_ip, s_mac)
        for v in VARIANTS:
            procs = []
            try:
                procs = start(v, os.path.join(out, "conf", v), r_ip, r_mac, s_ip, s_mac)
                time.sleep(1)
                for mode in ("default", "off"):
                    lc.coalesce_apply(mode, coal)
                    grid = f"/tmp/rtpclock-{v}-{mode}.csv"
                    ssh(f"rm -f {grid}", check=False)   # never fetch an earlier run's grid
                    rx = sp.Popen(["ssh", GRECALE, f"sudo ip netns exec elec-r0 python3 "
                                   f"~/{REMOTE}/scallop/test/rtpclock.py recv {RPORT} {secs + 4} {grid}"],
                                  stdout=sp.PIPE, text=True)
                    time.sleep(1.5)
                    tx = kv(ssh(f"sudo ip netns exec elec-cl python3 ~/{REMOTE}/scallop/test/rtpclock.py "
                                f"send {rb.FANOUT_IP} {PORT} {pps} {secs} {SPORT}"))
                    res = kv(rx.communicate()[0])
                    sp.run(["scp", "-q", f"{GRECALE}:{grid}", os.path.join(out, f"grid-{v}-{mode}.csv")])
                    row = {"variant": v, "moderation": mode, "pps": pps, "secs": secs,
                           "sent": tx.get("sent", ""), **res}
                    rows.append(row)
                    rb.log(f"  {v} moderation {mode}: received {res.get('received', 0)}/{tx.get('sent', '?')}, "
                           f"p50 {res.get('lat_p50_us', '?')} p99 {res.get('lat_p99_us', '?')} us")
                lc.coalesce_apply("default", coal)
            except Exception as e:
                rb.log(f"  ERROR {v}: {e!r}")
                lc.coalesce_apply("default", coal)
            finally:
                for p in reversed(procs):
                    rb.bench.stop_program(p)
            keys = list(dict.fromkeys(k for r in rows for k in r))
            with open(os.path.join(out, "fwdlat_e2e.csv"), "w", newline="") as f:
                w = csv.DictWriter(f, fieldnames=keys)
                w.writeheader()
                w.writerows(rows)
        return 0
    finally:
        lc.coalesce_apply("default", coal)
        problems = rb.nicstate.restore(rb.ETH, snap, added)
        rb.bench.set_governor(snap["governor"])
        ssh(f"sudo ~/{REMOTE}/electrode/scripts/cluster.sh down > /dev/null", check=False)
        rb.log("NIC restored" + ("" if not problems else " WITH PROBLEMS: " + "; ".join(problems)))


if __name__ == "__main__":
    sys.exit(main())
