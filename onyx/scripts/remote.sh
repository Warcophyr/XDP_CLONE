#!/usr/bin/env bash
# The grecale half of one Onyx run (run.sh starts it over ssh, with sudo):
#
#   remote.sh <receivers> <rate> <seconds> <out dir>
#
# The topology is electrode/scripts/cluster.sh's, brought up with
# CLIENTS_ON_DUT=0. Every Onyx process binds the same ports (34254 for data,
# 34255-34262 for the rest) on the address its role has in ec2-ips.json, so
# each gets a namespace of its own, and every packet between two of them
# crosses maestrale:
#
#   elec-cl         the client: MAC collection, the start message, the stats
#   elec-r0         proxy 0, the root, which generates the messages
#   elec-r1..rP     the receivers, one process each with up to $DUP_MAX logical
#                   receivers on ports 40000, 40100, ... (their run.py's way)
#
# Proxy 1, the one under test, is on maestrale and already up when this starts.
# The receivers write one CSV per logical receiver into src/../stats; they are
# reduced here (stats.py) and deleted, because they are too big to move.
set -euo pipefail
n=${1:?usage: remote.sh N rate secs outdir}; rate=${2:?}; secs=${3:?}; out=${4:?}
here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
src=$(dirname "$here")/src/onyx/src
BIN=${BIN:-build-lat}
DUP_MAX=${DUP_MAX:-8}
ETH=${GRECALE_ETH:-enp172s0f0np0}
# Eight cores for the root, for the same reason as proxy 1's in run.sh: some of
# its threads spin, and on one core the generator shared it with them.
ROOT_CPUS=${ROOT_CPUS:-8-15}
# The direct-unicast baseline (run.sh du): one proxy, the root, in io_uring mode,
# replicating to every receiver itself; the client sends the messages.
TOTAL_PROXIES=${TOTAL_PROXIES:-2}
ROOT_MODE=${ROOT_MODE:-socket}

rm -rf "$out"; mkdir -p "$out"
cd "$src"
rm -rf ../stats
pkill -f "^\./$BIN/multicast_" 2>/dev/null || true

phys=$(( (n + DUP_MAX - 1) / DUP_MAX ))
for j in $(seq 1 "$phys"); do
    ip netns list | awk '{print $1}' | grep -qx "elec-r$j" || { echo "no namespace elec-r$j" >&2; exit 1; }
done
udp_snmp() { ip netns exec "$1" awk '/^Udp:/ {getline; print; exit}' /proc/net/snmp; }
phy() {
    ethtool -S "$ETH" | awk -F': *' '{gsub(/^ +/, "", $1)}
        $1 ~ /^(rx_discards_phy|rx_out_of_buffer|rx_packets_phy|rx_buffer_passed_thres_phy)$/ {print $1, $2}'
}
for j in $(seq 1 "$phys"); do udp_snmp "elec-r$j"; done > snmp_before.tmp
phy > "$out/phy_before.txt"
mv snmp_before.tmp "$out/snmp_before.txt"

env_run() {  # $1 = namespace, rest = command, from src/ so that ./../config resolves
    local ns=$1; shift
    ip netns exec "$ns" env -u LD_LIBRARY_PATH ONYX_LOCAL_STATS=1 ONYX_LOSS_Q=1000000 "$@"
}
pids=()
cleanup() {
    for p in "${pids[@]}"; do kill "$p" 2>/dev/null || true; done
    pkill -f "^\./$BIN/multicast_" 2>/dev/null || true
}
trap cleanup EXIT

for j in $(seq 1 "$phys"); do
    first=$(( (j - 1) * DUP_MAX ))
    dup=$(( n - first < DUP_MAX ? n - first : DUP_MAX ))
    env_run "elec-r$j" "./$BIN/multicast_receivers" "$first" "$dup" socket 1 0 "$TOTAL_PROXIES" \
        > "$out/rcv$j.log" 2>&1 &
    pids+=( $! )
done
sleep 2
env_run elec-r0 taskset -c "$ROOT_CPUS" "./$BIN/multicast_proxy" 0 1 "$ROOT_MODE" 0 "$TOTAL_PROXIES" \
    > "$out/root.log" 2>&1 &
pids+=( $! )
sleep 2

# The proxies wait for MAC collection before they forward anything, socket mode
# included; it also proves the management plane crosses maestrale.
if ! env_run elec-cl timeout 60 "./$BIN/multicast_client" -a mac -t 10 > "$out/client-mac.log" 2>&1; then
    echo "mac_collection=failed" > "$out/result.txt"
    echo "MAC collection failed" >&2; exit 1
fi
echo "FEED_START $(date +%s.%N)"
# The client sends the start message, sleeps the run plus 10 s, and asks every
# receiver for its stats, which the receivers write before they answer.
env_run elec-cl timeout $((secs + 120)) env ONYX_MSG_RATE="$rate" "./$BIN/multicast_client" \
    -a messages -t "$secs" -i 0 -s onyx -m socket > "$out/client.log" 2>&1 || echo "client exit $?" >> "$out/client.log"
echo "FEED_END $(date +%s.%N)"
phy > "$out/phy_after.txt"
for j in $(seq 1 "$phys"); do udp_snmp "elec-r$j"; done > "$out/snmp_after.txt"
cleanup
pids=()

# Whoever generated the messages says how many: the root, or the client in du.
sent=$(awk '/^Next message id:/ {print $4; exit}' "$out/root.log" "$out/client.log")
achieved=$(awk '/^Rate achieved:/ {print $3; exit}' "$out/root.log" "$out/client.log")
{
    echo "mac_collection=ok"
    echo "root_rate_achieved=${achieved:-}"
    echo "phys_receivers=$phys"
    python3 -I "$here/stats.py" ../stats "$n" "${sent:-0}" "$out/cdf.csv" || echo "stats=failed"
    # "Udp:" InDatagrams NoPorts InErrors OutDatagrams RcvbufErrors SndbufErrors
    # InCsumErrors ..., before and after side by side, summed over the receivers.
    paste -d' ' "$out/snmp_before.txt" "$out/snmp_after.txt" | awk '{
        h = NF / 2; for (i = 2; i <= h; i++) d[i] += $(i + h) - $i }
        END {printf "udp_InDatagrams=%d\nudp_NoPorts=%d\nudp_InErrors=%d\nudp_RcvbufErrors=%d\nudp_InCsumErrors=%d\n",
             d[2], d[3], d[4], d[6], d[8]}'
    awk 'NR == FNR {a[$1] = $2; next} {printf "grecale_%s=%d\n", $1, $2 - a[$1]}' \
        "$out/phy_before.txt" "$out/phy_after.txt"
} > "$out/result.txt"
du -sh ../stats 2>/dev/null | awk '{print "raw_csv_size=" $1}' >> "$out/result.txt"
[ "${KEEP_RAW:-0}" = 1 ] && mv ../stats "$out/raw" || rm -rf ../stats
cat "$out/result.txt"
