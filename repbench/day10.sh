#!/usr/bin/env bash
# 25-11-2026, replacing day9.sh (which replaced day8.sh) after the first Onyx smoke: their proxy pinned to
# two cores (and the root to one) lost 2 % of the messages before the socket
# with 1 ms of median latency -- some of their threads never sleep. run.sh and
# remote.sh now give both eight cores. TRex is already stopped (day8 did it).
#
#   0. wait for the first smoke (onyx-smoke-2026-11-25) to end; it stays as the
#      record of the two-core runs;
#   1. Onyx: the smoke again (onyx-smoke-2026-11-25b), every variant at N = 2
#      and 10. It checks the setup, not the baselines: a row passes when it is
#      ok, or when it is socket or iouring and its only failure is a loss
#      ('delivery' -- their proxy's own, RcvbufErrors on maestrale). Then
#      onyx/READY and the Onyx sweep;
#   2. TRex started again;
#   3. microbenchmark core sweep (1, 4, 16 cores; gather and BPF_F_BROADCAST);
#   4. last, the Flexicast replicator: repbench modes, latcpu modes, pass 3.
set -u
cd "$(dirname "$0")"
REPB=$(pwd)
R=results/day-2026-11-25
ONYX=$(cd ../onyx && pwd)
ETH=enp52s0f1np1
MB=$HOME/XDP_CLONE-conext/microbenchmark
KO2=/home/marco/conext/XDP_CLONE/mellanox-clone-xdp/mellanox-out-of-tree-clone/mlx5/core/mlx5_core.ko
TREX_CMD='cd /scratch/TrexV3.8 && sudo ./t-rex-64 -i --no-watchdog --cfg cfg/cfg_mlx.yaml'
log() { echo "$(date +%T) $*" | tee -a "$R/day10.log"; }
clean() { grep -q "NIC restored" "$1" && ! grep -q "WITH PROBLEMS" "$1"; }
trex_up() { ssh grecale "ss -ltn | grep -q ':4501 '"; }
trex_start() {
    log "   starting TRex on grecale (tmux trex-restored)"
    ssh grecale "tmux kill-session -t trex-restored 2>/dev/null; tmux new-session -d -s trex-restored \"$TREX_CMD 2>&1 | tee /tmp/trex_restored.log; bash\""
    for _ in $(seq 60); do trex_up && break; sleep 2; done
    if ! trex_up; then log "   TRex did NOT come back: stopping"; exit 1; fi
    log "   TRex up"
    sleep 20
}
wait_load() {  # grecale's 1-minute load below 4, for up to 15 minutes
    for _ in $(seq 90); do
        l=$(ssh grecale "awk '{print \$1}' /proc/loadavg")
        awk -v l="$l" 'BEGIN {exit !(l < 4)}' && return 0
        sleep 10
    done
    log "   grecale load still $l after 15 minutes"
    return 1
}
trex_stop() {
    log "   stopping TRex on grecale"
    ssh grecale 'for p in $(pgrep -f "^./_t-rex-64"); do sudo kill $p; done' || true
    sleep 10
    wait_load
}
nic_snap() {  # $1 = file
    sudo python3 -c "import json, sys; sys.path.insert(0, '$REPB'); import nicstate; \
json.dump({'snap': nicstate.snapshot('$ETH'), 'added': []}, open('$1', 'w'), indent=1)"
}
nic_restore() {  # $1 = file
    sudo python3 -c "import json, sys; sys.path.insert(0, '$REPB'); import nicstate; \
s = json.load(open('$1')); p = nicstate.restore('$ETH', s['snap'], s['added']); \
print('NIC restored' + ('' if not p else ' WITH PROBLEMS: ' + '; '.join(p)))"
    sudo rm -rf "$REPB/__pycache__"
}

while pgrep -f "^bash [^ ]*onyx/scripts/sweep\.sh" >/dev/null; do sleep 15; done
log "0. first Onyx smoke (two cores) done"

