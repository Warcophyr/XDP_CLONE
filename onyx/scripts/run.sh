#!/usr/bin/env bash
# One Onyx run across the two machines (PLAN.md, O2/O3): the root, the client
# and the receivers on grecale (remote.sh), proxy 1 -- the one that fans out to
# the N receivers -- here on maestrale.
#
#   scripts/run.sh <variant> <receivers> [msgs/s] [seconds]
#
#   socket      their proxy, mode=socket: one sendto() per receiver
#   iouring     their proxy, mode=iouring
#   tc          ours on the TC ingress (flexicast/bpf/fc_tc), port per receiver
#   xdp         fc_replicator -R: XDP_CLONE_TX, a page per copy
#   xdp-gather  fc_replicator_gather: the shared page, each header by gather
#   xdp-bcast   fc_replicator_bcast: the stock kernel's BPF_F_BROADCAST
#   du          no proxy 1: the root (io_uring) replicates to every receiver
#               itself, the client sends the messages -- the paper's direct
#               unicast baseline (build-du); maestrale only routes
#
# Their proxy 1 runs in every variant: the management plane (MAC collection,
# stats) goes through it. In the four of ours the data never reaches it -- the
# program sends the copies before the stack sees the datagram. In socket and
# iouring the same XDP program is attached without -R, as the router it is in
# the others, so that all six have the same hop.
#
# Environment: OUT=<dir>, CSV=<file> (one row per run), REP, REP_CPU (the core
# that takes queue 0, sweep.sh steers 34254 there), PROXY_CPUS (proxy 1's
# threads). Refuses to start on the wrong driver or with either private flag
# on, as flexicast/scripts/e2e.sh does, for the same reasons (CLAUDE.md).
set -euo pipefail
variant=${1:?usage: run.sh socket|iouring|tc|xdp|xdp-gather|xdp-bcast N [msgs/s] [secs]}
n=${2:?}; rate=${3:-175000}; secs=${4:-5}
here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
root=$(dirname "$here")
repo=$(dirname "$root")
fc=$repo/flexicast
src=$root/src/onyx/src
ETH=${ETH:-enp52s0f1np1}
GRECALE=${GRECALE:-grecale}
REMOTE=${REMOTE:-XDP_CLONE}
REP_CPU=${REP_CPU:-5}
# Eight cores, like the VMs their proxies run on: some of their proxy's threads
# (the order path: Ordersqueue::send_orders is a try_dequeue loop) never sleep,
# and on two cores they starved the forwarding thread -- 1 ms of median latency
# and 2 % of the messages lost before the socket, 25-11-2026.
PROXY_CPUS=${PROXY_CPUS:-6-13}
DUP_MAX=${DUP_MAX:-8}
BIN=${BIN:-build-lat}
FANOUT=192.168.101.1
PORT=34254
TSC_HZ=3096000000
KO=$repo/mellanox-clone-xdp/mellanox-out-of-tree-clone/mlx5/core/mlx5_core.ko
KO2=${KO2:-/home/marco/conext/XDP_CLONE/mellanox-clone-xdp/mellanox-out-of-tree-clone/mlx5/core/mlx5_core.ko}
MEM_FLOOR_KB=$((16 * 1024 * 1024))
MEM_DROP_KB=$((4096 * 1024))
REP=${REP:-1}
out=${OUT:-$root/results/run-$(date +%F)/$variant-$n-$rate}

die() { echo "run: $*" >&2; exit 1; }
mem_kb() { awk '/^MemAvailable:/ {print $2}' /proc/meminfo; }
unacc_kb() {  # what no /proc/meminfo category accounts for (e2e.sh has why)
    awk '{v[$1] = $2} END {print v["MemTotal:"] - v["MemFree:"] - v["Buffers:"] - v["Cached:"] \
        - v["SwapCached:"] - v["AnonPages:"] - v["Slab:"] - v["KernelStack:"] - v["PageTables:"] \
        - v["Percpu:"] - v["VmallocUsed:"]}' /proc/meminfo
}
nic() {
    ethtool -S "$ETH" | awk -F': *' '{gsub(/^ +/, "", $1)}
        $1 ~ /^(rx_packets|tx_packets|rx_xdp_drop|rx_xdp_tx_xmit|rx_xdp_tx_full|rx_xdp_redirect|tx_xdp_xmit|tx_xdp_full|tx_xdp_err|rx_out_of_buffer|tx_queue_dropped|rx_xdp_tx_err|rx0_packets|rx0_xdp_tx_xmit|rx_discards_phy|tx_discards_phy)$/ {print $1, $2}'
}

