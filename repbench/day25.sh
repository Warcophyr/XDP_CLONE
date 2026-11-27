#!/bin/bash
# 26-11-2026, after day24.sh: the first and the last copy's latency, measured
# outside TRex. TRex puts every copy of a cloned probe in one histogram and,
# getting a burst of copies + 1 frames, adds a step of its own (microbenchmark
# README); here every copy has its own socket on grecale and its kernel receive
# timestamp (scallop/test/rtpclock.py recvn), so each packet gives its first and
# its last copy. The Flexicast replicator in the microbenchmark's five modes:
# fc (a page per copy), fc-gather, fc-inline, fc-bcast (BPF_F_BROADCAST), tc.
# N receivers = copies + 1: 1, 2, 3, 5, 9, 17 (copies 0..16 as in the
# microbenchmark) and 65; frames of 74 B (the least that holds the timestamp)
# and 1400 B; 1000 packets/s for 10 s; maestrale's moderation as found and off.
# No load beside it: TRex must be off for the namespaces on grecale's port.
set -u
cd "$(dirname "$0")"
R=results/day-2026-11-26
TREX_CMD='cd /scratch/TrexV3.8 && sudo ./t-rex-64 -i --no-watchdog --cfg cfg/cfg_mlx.yaml'
log() { echo "$(date +%T) $*" | tee -a "$R/day25.log"; }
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

log "0. waiting for day24.sh"
while pgrep -f '^/bin/bash ./day24\.sh' >/dev/null; do sleep 30; done
grep -q "day24 done" "$R/day24.log" || { log "day24 did not finish cleanly: not starting"; exit 1; }

log "1. replicator, first and last copy end to end (TRex off)"
trex_stop
FWDLAT_VARIANTS="fc fc-gather fc-inline fc-bcast tc" \
FWDLAT_FANOUTS="1 2 3 5 9 17 65" \
FWDLAT_SIZES="74 1400" \
    python3 ../scallop/scripts/fwdlat_e2e.py "$R/rep-fwdlat-e2e-n" 1000 10 > "$R/rep-fwdlat-e2e-n.log" 2>&1
log "   exit $?"
clean "$R/rep-fwdlat-e2e-n.log" || log "fwdlat_e2e left the NIC unrestored"
trex_start
log "day25 done"
