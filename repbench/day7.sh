#!/usr/bin/env bash
# 25-11-2026, replacing day6.sh, whose Onyx smoke refused to start: grecale's
# load was 13.9 right after the Flexicast sweep's 64 receivers, and day6 did not
# wait for it to fall as day4 did. Flexicast is done and TRex is up again, so:
#
#   1. Scallop, N = 16 32 64 (the rest of the sweep the memory guard stopped);
#   2. TRex stopped, grecale's load below 4, then the Onyx smoke: every variant
#      at N = 2 and 10, 50 000/s, 3 s. All 12 rows ok -> onyx/READY and the
#      Onyx sweep; otherwise the sweep is skipped and left to a look by hand;
#   3. TRex started again;
#   4. repbench: NDR and latency of xdp-gather, xdp-bcast, xdp, xdp-inline;
#   5. latcpu: pass 3 for the new modes that got an NDR;
#   6. the rest of pass 3 (base/tc/xdp, 1300 B).
#
# Only waits and launches: each Python process restores the NIC on exit,
# SIGINT/SIGTERM included, and onyx/scripts/sweep.sh does the same on EXIT.
set -u
cd "$(dirname "$0")"
R=results/day-2026-11-25
ONYX=$(cd ../onyx && pwd)
TREX_CMD='cd /scratch/TrexV3.8 && sudo ./t-rex-64 -i --no-watchdog --cfg cfg/cfg_mlx.yaml'
log() { echo "$(date +%T) $*" | tee -a "$R/day7.log"; }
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

log "0. TRex"
if trex_up; then log "   TRex already up"; sleep 20; else trex_start; fi

log "1. Scallop, N = 16 32 64 (the rest of the sweep)"
python3 sfubench.py --fanouts 16 32 64 --variants fc fc-gather fc-bcast sfu-hi sfu-hi-gather \
    sfu-hi-bcast sfu-ra sfu-ra-gather sfu-ra-bcast --out "$R/sfu-part2" > "$R/sfu-part2.log" 2>&1
log "   exit $?"
clean "$R/sfu-part2.log" || { log "sfubench left the NIC unrestored: stopping"; exit 1; }

log "2. Onyx"
trex_stop
if wait_load; then
    S=$ONYX/results/onyx-smoke-$(date +%F)
    rm -rf "$S"
    "$ONYX/scripts/sweep.sh" -n "2 10" -r 50000 -k 1 -s 3 -o "$S" > "$R/onyx-smoke.log" 2>&1
    log "   smoke exit $?"
    rows=$(awk -F, 'NR > 1' "$S/runs.csv" 2>/dev/null | wc -l)
    bad=$(awk -F, 'NR > 1 && $6 != 1 {print $1 "/" $2 ":" $7}' "$S/runs.csv" 2>/dev/null | tr '\n' ' ')
    if [ "$rows" = 12 ] && [ -z "$bad" ]; then
        touch "$ONYX/READY"; log "   smoke: all 12 rows ok, onyx/READY written"
        wait_load
        "$ONYX/scripts/sweep.sh" -o "$ONYX/results/onyx-sweep-$(date +%F)" > "$R/onyx.log" 2>&1
        log "   sweep exit $?"
    else
        log "   smoke: $rows rows, not ok: ${bad:-none}; sweep skipped, left to a look by hand"
    fi
else
    log "   Onyx skipped: grecale busy"
fi

log "3. TRex"
trex_start

log "4. repbench modes"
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
log "day7 done"
