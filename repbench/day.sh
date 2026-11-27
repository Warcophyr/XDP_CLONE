#!/usr/bin/env bash
# 25-11-2026, on the conext driver (mellanox-clone-xdp 3878b06: gather + the
# page-leak fix): after pass 3 of base/tc/xdp, the new XDP modes.
#
#   1. wait for the running latcpu.py (pass 3) to end, and stop if it did not
#      end with its NIC restore;
#   2. NDR and latency, repbench.py, for xdp-gather, xdp-bcast, xdp (the same
#      build as passes 1-2, now on this driver: ties the new numbers to the old)
#      and xdp-inline (gather's reference). The gate checks the copies' headers
#      on the wire (wire_check) and the driver's log before anything is measured;
#   3. pass 3 (latcpu.py) for the three new modes, at half their own NDR.
#
# Only waits and launches: each Python process restores the NIC itself on exit,
# SIGINT or SIGTERM included (repbench.restore_on_signals).
set -u
cd "$(dirname "$0")"
R=results/day-2026-11-25
log() { echo "$(date +%T) $*" | tee -a "$R/day.log"; }

while pgrep -f "latcpu.py .*--out $R/pass3( |$)" >/dev/null; do sleep 30; done
if ! grep -q "NIC restored" "$R/pass3.log" || grep -q "WITH PROBLEMS" "$R/pass3.log"; then
    log "pass 3 did not end with a clean restore: stopping here"; exit 1
fi
log "pass 3 done; NDR of the new modes"

python3 repbench.py --variants xdp-gather xdp-bcast xdp xdp-inline --out "$R/modes" \
    > "$R/modes.log" 2>&1
rc=$?
log "modes: exit $rc"
[ $rc = 0 ] || exit 1

python3 latcpu.py --ndr-from "$R/modes" --variants xdp-gather xdp-bcast xdp-inline \
    --out "$R/pass3-modes" > "$R/pass3-modes.log" 2>&1
log "pass3-modes: exit $?"
log "day done"
