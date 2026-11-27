#!/usr/bin/env python3
"""The microbenchmark's latency test with the probe cloned too: core-sweep.py
from the conext worktree, latency only, its profile swapped for
profiles/multicore-lat-cloned.py (the probe on the cloned port). Everything else
is the core sweep's: the -tstamp applications, 500 000 frames/s of load per
core, a 1 kpps probe, three 4 s windows, the histogram read as it reads it.

    ETH=... BENCH_GATHER=1 BENCH_GATHER_KO=<ko> python3 clonedlat.py --cores 1 \\
        --copies 0,1,2,3,4,8,16 --sizes 64,1400 --out-suffix _clonedprobe

Copies 0 (one frame per probe), 2 and 3 are there for the README's step: if
the histogram jumps between 2 and 3 copies by the same amount for every
application, that is TRex absorbing the burst, not the datapath.
"""
import importlib.util
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
MB = os.path.expanduser("~/XDP_CLONE-conext/microbenchmark")
sys.path.insert(0, MB)
os.chdir(MB)
spec = importlib.util.spec_from_file_location("core_sweep", os.path.join(MB, "core-sweep.py"))
cs = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cs)
cs.LAT_PROFILE = os.path.join(HERE, "profiles", "multicore-lat-cloned.py")
sys.argv = [sys.argv[0], "--no-ndr"] + sys.argv[1:]
cs.main()