obj=fc_replicator; rep=(); pmode=socket; total=2; rmode=socket
case "$variant" in
    socket) ;;
    du) total=1; rmode=iouring; BIN=build-du ;;
    iouring) pmode=iouring ;;
    tc) ;;
    xdp) rep=( -R ) ;;
    xdp-gather) obj=fc_replicator_gather; rep=( -R ) ;;
    xdp-bcast) obj=fc_replicator_bcast; rep=( -R ) ;;
    *) die "unknown variant $variant" ;;
esac

# Preflight.
loaded=$(cat /sys/module/mlx5_core/srcversion)
[ "$loaded" = "$(modinfo -F srcversion "$KO")" ] || [ "$loaded" = "$(modinfo -F srcversion "$KO2" 2>/dev/null)" ] ||
    [ "$variant" = xdp-bcast ] || die "mlx5_core is not the clone driver ($loaded): make load"
flags=$(sudo ethtool --show-priv-flags "$ETH")
for f in rx_striding_rq xdp_tx_mpwqe; do
    echo "$flags" | grep -Eq "^$f +: off" || die "$f is on"
done
sudo bpftool net show dev "$ETH" | grep -q ' id ' && die "something is already attached to $ETH"
ssh "$GRECALE" "pgrep -f '^./_t-rex-64'" > /dev/null && die "TRex is running on grecale"
mem0=$(mem_kb)
[ "$mem0" -ge "$MEM_FLOOR_KB" ] || die "MemAvailable $((mem0 / 1024)) MB, below the floor"
un0=$(unacc_kb)
steered=0
sudo ethtool -n "$ETH" 2>/dev/null | grep -A10 'Filter:' | grep -q "Dest port: $PORT " && steered=1

mkdir -p "$out"; cd "$out"
pids=()
stop() {
    for p in "${pids[@]}"; do sudo kill -INT "$p" 2>/dev/null || kill "$p" 2>/dev/null || true; done
    pkill -u "$(id -u)" -f "^\./$BIN/multicast_proxy 1 " 2>/dev/null || true
    sleep 1
    sudo bpftool net show dev "$ETH" | grep -q ' id ' && echo "WARNING: still attached to $ETH" >&2
    pids=()
}
trap stop EXIT

# The topology: elec-cl, elec-r0 (the root) and one namespace per receiver
# process. cluster.sh up is slow, so only when what is there does not match.
phys=$(( (n + DUP_MAX - 1) / DUP_MAX ))
have=$(ssh "$GRECALE" "ip netns list | awk '{print \$1}' | grep -c '^elec-r' || true")
cl=$(ssh "$GRECALE" "ip netns list | awk '{print \$1}' | grep -cx elec-cl || true")
if [ "$have" != "$((phys + 1))" ] || [ "$cl" != 1 ]; then
    ssh "$GRECALE" "sudo CLIENTS_ON_DUT=0 ~/$REMOTE/electrode/scripts/cluster.sh up $((phys + 1))" > cluster.log
fi
ssh "$GRECALE" "sudo ~/$REMOTE/flexicast/scripts/receivers.sh receivers" > namespaces.txt 2>/dev/null
ssh "$GRECALE" "sudo ~/$REMOTE/flexicast/scripts/receivers.sh source" > client.txt
[ "$(grep -vc '^#' namespaces.txt)" = "$((phys + 1))" ] || die "namespaces.txt: $(cat namespaces.txt)"

# ec2-ips.json for this run, on both machines (proxy 1 reads it here, the rest
# there). Every port has five digits: their getters strip the last six
# characters of "ip:port" to get the address.
python3 -I - "$n" "$DUP_MAX" "$FANOUT" "$PORT" namespaces.txt client.txt "$total" <<'PYEOF' > /dev/null
import json, sys
n, dup_max, fanout, port = int(sys.argv[1]), int(sys.argv[2]), sys.argv[3], int(sys.argv[4])
total = int(sys.argv[7])
ns = [l.split() for l in open(sys.argv[5]) if l.strip() and not l.startswith("#")]
cl = [l.split() for l in open(sys.argv[6]) if l.strip() and not l.startswith("#")][0]
root, phys = ns[0], ns[1:]
rcv, conf = [], []
for j, (ip, mac) in enumerate(phys):
    for k in range(min(dup_max, n - j * dup_max)):
        rcv.append(f"{ip}:{40000 + 100 * k}")
        conf.append(f"{ip}:{40000 + 100 * k} {mac}")
assert len(rcv) == n
proxies = [f"{root[0]}:{port}", f"{fanout}:{port}"][:total]
ips = {"client": [f"{cl[0]}:{port}"], "client_management": [f"{cl[0]}:{port}"],
       "proxy": proxies, "proxy_management": proxies,
       "recipient": rcv, "recipient_management": rcv}
