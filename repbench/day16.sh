#!/usr/bin/env bash
# 25-11-2026: the Onyx runs that reproduce the paper's plots (Figures 5-7 and
# the message-rate number of section 6.3), before anything else, as asked.
#
#   1. TRex stopped, grecale's load below 4;
#   2. smoke: du and xdp at N = 2, 5000 msgs/s, 5 s -- du (the direct-unicast
#      baseline, build-du) has never run on two machines;
#   3. CDF runs: every variant and du at N = 10 (their fan-out F) and 64 (our
#      largest; their direct-unicast row is F = 100), 5000 msgs/s (their rate),
#      20 s, 3 repetitions -- per-message OML, DWS and latency grids;
#   4. the root's own ceiling: xdp at N = 2, 500 000 and 1 000 000 msgs/s;
#   5. message rate at F = 10: every proxy variant at 100 000 .. 500 000 msgs/s;
#   6. TRex started again.
set -u
cd "$(dirname "$0")"
R=results/day-2026-11-25
ONYX=$(cd ../onyx && pwd)
O=$ONYX/results
TREX_CMD='cd /scratch/TrexV3.8 && sudo ./t-rex-64 -i --no-watchdog --cfg cfg/cfg_mlx.yaml'
log() { echo "$(date +%T) $*" | tee -a "$R/day16.log"; }
trex_up() { ssh grecale "ss -ltn | grep -q ':4501 '"; }
trex_start() {
    log "   starting TRex on grecale (tmux trex-restored)"
    ssh grecale "tmux kill-session -t trex-restored 2>/dev/null; tmux new-session -d -s trex-restored \"$TREX_CMD 2>&1 | tee /tmp/trex_restored.log; bash\""
    for _ in $(seq 60); do trex_up && break; sleep 2; done
    if ! trex_up; then log "   TRex did NOT come back: stopping"; exit 1; fi
    log "   TRex up"
}
wait_load() {
    for _ in $(seq 90); do
        l=$(ssh grecale "awk '{print \$1}' /proc/loadavg")
        awk -v l="$l" 'BEGIN {exit !(l < 4)}' && return 0
        sleep 10
    done
    log "   grecale load still $l after 15 minutes"; return 1
}
rows_ok() {  # $1 = runs.csv, $2 = expected rows: ok, or a loss of their proxy only
    local rows bad
    rows=$(awk -F, 'NR > 1' "$1" 2>/dev/null | wc -l)
    bad=$(awk -F, 'NR > 1 && $6 != 1 && !($1 ~ /^(socket|iouring)$/ && $7 == "delivery") {print $1 "/" $2 ":" $7}' \
          "$1" 2>/dev/null | tr '\n' ' ')
    log "   $rows rows${bad:+, not ok: $bad}"
    [ "$rows" = "$2" ] && [ -z "$bad" ]
}

log "1. TRex off"
ssh grecale 'for p in $(pgrep -f "^./_t-rex-64"); do sudo kill $p; done' || true
sleep 10
wait_load || { trex_start; exit 1; }

log "2. smoke: du and xdp at N = 2"
"$ONYX/scripts/sweep.sh" -n 2 -r 5000 -k 1 -s 5 -v "du xdp" -o "$O/onyx-paper-smoke" > "$R/onyx-paper-smoke.log" 2>&1
log "   exit $?"
if rows_ok "$O/onyx-paper-smoke/runs.csv" 2; then
    log "3. CDF runs: N = 10 and 64, 5000 msgs/s, 20 s, 3 reps, seven variants"
    wait_load
    "$ONYX/scripts/sweep.sh" -n "10 64" -r 5000 -k 3 -s 20 -o "$O/onyx-paper-cdf" > "$R/onyx-paper-cdf.log" 2>&1
    log "   exit $?"; rows_ok "$O/onyx-paper-cdf/runs.csv" 42

    log "4. the root's ceiling: xdp at N = 2, 500 000 and 1 000 000 msgs/s"
    wait_load
    "$ONYX/scripts/sweep.sh" -n 2 -r "500000 1000000" -k 1 -s 5 -v xdp -o "$O/onyx-paper-root" > "$R/onyx-paper-root.log" 2>&1
    log "   exit $?"; rows_ok "$O/onyx-paper-root/runs.csv" 2

    log "5. message rate at F = 10"
    wait_load
    "$ONYX/scripts/sweep.sh" -n 10 -r "100000 175000 250000 350000 500000" -k 1 -s 5 \
        -v "socket iouring tc xdp xdp-gather xdp-bcast" -o "$O/onyx-paper-rate" > "$R/onyx-paper-rate.log" 2>&1
    log "   exit $?"; rows_ok "$O/onyx-paper-rate/runs.csv" 30
else
    log "   smoke failed: the paper runs are skipped"
fi

log "6. TRex"
trex_start
log "day16 done"