log "1. Onyx, eight cores for their proxy and the root"
if wait_load; then
    S=$ONYX/results/onyx-smoke-$(date +%F)b
    rm -rf "$S"
    "$ONYX/scripts/sweep.sh" -n "2 10" -r 50000 -k 1 -s 3 -o "$S" > "$R/onyx-smoke-b.log" 2>&1
    log "   smoke exit $?"
    rows=$(awk -F, 'NR > 1' "$S/runs.csv" 2>/dev/null | wc -l)
    bad=$(awk -F, 'NR > 1 && $6 != 1 && !($1 ~ /^(socket|iouring)$/ && $7 == "delivery") {print $1 "/" $2 ":" $7}' \
          "$S/runs.csv" 2>/dev/null | tr '\n' ' ')
    lossy=$(awk -F, 'NR > 1 && $6 != 1 && $7 == "delivery" {print $1 "/" $2}' "$S/runs.csv" 2>/dev/null | tr '\n' ' ')
    if [ "$rows" = 12 ] && [ -z "$bad" ]; then
        touch "$ONYX/READY"; log "   smoke: 12 rows, setup ok${lossy:+ (their proxy lost messages: $lossy)}; onyx/READY written"
        wait_load
        "$ONYX/scripts/sweep.sh" -o "$ONYX/results/onyx-sweep-$(date +%F)" > "$R/onyx.log" 2>&1
        log "   sweep exit $?"
    else
        log "   smoke: $rows rows, not ok: ${bad:-none}; sweep skipped, left to a look by hand"
    fi
else
    log "   Onyx skipped: grecale busy"
fi

log "2. TRex"
trex_start

log "3. microbenchmark core sweep (1, 4, 16 cores; gather and BPF_F_BROADCAST included)"
nic_snap "$R/nic-before-coresweep.json"
( cd "$MB" && ETH=$ETH BENCH_GATHER=1 BENCH_GATHER_KO=$KO2 python3 core-sweep.py \
    --apps xdp-clone,gather-xdp-clone,xdp-bpf-f-broadcast,inline-xdp-clone,tc-clone \
    --cores 1,4,16 --sizes 64,1400 --copies 1,4,16 --out-suffix _vp-2026-11-25 ) \
    > "$R/coresweep.log" 2>&1
log "   exit $?"
nic_restore "$R/nic-before-coresweep.json" 2>&1 | tee -a "$R/coresweep.log" | sed 's/^/   /' | tee -a "$R/day10.log"
clean "$R/coresweep.log" || { log "the NIC is not back after the core sweep: stopping"; exit 1; }

log "4. Flexicast replicator, last: repbench modes"
python3 repbench.py --variants xdp-gather xdp-bcast xdp xdp-inline --out "$R/modes" \
    > "$R/modes.log" 2>&1
log "   exit $?"
clean "$R/modes.log" || { log "repbench left the NIC unrestored: stopping"; exit 1; }

vars=$(awk -F, 'NR > 1 && $3 ~ /^xdp-(gather|bcast|inline)$/ {print $3}' "$R/modes/summary.csv" \
       2>/dev/null | sort -u | tr '\n' ' ')
if [ -n "$vars" ]; then
    log "5. latcpu modes: $vars"
    python3 latcpu.py --ndr-from "$R/modes" --variants $vars \
        --out "$R/pass3-modes" > "$R/pass3-modes.log" 2>&1
    log "   exit $?"
    clean "$R/pass3-modes.log" || { log "latcpu left the NIC unrestored: stopping"; exit 1; }
else
    log "5. skipped: no NDR for the new modes"
fi

log "6. the rest of pass 3"
P=$R/pass3
cp "$P/windows.csv" "$P/windows-before-resume.csv"
cp "$P/meta.json" "$P/meta-part1.json"
awk -F, 'NR == 1 || !($1 == 1300 && $2 == 1 && $3 == "xdp")' "$P/windows-before-resume.csv" > "$P/windows.csv"
python3 latcpu.py --ndr-from results/night-2026-11-24/pass1 --out "$P" --frames 1300 \
    --fanouts 1 --variants xdp >> "$R/pass3-resume.log" 2>&1
python3 latcpu.py --ndr-from results/night-2026-11-24/pass1 --out "$P" --frames 1300 \
    --fanouts 2 4 8 16 32 64 >> "$R/pass3-resume.log" 2>&1
log "   exit $?"
log "day10 done"