json.dump(ips, open("ec2-ips.json", "w"), indent=1)
open("receivers.conf", "w").write("\n".join(conf) + "\n")
open("hosts.conf", "w").write(f"{root[0]} {root[1]}\n{cl[0]} {cl[1]}\n")
PYEOF
cp ec2-ips.json "$src/../config/ec2-ips.json"
ip -br link show "$ETH" | awk '{print $3}' > "$src/../config/macsocket.txt"
scp -q ec2-ips.json "$GRECALE:$REMOTE/onyx/src/onyx/config/ec2-ips.json"
ssh "$GRECALE" "ip -br link show ${GRECALE_ETH:-enp172s0f0np0} | awk '{print \$3}' > $REMOTE/onyx/src/onyx/config/macsocket.txt"

# The program: a router in every variant, the replicator in four.
sudo "$fc/bpf/fcrep" xdp "$ETH" -o "$fc/bpf/$obj.bpf.o" -r receivers.conf -x hosts.conf \
    -f "$FANOUT" -p "$PORT" "${rep[@]}" > fcrep-xdp.log 2>&1 &
pids+=( $! )
if [ "$variant" = tc ]; then
    sudo "$fc/bpf/fcrep" tc "$ETH" ingress -o "$fc/bpf/fc_tc.bpf.o" -r receivers.conf \
        -f "$FANOUT" -p "$PORT" > fcrep-tc.log 2>&1 &
    pids+=( $! )
fi
for _ in $(seq 50); do
    [ "$(cat fcrep-*.log 2>/dev/null | grep -c 'BPF program attached')" -ge "${#pids[@]}" ] && break
    sleep 0.2
done
[ "$(cat fcrep-*.log | grep -c 'BPF program attached')" -ge "${#pids[@]}" ] ||
    die "replicator did not attach: $(cat fcrep-*.log)"

# Proxy 1. It waits for MAC collection before forwarding, so it can start
# first; remote.sh starts the receivers and the root, then the client.
if [ "$total" = 2 ]; then
    ( cd "$src" && exec taskset -c "$PROXY_CPUS" env -u LD_LIBRARY_PATH ONYX_LOCAL_STATS=1 \
        "./$BIN/multicast_proxy" 1 1 "$pmode" 0 2 ) > proxy1.log 2>&1 &
    pids+=( $! )
    sleep 1
fi

nic > nic_before.txt
udp_in() { awk '/^Udp:/ {getline; print $2; exit}' /proc/net/snmp; }
udp_rcvbuf() { awk '/^Udp:/ {getline; print $6; exit}' /proc/net/snmp; }
udp_in0=$(udp_in); udp_rcvbuf0=$(udp_rcvbuf)
rdir=/tmp/onyx-run/$(basename "$out")
ssh "$GRECALE" "sudo DUP_MAX=$DUP_MAX BIN=$BIN TOTAL_PROXIES=$total ROOT_MODE=$rmode ~/$REMOTE/onyx/scripts/remote.sh $n $rate $secs $rdir" \
    > remote.log 2>&1 &
rpid=$!
unhigh=$un0
perfpid=
while kill -0 "$rpid" 2>/dev/null; do
    if [ -z "$perfpid" ] && grep -q FEED_START remote.log 2>/dev/null; then
        # A second in from each end of the root's run. Per core: queue 0's
        # (the XDP/TC replication, or the socket's softirq) and proxy 1's.
        ( sleep 1; sudo perf stat -A -C "$REP_CPU,$PROXY_CPUS" -e ref-cycles -x, -o perf.txt \
            -- sleep $((secs - 2)) ) &
        perfpid=$!
    fi
    u=$(unacc_kb); [ "$u" -gt "$unhigh" ] && unhigh=$u
    if [ $((u - un0)) -gt "$MEM_DROP_KB" ]; then
        stop
        echo "MEMORY GUARD: unaccounted kernel memory grew by $(((u - un0) / 1024)) MB; replicator detached" | tee -a run.txt
        break
    fi
    sleep 0.5
done
wait "$rpid" || echo "remote half exited $?" >> run.txt
if [ -n "$perfpid" ]; then wait "$perfpid" 2>/dev/null || true; fi
nic > nic_after.txt
udp_in_delta=$(( $(udp_in) - udp_in0 )); udp_rcvbuf_delta=$(( $(udp_rcvbuf) - udp_rcvbuf0 ))
stop
trap - EXIT
scp -q "$GRECALE:$rdir/*" ./ 2>/dev/null || true

get() { awk -F= -v k="$1" '$1 == k {print $2; exit}' result.txt 2>/dev/null; }
delta() { awk -v k="$1" 'NR == FNR {a[$1] = $2; next} $1 == k {print $2 - a[$1]}' nic_before.txt nic_after.txt; }
cpu() { awk -F, -v c="CPU$1" -v hz=$TSC_HZ -v t=$((secs - 2)) '$1 == c && $4 == "ref-cycles" {printf "%.4f", $2 / hz / t}' perf.txt 2>/dev/null; }
rep_frac=$(cpu "$REP_CPU")
# Every core of PROXY_CPUS, summed: the whole process, spinning threads included.
proxy_frac=$(awk -F, -v c="CPU$REP_CPU" -v hz=$TSC_HZ -v t=$((secs - 2)) \
    '$4 == "ref-cycles" && $1 ~ /^CPU/ && $1 != c {s += $2; k++} END {if (k) printf "%.4f", s / hz / t}' perf.txt 2>/dev/null)
