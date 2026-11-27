#!/usr/bin/env bash
# The FastClick baseline: swap maestrale's port to the distribution driver,
# run repbench's NDR search and latency with the two FastClick variants, and
# put the clone driver back -- whatever happens in between.
#
#   ./fastclick-pass.sh <outdir>
#
# Why the swap: DPDK's mlx5 PMD drives the port through mlx5_ib (verbs), which
# the clone build does not provide; and the clone actions do not exist on the
# distribution driver, so no clone variant can run in the same pass. The base,
# tc and xdp numbers to set these beside are passes 1 and 2, same TRex, same
# frames, same N.
#
# Hugepages: 4 GB of 2 MB pages for the run, back to what was there after.
set -euo pipefail
out=${1:?usage: fastclick-pass.sh <outdir>}
here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
ETH=${ETH:-enp52s0f1np1}
CORE=$here/../mellanox-clone-xdp/mellanox-out-of-tree-clone/mlx5/core
KO=$CORE/mlx5_core.ko
HP=/sys/kernel/mm/hugepages/hugepages-2048kB/nr_hugepages
log() { echo "$(date +%T) $*"; }

pgrep -f 'latcpu.py|repbench.py|sweep.sh' >/dev/null && { log "a measurement is running: not swapping"; exit 1; }
sudo bpftool net show dev "$ETH" | grep -q ' id ' && { log "something attached to $ETH: not swapping"; exit 1; }
[ "$(cat /sys/module/mlx5_core/srcversion)" = "$(modinfo -F srcversion "$KO")" ] ||
    { log "the loaded driver is not our clone build to begin with: not touching it"; exit 1; }
hp0=$(cat $HP)

back() {
    set +e
    log "putting the clone driver back"
    sudo pkill -f 'fastclick/bin/click' 2>/dev/null
    echo "$hp0" | sudo tee $HP >/dev/null
    sudo rmmod mlx5_ib 2>/dev/null
    make -C "$CORE" load > "$out/make-load.log" 2>&1
    now=$(cat /sys/module/mlx5_core/srcversion)
    if [ "$now" = "$(modinfo -F srcversion "$KO")" ]; then
        log "clone driver back ($now); flags: $(sudo ethtool --show-priv-flags "$ETH" | grep -E 'rx_striding_rq|xdp_tx_mpwqe' | tr -s ' ' | tr '\n' ' ')"
    else
        log "WARNING: loaded driver is $now, not the clone build"
    fi
    log "hugepages back to $(cat $HP)"
}
mkdir -p "$out"
trap back EXIT

log "swapping $ETH to the distribution driver"
sudo ip link set "$ETH" down || true
sudo rmmod mlx5_core
sudo modprobe mlx5_core
sudo modprobe mlx5_ib
for _ in $(seq 30); do [ -e "/sys/class/net/$ETH" ] && break; sleep 1; done
log "loaded mlx5_core $(cat /sys/module/mlx5_core/srcversion) ($(modinfo -F version mlx5_core))"
sudo ip addr add 192.168.101.1/24 dev "$ETH" 2>/dev/null || true
sudo ip link set "$ETH" up
# repbench's preflight wants it; the PMD configures its own queues anyway.
sudo ethtool --set-priv-flags "$ETH" rx_striding_rq off
echo 2048 | sudo tee $HP >/dev/null
log "hugepages $(cat $HP) x 2 MB"

cd "$here"
python3 repbench.py --variants fastclick1 fastclick --out "$out"
