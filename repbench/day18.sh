#!/usr/bin/env bash
# 25-11-2026, replacing day17.sh: TRex cannot time mediasoup's packets (it
# recognises its latency packets by the IP ID, which a kernel sending a new
# packet rewrites), so Figure 15 is measured end to end instead, the same way
# for every SFU, with TRex off.
#
#   0. wait for the mediasoup NDR run (day17's step 2) to end;
#   1. mediasoup's probe latency at 100 kpps and at half its NDR (TRex);
#   2. TRex off: Figure 15 end to end -- RTP sender and receiver in two
#      namespaces on grecale, the SFU on maestrale, one-way latency on grecale's
#      clock (scallop/scripts/fwdlat_e2e.py), 300 packets/s, 20 s, moderation
#      default and off; TRex on again;
#   3. last, the Flexicast replicator: repbench modes, latcpu modes, pass 3.
set -u
cd "$(dirname "$0")"
REPB=$(pwd)
R=results/day-2026-11-25
ONYX=$(cd ../onyx && pwd)
ETH=enp52s0f1np1
MB=$HOME/XDP_CLONE-conext/microbenchmark
KO2=/home/marco/conext/XDP_CLONE/mellanox-clone-xdp/mellanox-out-of-tree-clone/mlx5/core/mlx5_core.ko
TREX_CMD='cd /scratch/TrexV3.8 && sudo ./t-rex-64 -i --no-watchdog --cfg cfg/cfg_mlx.yaml'
log() { echo "$(date +%T) $*" | tee -a "$R/day18.log"; }
clean() { grep -q "NIC restored" "$1" && ! grep -q "WITH PROBLEMS" "$1"; }
trex_up() { ssh grecale "ss -ltn | grep -q ':4501 '"; }
trex_start() {
    log "   starting TRex on grecale (tmux trex-restored)"
    ssh grecale "tmux kill-session -t trex-restored 2>/dev/null; tmux new-session -d -s trex-restored \"$TREX_CMD 2>&1 | tee /tmp/trex_restored.log; bash\""
    for _ in $(seq 60); do trex_up && break; sleep 2; done
    if ! trex_up; then log "   TRex did NOT come back: stopping"; exit 1; fi
    log "   TRex up"
    sleep 20
}
wait_load() {  # grecale's 1-minute load below 4, for up to 15 minutes
    for _ in $(seq 90); do
        l=$(ssh grecale "awk '{print \$1}' /proc/loadavg")
        awk -v l="$l" 'BEGIN {exit !(l < 4)}' && return 0
        sleep 10
    done
    log "   grecale load still $l after 15 minutes"
    return 1
}
trex_stop() {
    log "   stopping TRex on grecale"
    ssh grecale 'for p in $(pgrep -f "^./_t-rex-64"); do sudo kill $p; done' || true
    sleep 10
    wait_load
}
nic_snap() {  # $1 = file
    sudo python3 -c "import json, sys; sys.path.insert(0, '$REPB'); import nicstate; \
json.dump({'snap': nicstate.snapshot('$ETH'), 'added': []}, open('$1', 'w'), indent=1)"
}
nic_restore() {  # $1 = file
    sudo python3 -c "import json, sys; sys.path.insert(0, '$REPB'); import nicstate; \
s = json.load(open('$1')); p = nicstate.restore('$ETH', s['snap'], s['added']); \
print('NIC restored' + ('' if not p else ' WITH PROBLEMS: ' + '; '.join(p)))"
    sudo rm -rf "$REPB/__pycache__"
}

while pgrep -f "^python3 sfubench\.py" >/dev/null; do sleep 20; done
log "0. mediasoup NDR done"
clean "$R/sfu-ms.log" || { log "sfubench left the NIC unrestored: stopping"; exit 1; }

log "1. mediasoup probe latency"
python3 sfubench.py --lat-only --ndr-from "$R/sfu-ms" --variants ms --fanouts 2 4 8 16 32 64 \
    --out "$R/sfu-ms-lat" > "$R/sfu-ms-lat.log" 2>&1
log "   exit $?"
clean "$R/sfu-ms-lat.log" || { log "sfubench left the NIC unrestored: stopping"; exit 1; }

log "2. Figure 15 end to end (TRex off)"
ssh grecale 'for p in $(pgrep -f "^./_t-rex-64"); do sudo kill $p; done' || true
sleep 10
for _ in $(seq 60); do
    l=$(ssh grecale "awk '{print \$1}' /proc/loadavg"); awk -v l="$l" 'BEGIN {exit !(l < 4)}' && break; sleep 10
done
python3 ../scallop/scripts/fwdlat_e2e.py "$R/sfu-fwdlat-e2e" 300 20 > "$R/sfu-fwdlat-e2e.log" 2>&1
log "   exit $?"
clean "$R/sfu-fwdlat-e2e.log" || { log "fwdlat_e2e left the NIC unrestored: stopping"; exit 1; }
trex_start

log "3. Flexicast replicator, last: repbench modes"
python3 repbench.py --variants xdp-gather xdp-bcast xdp xdp-inline --out "$R/modes" \
    > "$R/modes.log" 2>&1
log "   exit $?"
clean "$R/modes.log" || { log "repbench left the NIC unrestored: stopping"; exit 1; }

vars=$(awk -F, 'NR > 1 && $3 ~ /^xdp-(gather|bcast|inline)$/ {print $3}' "$R/modes/summary.csv" \
       2>/dev/null | sort -u | tr '\n' ' ')
if [ -n "$vars" ]; then
    log "4. latcpu modes: $vars"
    python3 latcpu.py --ndr-from "$R/modes" --variants $vars \
        --out "$R/pass3-modes" > "$R/pass3-modes.log" 2>&1
    log "   exit $?"
    clean "$R/pass3-modes.log" || { log "latcpu left the NIC unrestored: stopping"; exit 1; }
else
    log "4. skipped: no NDR for the new modes"
fi

log "5. the rest of pass 3"
P=$R/pass3
cp "$P/windows.csv" "$P/windows-before-resume.csv"
cp "$P/meta.json" "$P/meta-part1.json"
awk -F, 'NR == 1 || !($1 == 1300 && $2 == 1 && $3 == "xdp")' "$P/windows-before-resume.csv" > "$P/windows.csv"
python3 latcpu.py --ndr-from results/night-2026-11-24/pass1 --out "$P" --frames 1300 \
    --fanouts 1 --variants xdp >> "$R/pass3-resume.log" 2>&1
python3 latcpu.py --ndr-from results/night-2026-11-24/pass1 --out "$P" --frames 1300 \
    --fanouts 2 4 8 16 32 64 >> "$R/pass3-resume.log" 2>&1
log "   exit $?"
log "day18 done"