sleep 1
mem_drop_mb=$(( (unhigh - un0) / 1024 ))
mem_lost_mb=$(( ($(unacc_kb) - un0) / 1024 ))
sent=$(get messages_sent)
ok=1; why=
chk() { if ! eval "$1"; then ok=0; why="$why $2"; fi; }
chk '[ "$(get mac_collection)" = ok ]' mac
chk '[ "$(get csv_files)" = "$n" ]' stats
chk '[ -n "$sent" ] && [ "$sent" -ge $((rate * secs * 99 / 100)) ]' root_rate
chk '[ "$(get recv_min)" = "$sent" ]' delivery
chk '[ "$(get dups)" = 0 ]' dups
# Who made the copies. In ours the datagrams must never reach proxy 1's socket:
# if the program passed them up, their proxy would forward them, every receiver
# would get every message, and the row would measure their proxy under our
# name. In theirs the socket must see every one. Maestrale's own UDP counter
# says which; the management plane is TCP.
case "$variant" in
    # Theirs: the socket saw the flow -- what it took plus what its full buffer
    # dropped (a loss there is their proxy's, and shows as 'delivery').
    socket|iouring) chk '[ -n "$sent" ] && [ $((udp_in_delta + udp_rcvbuf_delta)) -ge $((sent * 99 / 100)) ]' proxy_rx ;;
    *) chk '[ -n "$sent" ] && [ "$udp_in_delta" -lt $((sent / 100)) ]' proxy_rx ;;
esac
chk '[ "$(delta rx_xdp_drop)" = 0 ] && [ "$(delta rx_xdp_tx_full)" = 0 ] && [ "$(delta tx_xdp_full)" = 0 ]' nic_drops
chk '[ "$(get udp_InCsumErrors)" = 0 ] && [ "$(get udp_RcvbufErrors)" = 0 ] && [ "$(get udp_NoPorts)" = 0 ]' udp_errors
chk '[ "$(get grecale_rx_discards_phy)" = 0 ]' grecale_phy
chk '[ "$mem_lost_mb" -lt 256 ]' memory
chk '[ -n "$rep_frac" ]' perf

{
    echo "== $variant N=$n ${rate}/s ${secs}s rep $REP  ok=$ok${why:+ (failed:$why)}"
    cat result.txt 2>/dev/null
    echo "rep_cpu=$REP_CPU steered=$steered rep_cpu_frac=$rep_frac proxy_cpus=$PROXY_CPUS proxy_cpu_frac=$proxy_frac"
    echo "mem_drop_mb=$mem_drop_mb mem_lost_mb=$mem_lost_mb maestrale_udp_in=$udp_in_delta maestrale_rcvbuf_errors=$udp_rcvbuf_delta"
    awk 'NR==FNR {a[$1]=$2; next} {printf "%-18s %14d\n", $1, $2 - a[$1]}' nic_before.txt nic_after.txt
} > summary.txt
cat summary.txt

if [ -n "${CSV:-}" ]; then
    keys="messages_sent root_rate_achieved recv_min recv_sum lost_sum dups oml_p50_us oml_p99_us lat_p50_us lat_p90_us lat_p99_us lat_p999_us lat_max_us lat_mean_us win_p50_us win_p90_us win_p99_us win_p999_us win_max_us win_mean_us deliver_span_us udp_RcvbufErrors udp_InCsumErrors grecale_rx_discards_phy grecale_rx_out_of_buffer"
    cols="variant n rate secs rep ok why $keys rep_cpu steered rep_cpu_frac proxy_cpu_frac maestrale_udp_in rx_xdp_tx_xmit tx_xdp_xmit tx_packets rx_xdp_drop rx_xdp_tx_full mem_drop_mb mem_lost_mb dir maestrale_rcvbuf_errors"
    [ -s "$CSV" ] || echo "$cols" | tr ' ' , > "$CSV"
    row="$variant,$n,$rate,$secs,$REP,$ok,${why# }"
    for k in $keys; do row="$row,$(get "$k")"; done
    row="$row,$REP_CPU,$steered,$rep_frac,$proxy_frac,$udp_in_delta,$(delta rx_xdp_tx_xmit),$(delta tx_xdp_xmit),$(delta tx_packets),$(delta rx_xdp_drop),$(delta rx_xdp_tx_full),$mem_drop_mb,$mem_lost_mb,$out,$udp_rcvbuf_delta"
    echo "$row" >> "$CSV"
fi
