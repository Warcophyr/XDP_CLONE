#!/usr/bin/env python3
"""Run the microbenchmark/ scripts against the SPIRIT variants.

Nothing is reimplemented: this swaps the application tables of bench_common
for the SPIRIT ones, points the results at spirit/benchmark/results/, and runs
the chosen microbenchmark script as if it had been started directly. The
scripts look everything up through the bench_common module at call time, and
runpy hands them the same module object, so the swap is all it takes;
bench_common.py itself is not modified.

    export ETH=enp52s0f1np1          # on the DUT, like every other script
    python3 spirit_bench.py size --sizes 64,1514        # NDR + cycles/frame
    python3 spirit_bench.py lat                          # latency, n = 0..4
    python3 spirit_bench.py ndr                          # NDR with latency
    python3 spirit_bench.py cycles                       # where the cycles go
    python3 spirit_bench.py plot-size                    # figures from `size`

Anything after the subcommand goes to the script (--apps, --copies, ...).
`size` defaults to --copies 0,1,2,3,4 --sizes 64,1514, and cycles uses the
same copy list (SPIRIT has at most 5 paths;
the u8 mask allows up to 7 copies).

Variants (same names in every table):
  v0-xdp-clone   microbenchmark/apps/xdp-clone: XDP_CLONE_TX(n), no policy,
                 no marking. n=0 is the plain XDP_TX reference row; n>0 is
                 what the SPIRIT logic costs on top of the bare clone.
  v1-tc          TC ingress + bpf_clone_redirect, DSCP per copy (SPIRIT)
  v2-xdp-clone   XDP_CLONE_TX(n), DSCP per copy
  v3-devmap      devmap + BPF_F_BROADCAST, rotating egress program per slot
"""

import os
import runpy
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
SPIRIT_DIR = os.path.dirname(HERE)
MICRO = os.path.join(SPIRIT_DIR, "..", "microbenchmark")
TREX_CLIENT = os.environ.get(
    "TREX_CLIENT", "/trex/v3.08/automation/trex_control_plane/interactive")

sys.path.insert(0, os.path.abspath(MICRO))
try:
    import trex.stl.api  # noqa: F401
except ImportError:
    sys.path.append(TREX_CLIENT)

import bench_common as bench  # noqa: E402

COPIES = [0, 1, 2, 3, 4]


def spirit_app(directory, binary, *flags):
    path = os.path.join(SPIRIT_DIR, "apps", directory, binary)
    return " ".join(["sudo", path, "$ETH", *flags])


def table(latency):
    """The four variants; @latency picks the builds that bounce the probe."""
    probe = ("--probe",) if latency else ()
    v0 = (bench.app("xdp-clone-tstamp", "xdp_clone") if latency
          else bench.app("xdp-clone", "xdp_clone"))
    return {
        "v0-xdp-clone": {"base_command": v0, "clones": COPIES},
        "v1-tc": {"base_command": spirit_app("tc-clone-dscp", "tc_clone_dscp", *probe),
                  "clones": COPIES},
        "v2-xdp-clone": {"base_command": spirit_app("xdp-clone-dscp", "xdp_clone_dscp", *probe),
                         "clones": COPIES},
        "v3-devmap": {"base_command": spirit_app("devmap-dscp", "devmap_dscp", *probe),
                      "clones": COPIES},
    }


SCRIPTS = {
    "size": "size-sweep.py",
    "lat": "lat.py",
    "ndr": "no-drop-throughput.py",
    "throughput": "throughput.py",
    "cycles": "cycles.py",
    "plot-size": "plot_size_sweep.py",
    "plot-cycles": "plot_cycles.py",
}


def main():
    if len(sys.argv) < 2 or sys.argv[1] not in SCRIPTS:
        sys.exit(__doc__ + f"\nsubcommands: {', '.join(SCRIPTS)}")
    sub, rest = sys.argv[1], sys.argv[2:]

    bench.RESULTS_DIR = os.path.join(HERE, "results")
    bench.THROUGHPUT_APPS = table(latency=False)
    bench.LATENCY_APPS = table(latency=True)
    cycles = table(latency=False)
    # tc's capacity is an order of magnitude below the XDP paths; same load
    # as microbenchmark's CYCLES_APPS gives tc-clone.
    cycles["v1-tc"]["load_fps"] = 600_000
    bench.CYCLES_APPS = cycles

    if sub == "size" and "--copies" not in rest:
        rest += ["--copies", ",".join(map(str, COPIES))]
    # microbenchmark's default sweep goes to 3512 B, which needs MTU 3498;
    # SPIRIT is <= 1514 B.
    if sub == "size" and "--sizes" not in rest:
        rest += ["--sizes", "64,1514"]

    script = os.path.join(MICRO, SCRIPTS[sub])
    sys.argv = [script, *rest]
    runpy.run_path(script, run_name="__main__")


if __name__ == "__main__":
    main()
