#!/usr/bin/env bash
# 25-11-2026, after day10.sh and day11.sh: Onyx is done; the core sweep crashed
# TRex at its first 1400 B probe (mbuf_2048 exhausted, 0 of 49144 free, abort)
# and again at 256 B. The profile loads one stream per flow, 10 000 of them,
# and above 128 B the pools do not hold that many; with 1000 flows -- still
# plenty to spread RSS over 16 queues -- a 1400 B point ran to the end
# (coresweep-flowtest.log). So:
#
#   1. TRex started (cfg/cfg_mlx.yaml as always);
#   2. microbenchmark core sweep at 64 and 1400 B with --flows 1000 (the
#      colleague's 24-11 sweep used 10 000: say so next to any comparison with
#      it), into core_sweep_summary_vp-2026-11-25-f1000.csv. If TRex dies,
#      it is started again and the sweep resumes from the points on file, up
#      to 3 times -- what the colleague's core_sweep_resume*.log did by hand;
#   3. last, the Flexicast replicator: repbench modes, latcpu modes, pass 3.
set -u
cd "$(dirname "$0")"
REPB=$(pwd)
R=results/day-2026-11-25
ONYX=$(cd ../onyx && pwd)
ETH=enp52s0f1np1
MB=$HOME/XDP_CLONE-conext/microbenchmark
KO2=/home/marco/conext/XDP_CLONE/mellanox-clone-xdp/mellanox-out-of-tree-clone/mlx5/core/mlx5_core.ko
TREX_CMD='cd /scratch/TrexV3.8 && sudo ./t-rex-64 -i --no-watchdog --cfg cfg/cfg_mlx.yaml'
log() { echo "$(date +%T) $*" | tee -a "$R/day12.log"; }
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

log "1. TRex"
if trex_up; then log "   TRex already up"; else trex_start; fi

log "2. microbenchmark core sweep (1, 4, 16 cores; 64 and 1400 B; 1000 flows; gather and BPF_F_BROADCAST)"
nic_snap "$R/nic-before-coresweep3.json"
for attempt in 1 2 3; do
    ( cd "$MB" && ETH=$ETH BENCH_GATHER=1 BENCH_GATHER_KO=$KO2 python3 core-sweep.py \
        --apps xdp-clone,gather-xdp-clone,xdp-bpf-f-broadcast,inline-xdp-clone,tc-clone \
        --cores 1,4,16 --sizes 64,1400 --copies 1,4,16 --flows 1000 --out-suffix _vp-2026-11-25-f1000 ) \
        >> "$R/coresweep3.log" 2>&1
    rc=$?
    log "   attempt $attempt exit $rc"
    [ $rc = 0 ] && break
    trex_up && break    # failed with TRex alive: not a TRex crash, do not loop
    log "   TRex is down: restarting it and resuming"
    trex_start
done
nic_restore "$R/nic-before-coresweep3.json" 2>&1 | tee -a "$R/coresweep3.log" | sed 's/^/   /' | tee -a "$R/day12.log"
clean "$R/coresweep3.log" || { log "the NIC is not back after the core sweep: stopping"; exit 1; }
trex_up || trex_start

log "3. Flexicast replicator, last: repbench modes"
python3 repbench.py --variants xdp-gather xdp-bcast xdp xdp-inline --out "$R/modes" \
    > "$R/modes.log" 2>&1
log "   exit $?"
clean "$R/modes.log" || { log "repbench left the NIC unrestored: stopping"; exit 1; }

vars=$(awk -F, 'NR > 1 && $3 ~ /^xdp-(gather|bcast|inline)$/ {print $3}' "$R/modes/summary.csv" \
       2>/dev/null | sort -u | tr '\n' ' ')
if [ -n "$vars" ]; then
    log "4. latcpu modes: $vars"
    python3 latcpu.py --ndr-from "$R/modes" --variants $vars \
        --out "$R/pass3-modes" > "$R/pass3-modes.log" 2>&1
    log "   exit $?"
    clean "$R/pass3-modes.log" || { log "latcpu left the NIC unrestored: stopping"; exit 1; }
else
    log "4. skipped: no NDR for the new modes"
fi

log "5. the rest of pass 3"
P=$R/pass3
cp "$P/windows.csv" "$P/windows-before-resume.csv"
cp "$P/meta.json" "$P/meta-part1.json"
awk -F, 'NR == 1 || !($1 == 1300 && $2 == 1 && $3 == "xdp")' "$P/windows-before-resume.csv" > "$P/windows.csv"
python3 latcpu.py --ndr-from results/night-2026-11-24/pass1 --out "$P" --frames 1300 \
    --fanouts 1 --variants xdp >> "$R/pass3-resume.log" 2>&1
python3 latcpu.py --ndr-from results/night-2026-11-24/pass1 --out "$P" --frames 1300 \
    --fanouts 2 4 8 16 32 64 >> "$R/pass3-resume.log" 2>&1
log "   exit $?"
log "day12 done"
