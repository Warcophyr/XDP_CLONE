#!/usr/bin/env bash
# 25-11-2026, on the conext driver (mellanox-clone-xdp 3878b06: gather + the
# page-leak fix), after pass 3 of base/tc/xdp -- Scallop first, as asked:
#
#   1. sfubench: the SFU data plane and its floor in three builds each -- copy
#      path, shared page + gather, stock BPF_F_BROADCAST -- with receivers
#      without rate adaptation (sfu-hi) and rate-adapted ones (sfu-ra: copies
#      dropped, which the leak made impossible until today), N = 2 .. 64;
#   2. repbench: NDR and latency of the Flexicast/Jasper replicator in the new
#      modes (xdp-gather, xdp-bcast), xdp again on this driver as the tie to
#      passes 1-2, and xdp-inline as gather's reference;
#   3. latcpu: pass 3 for the three new modes, at half their own NDR;
#   4. Flexicast end to end with xdp-gather and xdp-bcast (and xdp as control):
#      needs grecale's port without TRex, so TRex is stopped first and started
#      again afterwards with the command line it was running with.
#
# A step that fails its gate does not stop the next one (they are independent);
# a NIC that did not come back as it was does. Only waits and launches: each
# Python process restores the NIC on exit, SIGINT/SIGTERM included.
set -u
cd "$(dirname "$0")"
R=results/day-2026-11-25
FC=$(cd ../flexicast && pwd)
log() { echo "$(date +%T) $*" | tee -a "$R/day2.log"; }
clean() {  # $1 = log of a Python step
    grep -q "NIC restored" "$1" && ! grep -q "WITH PROBLEMS" "$1"
}

while pgrep -f "latcpu.py .*--out $R/pass3( |$)" >/dev/null; do sleep 30; done
clean "$R/pass3.log" || { log "pass 3 did not end with a clean restore: stopping"; exit 1; }
log "pass 3 done"

log "1. sfubench"
python3 sfubench.py --variants fc fc-gather fc-bcast sfu-hi sfu-hi-gather sfu-hi-bcast \
    sfu-ra sfu-ra-gather sfu-ra-bcast --out "$R/sfu" > "$R/sfu.log" 2>&1
log "   exit $?"
clean "$R/sfu.log" || { log "sfubench left the NIC unrestored: stopping"; exit 1; }

log "2. repbench modes"
python3 repbench.py --variants xdp-gather xdp-bcast xdp xdp-inline --out "$R/modes" \
    > "$R/modes.log" 2>&1
rc=$?
log "   exit $rc"
clean "$R/modes.log" || { log "repbench left the NIC unrestored: stopping"; exit 1; }

# Only the modes that passed repbench's gate have an NDR to load at half of.
vars=$(awk -F, 'NR > 1 && $3 ~ /^xdp-(gather|bcast|inline)$/ {print $3}' "$R/modes/summary.csv" \
       2>/dev/null | sort -u | tr '\n' ' ')
if [ -n "$vars" ]; then
    log "3. latcpu modes: $vars"
    python3 latcpu.py --ndr-from "$R/modes" --variants $vars \
        --out "$R/pass3-modes" > "$R/pass3-modes.log" 2>&1
    log "   exit $?"
    clean "$R/pass3-modes.log" || { log "latcpu left the NIC unrestored: stopping"; exit 1; }
else
    log "3. skipped: no NDR for the new modes"
fi

log "4. Flexicast end to end: stopping TRex on grecale"
TREX_CMD='cd /scratch/TrexV3.8 && sudo ./t-rex-64 -i --no-watchdog --cfg cfg/cfg_mlx.yaml'
ssh grecale 'for p in $(pgrep -f "^./_t-rex-64"); do sudo kill $p; done' || true
sleep 10
for _ in $(seq 60); do
    l=$(ssh grecale "awk '{print \$1}' /proc/loadavg")
    awk -v l="$l" 'BEGIN {exit !(l < 4)}' && break
    sleep 10
done
"$FC/scripts/sweep.sh" -v "xdp-gather xdp-bcast xdp" -o "$FC/results/e2e-sweep-2026-11-25-modes" \
    > "$R/e2e-modes.log" 2>&1
log "   exit $?"
python3 -I "$FC/scripts/report.py" "$FC/results/e2e-sweep-2026-11-25-modes" > /dev/null 2>&1

log "   starting TRex on grecale again (tmux trex-restored)"
ssh grecale "tmux new-session -d -s trex-restored \"$TREX_CMD 2>&1 | tee /tmp/trex_restored.log; bash\""
for _ in $(seq 60); do ssh grecale "ss -ltn | grep -q ':4501 '" && break; sleep 2; done
ssh grecale "ss -ltn | grep -q ':4501 '" && log "   TRex up" || log "   TRex did NOT come back"
log "day2 done"
