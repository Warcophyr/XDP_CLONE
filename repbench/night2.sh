#!/usr/bin/env bash
# The rest of the night, after night.sh: the SFU bench (gate first), pass 3
# (latency and CPU under two interrupt-moderation settings, at pass 1's loads),
# and every table. Chained so that nothing waits for anyone to be awake.
#
#   repbench/night2.sh <night dir> <pid of night.sh>
#
# Each step starts only before $LAST_START, so the testbed is free by morning.
set -u
ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
D=${1:?night dir}
WAIT=${2:?pid to wait for}
LAST_START=${LAST_START:-05:30}
log() { echo "$(date +%T) $*" | tee -a "$D/night.log"; }
early() { [[ "$(date +%H:%M)" < "$LAST_START" || "$(date +%H:%M)" > "18:00" ]]; }

while kill -0 "$WAIT" 2>/dev/null; do sleep 60; done
log "night.sh finished"

if early; then
    python3 "$ROOT/repbench/sfubench.py" --out "$D/sfu1" > "$D/sfu1.log" 2>&1
    log "sfu1: exit $?"
else
    log "too late for the sfu bench"
fi

if early; then
    python3 "$ROOT/repbench/latcpu.py" --ndr-from "$D/pass1" --out "$D/pass3" > "$D/pass3.log" 2>&1
    log "pass3: exit $?"
else
    log "too late for pass3"
fi

passes=()
for p in pass1 pass2; do [ -s "$D/$p/summary.csv" ] && passes+=("$D/$p"); done
[ ${#passes[@]} -gt 0 ] && python3 "$ROOT/repbench/report.py" "${passes[@]}" > "$D/tables_ndr.md" 2>> "$D/plot.log"
[ -s "$D/pass3/windows.csv" ] && python3 "$ROOT/repbench/report3.py" "$D/pass3" > "$D/pass3/tables.md" 2>> "$D/plot.log"
log "night2 done: tables in $D"
