#!/usr/bin/env bash
# The Onyx sweep (PLAN.md, O4): every variant at every N and rate, run.sh per
# point, with the machines tuned and the flow steered once for the whole sweep
# and put back at the end -- flexicast/scripts/sweep.sh's shape.
#
#   scripts/sweep.sh [-n "Ns"] [-r "msgs/s"] [-k reps] [-s secs] [-v "variants"] [-o dir]
#
# Defaults: N in 2 4 8 10 16 32 64 (10 is the paper's fan-out), 50 000/s and
# their 175 000/s, one repetition, 5 s. The aggregate is N x rate on grecale's
# receivers: 64 x 175 000 is 11 Mpps into eight namespaces, so a loss at high N
# can be grecale's -- the row says which (udp_RcvbufErrors, grecale_phy).
#
# The variant order turns over at every point, so that a drift over the sweep
# does not always land on the same variant.
set -euo pipefail
here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
root=$(dirname "$here")
repo=$(dirname "$root")
NS_LIST="2 4 8 10 16 32 64"; RATES="50000 175000"; REPS=1; SECS=5
VARIANTS="socket iouring tc xdp xdp-gather xdp-bcast du"
out=$root/results/onyx-sweep-$(date +%F)
while getopts "n:r:k:s:v:o:" o; do
    case $o in
        n) NS_LIST=$OPTARG ;; r) RATES=$OPTARG ;; k) REPS=$OPTARG ;; s) SECS=$OPTARG ;;
        v) VARIANTS=$OPTARG ;; o) out=$OPTARG ;; *) sed -n '2,14p' "$0" >&2; exit 1 ;;
    esac
done
ETH=${ETH:-enp52s0f1np1}
GRECALE=${GRECALE:-grecale}
GRECALE_ETH=${GRECALE_ETH:-enp172s0f0np0}
REMOTE=${REMOTE:-XDP_CLONE}
REP_CPU=${REP_CPU:-5}
RMEM=${RMEM:-8388608}
csv=$out/runs.csv
mkdir -p "$out"
log() { echo "$(date +%T) $*" | tee -a "$out/sweep.log"; }

load=$(ssh "$GRECALE" "awk '{print \$1}' /proc/loadavg")
awk -v l="$load" 'BEGIN {exit !(l < 4)}' || { log "grecale load $load: not starting"; exit 1; }
ssh "$GRECALE" "pgrep -f '^./_t-rex-64'" > /dev/null && { log "TRex is running on grecale: not starting"; exit 1; }
# The grecale half runs from grecale's copy of the repository.
rsync -a "$here/" "$GRECALE:$REMOTE/onyx/scripts/"

old_rmem=$(ssh "$GRECALE" "sysctl -n net.core.rmem_default net.core.rmem_max" | tr '\n' ' ')
# The same receive buffer on maestrale, for their proxy's socket: with the
# default 208 KB the io_uring proxy dropped 0.2 % at 500 000 copies/s
# (RcvbufErrors, 25-11-2026). The baseline gets the generous setting; what it
# still loses is its own.
old_rmem_here=$(sysctl -n net.core.rmem_default net.core.rmem_max | tr '\n' ' ')
restore() {
    set +e
    log "restoring"
    sudo STEER_PORT=34254 python3 "$repo/flexicast/scripts/nic.py" restore "$out/nic-snapshot.json" 2>&1 | tee -a "$out/sweep.log"
    sudo rm -rf "$repo/flexicast/scripts/__pycache__" "$repo/repbench/__pycache__"
    sudo "$repo/electrode/scripts/tune.sh" off "$ETH" >> "$out/sweep.log" 2>&1
    ssh "$GRECALE" "sudo ~/$REMOTE/electrode/scripts/tune.sh off $GRECALE_ETH" >> "$out/sweep.log" 2>&1
    set -- $old_rmem
    ssh "$GRECALE" "sudo sysctl -q -w net.core.rmem_default=$1 net.core.rmem_max=$2"
    set -- $old_rmem_here
    sudo sysctl -q -w net.core.rmem_default=$1 net.core.rmem_max=$2
    ssh "$GRECALE" "sudo ~/$REMOTE/electrode/scripts/cluster.sh down" >> "$out/sweep.log" 2>&1
    ssh "$GRECALE" "sudo pkill -f '^\./build-(lat|loss)/multicast_'" 2>/dev/null
    log "restored (rmem back to $old_rmem on grecale, $old_rmem_here here)"
}
trap restore EXIT

{
    echo "started $(date -Is)"
    echo "n: $NS_LIST  rates: $RATES  reps: $REPS  secs: $SECS  variants: $VARIANTS"
    echo "maestrale driver $(cat /sys/module/mlx5_core/srcversion), kernel $(uname -r)"
    echo "grecale $(ssh "$GRECALE" uname -r), rmem was $old_rmem, now $RMEM"
    echo "maestrale rmem was $old_rmem_here, now $RMEM"
    echo "onyx $(git -C "$root/src/onyx" rev-parse --short HEAD), patch $(sha256sum "$root/patches/onyx-local.patch" | cut -c1-16)"
    echo "binaries $(sha256sum "$root/src/onyx/src/build-lat/multicast_proxy" | cut -c1-16) (build-lat, EXP=false)"
    echo "repo $(git -C "$repo" rev-parse --short HEAD)"
} > "$out/meta.txt"

sudo "$repo/electrode/scripts/tune.sh" on "$ETH" >> "$out/sweep.log" 2>&1
ssh "$GRECALE" "sudo ~/$REMOTE/electrode/scripts/tune.sh on $GRECALE_ETH" >> "$out/sweep.log" 2>&1
ssh "$GRECALE" "sudo sysctl -q -w net.core.rmem_default=$RMEM net.core.rmem_max=$RMEM"
sudo sysctl -q -w net.core.rmem_default=$RMEM net.core.rmem_max=$RMEM
sudo STEER_PORT=34254 python3 "$repo/flexicast/scripts/nic.py" steer "$out/nic-snapshot.json" "$REP_CPU" | tee -a "$out/sweep.log"

read -r -a vs <<< "$VARIANTS"
k=0
for n in $NS_LIST; do
    for rate in $RATES; do
        for rep in $(seq 1 "$REPS"); do
            order=( "${vs[@]:$((k % ${#vs[@]}))}" "${vs[@]:0:$((k % ${#vs[@]}))}" )
            k=$((k + 1))
            for v in "${order[@]}"; do
                dir=$out/$v-$n-$rate-$rep
                log "N=$n rate=$rate rep=$rep $v"
                if ! CSV=$csv OUT=$dir REP=$rep REP_CPU=$REP_CPU \
                        "$here/run.sh" "$v" "$n" "$rate" "$SECS" > "$dir.log" 2>&1; then
                    log "  run.sh failed: $(tail -2 "$dir.log" | tr '\n' ' ')"
                fi
                tail -1 "$csv" 2>/dev/null | cut -d, -f1-7,10,12,14,15,16,18,22,24,35,36 | sed 's/^/  /' | tee -a "$out/sweep.log"
                if grep -q 'MEMORY GUARD' "$dir/run.txt" 2>/dev/null; then
                    log "memory guard tripped: stopping"; exit 1
                fi
            done
        done
    done
done
log "sweep done"
