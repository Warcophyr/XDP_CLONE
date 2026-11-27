#!/bin/bash
# 26-11-2026, after day27.sh: the meeting points day26 lost at the calibration.
#   - mediasoup at P = 30, 40, 66: 10 kpps in is 290-640 kframes/s out, past
#     what it forwards on its core, so the fan-out check failed on loss; the
#     calibration now runs at the search's starting rate (meetbench.py).
#   - gather at P = 66: 65.013 frames per packet against 65 (0.02 % more); once
#     more, to see whether it repeats.
set -u
cd "$(dirname "$0")"
R=results/day-2026-11-26
TREX_CMD='cd /scratch/TrexV3.8 && sudo ./t-rex-64 -i --no-watchdog --cfg cfg/cfg_mlx.yaml'
log() { echo "$(date +%T) $*" | tee -a "$R/day28.log"; }
clean() { grep -q "NIC restored" "$1" && ! grep -q "WITH PROBLEMS" "$1"; }
trex_up() { ssh grecale "ss -ltn | grep -q ':4501 '"; }
trex_start() {
    log "   starting TRex on grecale (tmux trex-restored)"
    ssh grecale "tmux kill-session -t trex-restored 2>/dev/null; tmux new-session -d -s trex-restored \"$TREX_CMD 2>&1 | tee /tmp/trex_restored.log; bash\""
    for _ in $(seq 60); do trex_up && break; sleep 2; done
    trex_up && log "   TRex up" || { log "   TRex did NOT come back"; exit 1; }
    sleep 20
}
log "0. waiting for day27.sh"
while pgrep -f '^/bin/bash ./day27\.sh' >/dev/null; do sleep 30; done
grep -q "day27 done" "$R/day27.log" || { log "day27 did not finish cleanly: not starting"; exit 1; }
trex_up || trex_start
log "1. mediasoup, P = 30 40 66"
python3 meetbench.py --participants 30 40 66 --variants ms --out "$R/meet-part3-ms" > "$R/meet-part3-ms.log" 2>&1
log "   exit $?"
clean "$R/meet-part3-ms.log" || { log "meetbench left the NIC unrestored: stopping"; exit 1; }
log "2. gather, P = 66"
python3 meetbench.py --participants 66 --variants sfu-hi-gather --out "$R/meet-part3-gather" > "$R/meet-part3-gather.log" 2>&1
log "   exit $?"
clean "$R/meet-part3-gather.log" || log "meetbench left the NIC unrestored"
log "day28 done"
