#!/bin/bash
# 26-11-2026, after day22.sh (stopped once its uncloned control at copies 0, 2, 3
# was running; that core-sweep.py is left to finish and its NIC put back here).
# The probe latency at one core, moderation as found, jumped between ~20 and
# ~50 us from point to point whatever the copies: with XDP the adaptive
# moderation never sees a packet and stays where the previous run left it. So:
#   1. maestrale's moderation off (latcpu.py's setting), saved first;
#   2. the probe cloned, copies 0..16, 64 and 1400 B;
#   3. the probe uncloned, the same points;
#   4. moderation back as it was;
#   5. Scallop resumed: meetbench.py from P=5 (meet-part2/), then the last
#      receiver's latency against N with TRex off.
set -u
cd "$(dirname "$0")"
REPB=$(pwd)
R=results/day-2026-11-26
ETH=enp52s0f1np1
MB=$HOME/XDP_CLONE-conext/microbenchmark
KO2=/home/marco/conext/XDP_CLONE/mellanox-clone-xdp/mellanox-out-of-tree-clone/mlx5/core/mlx5_core.ko
TREX_CMD='cd /scratch/TrexV3.8 && sudo ./t-rex-64 -i --no-watchdog --cfg cfg/cfg_mlx.yaml'
APPS=xdp-clone,gather-xdp-clone,inline-xdp-clone,xdp-bpf-f-broadcast,tc-clone
COAL="$R/clonedlat/coalesce-before.json"
log() { echo "$(date +%T) $*" | tee -a "$R/day23.log"; }
clean() { grep -q "NIC restored" "$1" && ! grep -q "WITH PROBLEMS" "$1"; }
trex_up() { ssh grecale "ss -ltn | grep -q ':4501 '"; }
wait_load() {
    for _ in $(seq 90); do
        l=$(ssh grecale "awk '{print \$1}' /proc/loadavg")
        awk -v l="$l" 'BEGIN {exit !(l < 4)}' && return 0
        sleep 10
    done
    log "   grecale load still $l after 15 minutes"
    return 1
}
trex_start() {
    log "   starting TRex on grecale (tmux trex-restored)"
    ssh grecale "tmux kill-session -t trex-restored 2>/dev/null; tmux new-session -d -s trex-restored \"$TREX_CMD 2>&1 | tee /tmp/trex_restored.log; bash\""
    for _ in $(seq 60); do trex_up && break; sleep 2; done
    if ! trex_up; then log "   TRex did NOT come back: stopping"; exit 1; fi
    log "   TRex up"
    sleep 20
}
trex_stop() {
    log "   stopping TRex on grecale"
    ssh grecale 'for p in $(pgrep -f "^./_t-rex-64"); do sudo kill $p; done' || true
    sleep 10
    ssh grecale 'for p in $(pgrep -f "^./_t-rex-64"); do sudo kill -9 $p; done' || true
    sleep 5
    wait_load
}
nic_snap() {
    sudo python3 -c "import json, sys; sys.path.insert(0, '$REPB'); import nicstate; \
json.dump({'snap': nicstate.snapshot('$ETH'), 'added': []}, open('$1', 'w'), indent=1)"
}
nic_restore() {
    sudo python3 -c "import json, sys; sys.path.insert(0, '$REPB'); import nicstate; \
s = json.load(open('$1')); p = nicstate.restore('$ETH', s['snap'], s['added']); \
print('NIC restored' + ('' if not p else ' WITH PROBLEMS: ' + '; '.join(p)))"
    sudo rm -rf "$REPB/__pycache__"
}
coal_restore() {
    [ -f "$COAL" ] || return 0
    python3 -c "import json, latcpu; latcpu.coalesce_apply('default', json.load(open('$COAL')))" 2>/dev/null
    log "   moderation restored: $(ethtool -c $ETH | grep -E 'Adaptive|^rx-usecs|^rx-frames' | tr '\n' ' ')"
}
sweep() {  # $1 = log, rest = command
    local lg=$1; shift
    nic_snap "$R/clonedlat/nic-before.json"
    ( ETH=$ETH BENCH_GATHER=1 BENCH_GATHER_KO=$KO2 "$@" ) >> "$lg" 2>&1
    log "   exit $?"
    nic_restore "$R/clonedlat/nic-before.json" 2>&1 | tee -a "$lg" | sed 's/^/   /' | tee -a "$R/day23.log"
    clean "$lg" || { log "the NIC is not back: stopping"; exit 1; }
}
copy_csv() {
    cp "$MB/results/gather/core_sweep_summary$1.csv" "$R/clonedlat/" 2>/dev/null || log "   $1: CSV not found"
}

log "0. waiting for day22's uncloned control (core-sweep.py) to end"
while pgrep -f "^python3 core-sweep\.py" >/dev/null; do sleep 15; done
nic_restore "$R/clonedlat/nic-before.json" 2>&1 | tee -a "$R/clonedlat/uncloned.log" | sed 's/^/   /' | tee -a "$R/day23.log"
clean "$R/clonedlat/uncloned.log" || { log "the NIC is not back after the control: stopping"; exit 1; }
copy_csv _vp-2026-11-26-uncloned023

trap coal_restore EXIT
trap "exit 1" TERM INT
log "1. moderation off"
python3 -c "import json, latcpu; json.dump(latcpu.coalesce_snapshot(), open('$COAL', 'w'), indent=1)" 2>/dev/null
python3 -c "import json, latcpu; latcpu.coalesce_apply('off', json.load(open('$COAL')))" 2>/dev/null
log "   $(ethtool -c $ETH | grep -E 'Adaptive|^rx-usecs|^rx-frames' | tr '\n' ' ')"

trex_up || trex_start
log "2. latency, probe cloned, moderation off"
sweep "$R/clonedlat/cloned-modoff.log" python3 "$REPB/clonedlat.py" --apps $APPS --cores 1 \
    --sizes 64,1400 --copies 0,1,2,3,4,8,16 --flows 1000 --out-suffix _vp-2026-11-26-clonedprobe-modoff
copy_csv _vp-2026-11-26-clonedprobe-modoff

log "3. latency, probe uncloned, moderation off"
sweep "$R/clonedlat/uncloned-modoff.log" bash -c "cd $MB && python3 core-sweep.py --no-ndr --apps $APPS \
    --cores 1 --sizes 64,1400 --copies 0,1,2,3,4,8,16 --flows 1000 --out-suffix _vp-2026-11-26-uncloned-modoff"
copy_csv _vp-2026-11-26-uncloned-modoff

log "4. moderation back"
coal_restore
trap - EXIT

log "5. Scallop resumed: meetings per core from P=5"
trex_up || trex_start
python3 meetbench.py --participants 5 10 20 30 40 66 --out "$R/meet-part2" > "$R/meet-part2.log" 2>&1
log "   exit $?"
clean "$R/meet-part2.log" || { log "meetbench left the NIC unrestored: stopping"; exit 1; }

log "6. last receiver's latency against N (TRex off)"
trex_stop
FWDLAT_VARIANTS="sfu-hi sfu-hi-gather sfu-hi-inline sfu-hi-bcast ms" \
FWDLAT_FANOUTS="1 2 4 8 16 32 64" \
    python3 ../scallop/scripts/fwdlat_e2e.py "$R/sfu-fwdlat-e2e-n" 300 20 > "$R/sfu-fwdlat-e2e-n.log" 2>&1
log "   exit $?"
clean "$R/sfu-fwdlat-e2e-n.log" || log "fwdlat_e2e left the NIC unrestored"
trex_start
log "day23 done"
