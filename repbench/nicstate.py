"""Snapshot, steer and restore the DUT port -- exactly, on a shared testbed.

The colleague's state is not the driver default and not what dut-cores.sh's
`restore` writes (that one assumes 16 or 32 queues; this port runs 4), so the
only correct restore is the one read back before touching anything. What is
changed, and nothing else:

  ntuple filters on, two rules: the replicated load (udp/4433) and the latency
  probe (udp/8902) to queue 0. The probe has to queue behind the replication
  work on the same core, or its latency says nothing about the variants; the
  microbenchmark gets that for free from `equal 1`, which we do not set.

  RSS indirection over queues 1..n-1, so that nothing else lands on queue 0.

  queue 0's completion interrupt moved to REP_CPU, an otherwise idle physical
  core (cpu 0, where it sits, takes the machine's housekeeping).

dut-cores.sh fanout is not used: it writes `equal $(nproc)-1`, which fails on a
4-channel port.
"""
import json
import os
import re
import subprocess as sp


def _run(cmd, check=True):
    r = sp.run(cmd, shell=True, capture_output=True, text=True)
    if check and r.returncode != 0:
        raise RuntimeError(f"{cmd}: {r.stderr.strip() or r.stdout.strip()}")
    return r.stdout


def comp_irqs(eth):
    """[(irq, name, affinity)] of the port's completion interrupts, in order."""
    pci = os.path.basename(os.path.realpath(f"/sys/class/net/{eth}/device"))
    names = {}
    with open("/proc/interrupts") as f:
        for line in f:
            p = line.split()
            if p and p[0].endswith(":") and p[0][:-1].isdigit():
                names[int(p[0][:-1])] = p[-1]
    out = []
    for irq in sorted(int(i) for i in os.listdir(f"/sys/class/net/{eth}/device/msi_irqs")):
        name = names.get(irq, "")
        if name.startswith("mlx5_comp") and name.endswith("@pci:" + pci):
            with open(f"/proc/irq/{irq}/smp_affinity_list") as f:
                out.append((irq, name, f.read().strip()))
    return out


def snapshot(eth):
    s = {"eth": eth}
    s["indir_raw"] = _run(f"ethtool -x {eth}")
    entries = []
    for line in s["indir_raw"].splitlines():
        m = re.match(r"\s*\d+:\s+(.*)", line)
        if m:
            entries += [int(x) for x in m.group(1).split()]
    s["indir"] = entries
    s["channels"] = int(re.search(r"Current hardware settings:.*?Combined:\s+(\d+)",
                                  _run(f"ethtool -l {eth}"), re.S).group(1))
    s["ntuple"] = "on" if "ntuple-filters: on" in _run(f"ethtool -k {eth}") else "off"
    s["rules_raw"] = _run(f"sudo ethtool -n {eth}", check=False)
    s["rules"] = [int(x) for x in re.findall(r"Filter:\s+(\d+)", s["rules_raw"])]
    s["irqs"] = comp_irqs(eth)
    s["irqbalance"] = sp.run("systemctl is-active --quiet irqbalance", shell=True).returncode == 0
    s["priv_flags"] = _run(f"sudo ethtool --show-priv-flags {eth}")
    s["rings"] = _run(f"ethtool -g {eth}")
    s["xdp_attached"] = " id " in _run(f"sudo bpftool net show dev {eth}", check=False)
    s["ingress_filters"] = _run(f"sudo tc filter show dev {eth} ingress", check=False).strip()
    s["qdisc"] = _run(f"tc qdisc show dev {eth}", check=False)
    with open("/sys/devices/system/cpu/cpu0/cpufreq/scaling_governor") as f:
        s["governor"] = f.read().strip()
    return s


def _indir_equal(entries):
    """K if the table is `equal K` (0..K-1 repeating from queue 0), else None."""
    if not entries:
        return None
    k = max(entries) + 1
    return k if all(e == i % k for i, e in enumerate(entries)) else None


def steer(eth, snap, rep_cpu, ports):
    if snap["rules"]:
        raise RuntimeError(f"{eth} already has ntuple rules {snap['rules']}: not touching them")
    if snap["irqbalance"]:
        _run("sudo systemctl stop irqbalance")
    _run(f"sudo ethtool -K {eth} ntuple on")
    added = []
    for port in ports:
        out = _run(f"sudo ethtool -N {eth} flow-type udp4 dst-port {port} action 0")
        m = re.search(r"ID (\d+)", out)
        if m:
            added.append(int(m.group(1)))
    # If the driver did not print the ID, read it back.
    if len(added) != len(ports):
        added = [int(x) for x in re.findall(r"Filter:\s+(\d+)", _run(f"sudo ethtool -n {eth}"))]
    n = snap["channels"]
    if n > 1:
        _run(f"sudo ethtool -X {eth} start 1 equal {n - 1}")
    irq0 = snap["irqs"][0][0]
    _run(f"echo {rep_cpu} | sudo tee /proc/irq/{irq0}/smp_affinity_list")
    return added


def restore(eth, snap, added):
    """Put back what steer() changed; report anything it cannot."""
    problems = []
    for rid in added:
        _run(f"sudo ethtool -N {eth} delete {rid}", check=False)
    k = _indir_equal(snap["indir"])
    if k:
        _run(f"sudo ethtool -X {eth} equal {k}", check=False)
    else:
        problems.append("RSS table was not `equal K`; left at `equal channels`")
        _run(f"sudo ethtool -X {eth} equal {snap['channels']}", check=False)
    _run(f"sudo ethtool -K {eth} ntuple {snap['ntuple']}", check=False)
    for irq, _name, aff in snap["irqs"]:
        _run(f"echo {aff} | sudo tee /proc/irq/{irq}/smp_affinity_list", check=False)
    if snap["irqbalance"]:
        _run("sudo systemctl start irqbalance", check=False)
    now = snapshot(eth)
    def norm(v):
        # A snapshot read back from JSON has lists where a fresh one has tuples.
        return [list(x) if isinstance(x, (list, tuple)) else x for x in v] if isinstance(v, list) else v

    for key in ("indir", "ntuple", "rules", "irqs", "channels"):
        if norm(now[key]) != norm(snap[key]):
            problems.append(f"{key} differs after restore: {now[key]} != {snap[key]}")
    return problems


def save(path, snap):
    with open(path, "w") as f:
        json.dump(snap, f, indent=1)
