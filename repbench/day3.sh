#!/usr/bin/env bash
# The rest of pass 3 (base/tc/xdp on the conext driver), stopped at 15:33 to
# run Scallop first: 466 B was done whole, 1300 B up to N=1 base and tc; xdp at
# N=1 was cut halfway. Waits for day2.sh (which ends by starting TRex again),
# drops the cut cell's rows and appends the rest to the same pass.
set -u
cd "$(dirname "$0")"
R=results/day-2026-11-25
P=$R/pass3
log() { echo "$(date +%T) $*" | tee -a "$R/day3.log"; }

while pgrep -f "day2\.sh" >/dev/null; do sleep 60; done
grep -q "TRex up" "$R/day2.log" || { log "TRex not back after day2: not resuming pass 3"; exit 1; }

cp "$P/windows.csv" "$P/windows-before-resume.csv"
cp "$P/meta.json" "$P/meta-part1.json"
awk -F, 'NR == 1 || !($1 == 1300 && $2 == 1 && $3 == "xdp")' "$P/windows-before-resume.csv" > "$P/windows.csv"
log "pass 3 resume: dropped $(( $(wc -l < "$P/windows-before-resume.csv") - $(wc -l < "$P/windows.csv") )) rows of 1300/1/xdp"

python3 latcpu.py --ndr-from results/night-2026-11-24/pass1 --out "$P" --frames 1300 \
    --fanouts 1 --variants xdp >> "$R/pass3-resume.log" 2>&1
log "1300 N=1 xdp: exit $?"
python3 latcpu.py --ndr-from results/night-2026-11-24/pass1 --out "$P" --frames 1300 \
    --fanouts 2 4 8 16 32 64 >> "$R/pass3-resume.log" 2>&1
log "1300 N=2..64: exit $?"
log "day3 done"
