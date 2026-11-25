#!/usr/bin/env bash
# The stock-Linux replication node: what a replicator built from the kernel's
# own vxlan and bridge drivers does with the same traffic.
#
#   sudo scripts/linux-vxlan.sh up   <ifname> <vni-base> <vnis> <vteps> <vtep-mac> [self-ip]
#   sudo scripts/linux-vxlan.sh down <ifname> <vni-base> <vnis> <vteps>
#
# Per VNI, a bridge with two vxlan ports:
#
#   vxi<k>  local <self-ip>, dstport 4789   what the leaf sends to; decaps
#   vxo<k>  local <self-ip>, dstport 4790   floods to every VTEP on the list,
#                                           one all-zeros FDB entry each,
#                                           sent to their port 4789
#
# Two ports because the bridge never floods a frame back out of the port it
# came in on -- which is split horizon towards the leaf, and also means a single
# vxlan device could not re-flood what it received. vxo binds 4790 only so that
# it does not collide with vxi on the same VNI; nothing is sent to it.
#
# The path a BUM frame takes: NIC -> IP -> UDP -> vxi decap -> bridge flood ->
# vxo -> per VTEP an skb_clone, the outer headers, a route and neighbour lookup,
# the qdisc -> NIC. VTEP i is 10.200.0.(i+1), as in scripts/trex-vxlan.py, all
# with <vtep-mac> as a permanent neighbour entry.

set -euo pipefail

action=${1:-}; dev=${2:-}; base=${3:-}; vnis=${4:-}; vteps=${5:-}
[ -n "$action" ] && [ -n "$dev" ] && [ -n "$base" ] && [ -n "$vnis" ] && [ -n "$vteps" ] || {
    sed -n '5,6p' "$0" >&2; exit 1; }

net=10.200.0.

down() {
    for ((k = 0; k < vnis; k++)); do
        ip link del "vxi$k" 2>/dev/null || true
        ip link del "vxo$k" 2>/dev/null || true
        ip link del "brv$k" 2>/dev/null || true
    done
    for ((i = 1; i <= vteps; i++)); do
        ip neigh del "$net$i" dev "$dev" 2>/dev/null || true
    done
    ip route del 10.200.0.0/16 dev "$dev" 2>/dev/null || true
}

up() {
    local mac=${6:?vtep mac} self=${7:-192.168.101.1} batch
    down
    ip route replace 10.200.0.0/16 dev "$dev"
    for ((i = 1; i <= vteps; i++)); do
        ip neigh replace "$net$i" lladdr "$mac" dev "$dev" nud permanent
    done

    batch=$(mktemp)
    for ((k = 0; k < vnis; k++)); do
        vni=$((base + k))
        ip link add "brv$k" type bridge stp_state 0
        ip link add "vxi$k" type vxlan id "$vni" local "$self" dstport 4789 nolearning dev "$dev"
        ip link add "vxo$k" type vxlan id "$vni" local "$self" dstport 4790 nolearning dev "$dev"
        # No IPv6 link-local (DAD, router solicitations, MLD) and no IGMP from
        # the bridge: on their own these devices flood a trickle of control
        # frames to every VTEP, which TRex would count as copies.
        for d in "brv$k" "vxi$k" "vxo$k"; do ip link set "$d" addrgenmode none; done
        ip link set "brv$k" type bridge mcast_snooping 0
        ip link set "vxi$k" master "brv$k"
        ip link set "vxo$k" master "brv$k"
        ip link set "vxi$k" up
        ip link set "vxo$k" up
        ip link set "brv$k" up
        for ((i = 1; i <= vteps; i++)); do
            echo "fdb append 00:00:00:00:00:00 dev vxo$k dst $net$i port 4789 self permanent" >> "$batch"
        done
    done
    bridge -batch "$batch"
    rm -f "$batch"
    echo "$dev: $vnis VNIs from $base, $vteps VTEPs each, via vxlan + bridge"
}

case "$action" in
    up) up "$@" ;;
    down) down ;;
    *) echo "unknown action $action" >&2; exit 1 ;;
esac
