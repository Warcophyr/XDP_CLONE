#!/bin/bash
# 26-11-2026, after day26.sh: the 74 B first/last-copy points that rtpclock.py
# recvn dropped before its fix (it wanted 34 payload bytes, a 74 B frame has
# 32): N = 1 for every variant and N = 2 for fc. Same settings as day26's step 2.
set -u
cd "$(dirname "$0")"
R=results/day-2026-11-26
TREX_CMD='cd /scratch/TrexV3.8 && sudo ./t-rex-64 -i --no-watchdog --cfg cfg/cfg_mlx.yaml'
log() { echo "$(date +%T) $*" | tee -a "$R/day27.log"; }
clean() { grep -q "NIC restored" "$1" && ! grep -q "WITH PROBLEMS" "$1"; }
trex_up() { ssh grecale "ss -ltn | grep -q ':4501 '"; }
wait_load() {
    for _ in $(seq 90); do
        l=$(ssh grecale "awk '{print \$1}' /proc/loadavg")
        awk -v l="$l" 'BEGIN {exit !(l < 4)}' && return 0
        sleep 10
    done
    return 1
}
trex_start() {
    log "   starting TRex on grecale (tmux trex-restored)"
    ssh grecale "tmux kill-session -t trex-restored 2>/dev/null; tmux new-session -d -s trex-restored \"$TREX_CMD 2>&1 | tee /tmp/trex_restored.log; bash\""
    for _ in $(seq 60); do trex_up && break; sleep 2; done
    trex_up && log "   TRex up" || { log "   TRex did NOT come back"; exit 1; }
}
trex_stop() {
    log "   stopping TRex on grecale"
    ssh grecale 'for p in $(pgrep -f "^./_t-rex-64"); do sudo kill $p; done' || true
    sleep 10
    ssh grecale 'for p in $(pgrep -f "^./_t-rex-64"); do sudo kill -9 $p; done' || true
    sleep 5
    wait_load
}
log "0. waiting for day26.sh"
while pgrep -f '^/bin/bash ./day26\.sh' >/dev/null; do sleep 30; done
grep -q "day26 done" "$R/day26.log" || { log "day26 did not finish cleanly: not starting"; exit 1; }
log "1. the missing 74 B first/last-copy points (TRex off)"
trex_stop
FWDLAT_VARIANTS="fc fc-gather fc-inline fc-bcast tc" FWDLAT_FANOUTS="1 2" FWDLAT_SIZES="74" \
    python3 ../scallop/scripts/fwdlat_e2e.py "$R/rep-fwdlat-e2e-n-74fix" 1000 10 > "$R/rep-fwdlat-e2e-n-74fix.log" 2>&1
log "   exit $?"
clean "$R/rep-fwdlat-e2e-n-74fix.log" || log "fwdlat_e2e left the NIC unrestored"
trex_start
log "day27 done"
