#!/bin/bash
# 26-11-2026: Scallop, what the paper plots per meeting.
#   1. meetbench.py: how many meetings one core carries, P = 2..66 participants,
#      every participant sending 290 packets/s; the SFU in four builds and
#      mediasoup; CPU against meetings hosted (TRex on);
#   2. TRex off: the last receiver's latency against N, end to end
#      (scallop/scripts/fwdlat_e2e.py with FWDLAT_FANOUTS), moderation as found
#      and off; TRex on again.
set -u
cd "$(dirname "$0")"
REPB=$(pwd)
R=results/day-2026-11-26
mkdir -p "$R"
TREX_CMD='cd /scratch/TrexV3.8 && sudo ./t-rex-64 -i --no-watchdog --cfg cfg/cfg_mlx.yaml'
log() { echo "$(date +%T) $*" | tee -a "$R/day21.log"; }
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

log "1. meetings per core (meetbench.py)"
python3 meetbench.py --out "$R/meet" > "$R/meet.log" 2>&1
log "   exit $?"
clean "$R/meet.log" || { log "meetbench left the NIC unrestored: stopping"; exit 1; }

log "2. last receiver's latency against N (TRex off)"
trex_stop
FWDLAT_VARIANTS="sfu-hi sfu-hi-gather sfu-hi-inline sfu-hi-bcast ms" \
FWDLAT_FANOUTS="1 2 4 8 16 32 64" \
    python3 ../scallop/scripts/fwdlat_e2e.py "$R/sfu-fwdlat-e2e-n" 300 20 > "$R/sfu-fwdlat-e2e-n.log" 2>&1
log "   exit $?"
clean "$R/sfu-fwdlat-e2e-n.log" || log "fwdlat_e2e left the NIC unrestored"
trex_start
log "day21 done"
