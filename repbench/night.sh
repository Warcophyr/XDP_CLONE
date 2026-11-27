#!/usr/bin/env bash
# The unattended night: Flexicast's local smoke test, then the replicator bench
# twice (gate first), with figures after each pass. Run from maestrale as the
# normal user once the testbed is free; every step logs into one directory.
#
#   repbench/night.sh [outdir]
#
# A failed gate stops everything: the sweep after it would measure a broken
# setup. A second pass runs only if the first finished before $LAST_START, so
# the testbed is free again by morning; its purpose is the run-to-run spread.
set -u
ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
OUT=${1:-$ROOT/repbench/results/night-$(date +%F)}
LAST_START=${LAST_START:-02:30}
mkdir -p "$OUT"
log() { echo "$(date +%T) $*" | tee -a "$OUT/night.log"; }

log "night starts, output in $OUT"

[ -n "${SKIP_SMOKE:-}" ] || for m in fcmsg tc tcsrc; do
    sudo -n env OUT="$OUT/smoke" BIN="$ROOT/flexicast/bin" \
        "$ROOT/flexicast/scripts/smoke-local.sh" "$m" >> "$OUT/smoke-$m.log" 2>&1
    log "smoke $m: exit $? ($(grep -E 'payloads|NO DATAGRAMS|output:' "$OUT/smoke-$m.log" | tr '\n' ' '))"
done
sudo -n "$ROOT/flexicast/scripts/smoke-local.sh" down >/dev/null 2>&1

pass() {
    local name=$1 rc
    python3 "$ROOT/repbench/repbench.py" --out "$OUT/$name" >> "$OUT/$name.log" 2>&1
    rc=$?
    log "$name: exit $rc"
    if [ -s "$OUT/$name/summary.csv" ]; then
        python3 "$ROOT/repbench/plot.py" "$OUT/$name" >> "$OUT/plot.log" 2>&1
        log "$name: figures $(ls "$OUT/$name"/fig_*.png 2>/dev/null | wc -l)"
    fi
    return $rc
}

pass pass1 || { log "pass1 failed (gate or error): stopping"; exit 1; }
if [[ "$(date +%H:%M)" < "$LAST_START" || "$(date +%H:%M)" > "18:00" ]]; then
    pass pass2 || log "pass2 failed"
else
    log "too late for a second pass"
fi
log "night done"
