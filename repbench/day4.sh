#!/usr/bin/env bash
# 25-11-2026, replacing day2.sh/day3.sh: after the Scallop sweep, the tests that
# need grecale's port free of TRex, then the ones that need TRex -- so TRex is
# stopped and started once:
#
#   1. wait for sfubench.py (Scallop) to end, and stop if the NIC is not back;
#   2. stop TRex on grecale;
#   3. Flexicast end to end in the new modes (xdp-gather, xdp-bcast, xdp);
#   4. Onyx end to end, if onyx/READY says it is ready (its build needs libzmq
#      with the draft API); skipped otherwise, and run by hand later;
#   5. start TRex again with the command line it was running with;
#   6. repbench: NDR and latency of xdp-gather, xdp-bcast, xdp, xdp-inline;
#   7. latcpu: pass 3 for the new modes that got an NDR;
#   8. the rest of pass 3 (base/tc/xdp, 1300 B), stopped at 15:33 for Scallop.
#
# Only waits and launches: each Python process restores the NIC on exit,
# SIGINT/SIGTERM included.
set -u
cd "$(dirname "$0")"
R=results/day-2026-11-25
FC=$(cd ../flexicast && pwd)
ONYX=$(cd ../onyx && pwd)
TREX_CMD='cd /scratch/TrexV3.8 && sudo ./t-rex-64 -i --no-watchdog --cfg cfg/cfg_mlx.yaml'
log() { echo "$(date +%T) $*" | tee -a "$R/day4.log"; }
clean() { grep -q "NIC restored" "$1" && ! grep -q "WITH PROBLEMS" "$1"; }

while pgrep -f "^python3 sfubench\.py" >/dev/null; do sleep 30; done
clean "$R/sfu.log" || { log "sfubench left the NIC unrestored: stopping"; exit 1; }
python3 -I - <<'EOF' > "$R/sfu-summary.txt" 2>&1 || true
import csv
for r in csv.DictReader(open("results/day-2026-11-25/sfu/summary.csv")):
    print(r["variant"], r["n"], round(float(r["ndr_frames_pps"]) / 1e6, 3), r["confirm_ok"])
EOF
log "1. Scallop done"

log "2. stopping TRex on grecale"
ssh grecale 'for p in $(pgrep -f "^./_t-rex-64"); do sudo kill $p; done' || true
sleep 10
for _ in $(seq 60); do
    l=$(ssh grecale "awk '{print \$1}' /proc/loadavg")
    awk -v l="$l" 'BEGIN {exit !(l < 4)}' && break
    sleep 10
done

log "3. Flexicast end to end, new modes"
"$FC/scripts/sweep.sh" -v "xdp-gather xdp-bcast xdp" -o "$FC/results/e2e-sweep-2026-11-25-modes" \
    > "$R/e2e-modes.log" 2>&1
log "   exit $?"
python3 -I "$FC/scripts/report.py" "$FC/results/e2e-sweep-2026-11-25-modes" > /dev/null 2>&1

if [ -f "$ONYX/READY" ]; then
    log "4. Onyx end to end"
    "$ONYX/scripts/sweep.sh" -o "$ONYX/results/onyx-sweep-$(date +%F)" > "$R/onyx.log" 2>&1
    log "   exit $?"
else
    log "4. Onyx skipped: not ready (onyx/READY missing)"
fi

log "5. starting TRex on grecale (tmux trex-restored)"
ssh grecale "tmux kill-session -t trex-restored 2>/dev/null; tmux new-session -d -s trex-restored \"$TREX_CMD 2>&1 | tee /tmp/trex_restored.log; bash\""
for _ in $(seq 60); do ssh grecale "ss -ltn | grep -q ':4501 '" && break; sleep 2; done
if ! ssh grecale "ss -ltn | grep -q ':4501 '"; then log "   TRex did NOT come back: stopping"; exit 1; fi
log "   TRex up"
sleep 20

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
log "day4 done"
