#!/usr/bin/env bash
# 25-11-2026, replacing day5.sh: Onyx goes after the rest of the Scallop sweep,
# as asked, at the cost of one more TRex stop and start.
#
#   1. wait for the Flexicast sweep in the new modes to end, and its report;
#   2. Onyx smoke, while grecale's port is still free of TRex: every variant at
#      N = 2 and 10 (10 splits the receivers over two processes), 50 000/s,
#      3 s. If every row is ok, onyx/READY is written; otherwise it is left for
#      a look by hand;
#   3. start TRex on grecale;
#   4. Scallop, N = 16 32 64 (the rest of the sweep the memory guard stopped);
#   5. Onyx sweep if onyx/READY exists: TRex stopped, the sweep, TRex started;
#   6. repbench: NDR and latency of xdp-gather, xdp-bcast, xdp, xdp-inline;
#   7. latcpu: pass 3 for the new modes that got an NDR;
#   8. the rest of pass 3 (base/tc/xdp, 1300 B).
#
# Only waits and launches: each Python process restores the NIC on exit,
# SIGINT/SIGTERM included, and onyx/scripts/sweep.sh does the same on EXIT.
set -u
cd "$(dirname "$0")"
R=results/day-2026-11-25
FC=$(cd ../flexicast && pwd)
ONYX=$(cd ../onyx && pwd)
TREX_CMD='cd /scratch/TrexV3.8 && sudo ./t-rex-64 -i --no-watchdog --cfg cfg/cfg_mlx.yaml'
log() { echo "$(date +%T) $*" | tee -a "$R/day6.log"; }
clean() { grep -q "NIC restored" "$1" && ! grep -q "WITH PROBLEMS" "$1"; }
trex_start() {
    log "   starting TRex on grecale (tmux trex-restored)"
    ssh grecale "tmux kill-session -t trex-restored 2>/dev/null; tmux new-session -d -s trex-restored \"$TREX_CMD 2>&1 | tee /tmp/trex_restored.log; bash\""
    for _ in $(seq 60); do ssh grecale "ss -ltn | grep -q ':4501 '" && break; sleep 2; done
    if ! ssh grecale "ss -ltn | grep -q ':4501 '"; then log "   TRex did NOT come back: stopping"; exit 1; fi
    log "   TRex up"
    sleep 20
}
trex_stop() {
    log "   stopping TRex on grecale"
    ssh grecale 'for p in $(pgrep -f "^./_t-rex-64"); do sudo kill $p; done' || true
    sleep 10
    for _ in $(seq 60); do
        l=$(ssh grecale "awk '{print \$1}' /proc/loadavg")
        awk -v l="$l" 'BEGIN {exit !(l < 4)}' && break
        sleep 10
    done
}

while pgrep -f "^bash [^ ]*flexicast/scripts/sweep\.sh" >/dev/null; do sleep 30; done
log "1. Flexicast end to end (new modes) done"
python3 -I "$FC/scripts/report.py" "$FC/results/e2e-sweep-2026-11-25-modes" > /dev/null 2>&1

log "2. Onyx smoke"
S=$ONYX/results/onyx-smoke-$(date +%F)
"$ONYX/scripts/sweep.sh" -n "2 10" -r 50000 -k 1 -s 3 -o "$S" > "$R/onyx-smoke.log" 2>&1
log "   exit $?"
rows=$(awk -F, 'NR > 1' "$S/runs.csv" 2>/dev/null | wc -l)
bad=$(awk -F, 'NR > 1 && $6 != 1 {print $1 "/" $2 ":" $7}' "$S/runs.csv" 2>/dev/null | tr '\n' ' ')
if [ "$rows" = 12 ] && [ -z "$bad" ]; then
    touch "$ONYX/READY"; log "   all 12 rows ok: onyx/READY written"
else
    log "   $rows rows, not ok: ${bad:-none}; onyx/READY left to a look by hand"
fi

log "3. TRex"
trex_start

log "4. Scallop, N = 16 32 64 (the rest of the sweep)"
python3 sfubench.py --fanouts 16 32 64 --variants fc fc-gather fc-bcast sfu-hi sfu-hi-gather \
    sfu-hi-bcast sfu-ra sfu-ra-gather sfu-ra-bcast --out "$R/sfu-part2" > "$R/sfu-part2.log" 2>&1
log "   exit $?"
clean "$R/sfu-part2.log" || { log "sfubench left the NIC unrestored: stopping"; exit 1; }

if [ -f "$ONYX/READY" ]; then
    log "5. Onyx sweep"
    trex_stop
    "$ONYX/scripts/sweep.sh" -o "$ONYX/results/onyx-sweep-$(date +%F)" > "$R/onyx.log" 2>&1
    log "   exit $?"
    trex_start
else
    log "5. Onyx skipped: onyx/READY missing"
fi

log "6. repbench modes"
python3 repbench.py --variants xdp-gather xdp-bcast xdp xdp-inline --out "$R/modes" \
    > "$R/modes.log" 2>&1
log "   exit $?"
clean "$R/modes.log" || { log "repbench left the NIC unrestored: stopping"; exit 1; }

vars=$(awk -F, 'NR > 1 && $3 ~ /^xdp-(gather|bcast|inline)$/ {print $3}' "$R/modes/summary.csv" \
       2>/dev/null | sort -u | tr '\n' ' ')
if [ -n "$vars" ]; then
    log "7. latcpu modes: $vars"
    python3 latcpu.py --ndr-from "$R/modes" --variants $vars \
        --out "$R/pass3-modes" > "$R/pass3-modes.log" 2>&1
    log "   exit $?"
    clean "$R/pass3-modes.log" || { log "latcpu left the NIC unrestored: stopping"; exit 1; }
else
    log "7. skipped: no NDR for the new modes"
fi

log "8. the rest of pass 3"
P=$R/pass3
cp "$P/windows.csv" "$P/windows-before-resume.csv"
cp "$P/meta.json" "$P/meta-part1.json"
awk -F, 'NR == 1 || !($1 == 1300 && $2 == 1 && $3 == "xdp")' "$P/windows-before-resume.csv" > "$P/windows.csv"
python3 latcpu.py --ndr-from results/night-2026-11-24/pass1 --out "$P" --frames 1300 \
    --fanouts 1 --variants xdp >> "$R/pass3-resume.log" 2>&1
python3 latcpu.py --ndr-from results/night-2026-11-24/pass1 --out "$P" --frames 1300 \
    --fanouts 2 4 8 16 32 64 >> "$R/pass3-resume.log" 2>&1
log "   exit $?"
log "day6 done"
