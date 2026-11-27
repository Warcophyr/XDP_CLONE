#!/usr/bin/env bash
# 25-11-2026, after day16.sh (the Onyx runs for the paper's plots, which ends
# with TRex up): Scallop's baseline and Figure 15, then the Flexicast part last.
#
#   0. wait for day16.sh;
#   1. Scallop forwarding latency, the paper's Figure 15: N = 1, the media
#      stream carrying TRex's latency signature, 1000 packets/s, interrupt
#      moderation default and off -- fc, the SFU in three builds, and mediasoup;
#   2. mediasoup's no-drop rate on one core, N = 2 .. 64 (the paper's software
#      SFU, pinned to one CPU as in its Section 2.2);
#   3. mediasoup's probe latency at 100 kpps and at half its NDR;
#   4. last, the Flexicast replicator: repbench modes, latcpu modes, pass 3.
set -u
cd "$(dirname "$0")"
REPB=$(pwd)
R=results/day-2026-11-25
ONYX=$(cd ../onyx && pwd)
ETH=enp52s0f1np1
MB=$HOME/XDP_CLONE-conext/microbenchmark
KO2=/home/marco/conext/XDP_CLONE/mellanox-clone-xdp/mellanox-out-of-tree-clone/mlx5/core/mlx5_core.ko
TREX_CMD='cd /scratch/TrexV3.8 && sudo ./t-rex-64 -i --no-watchdog --cfg cfg/cfg_mlx.yaml'
log() { echo "$(date +%T) $*" | tee -a "$R/day17.log"; }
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

while pgrep -f "^bash ./day16\.sh" >/dev/null; do sleep 30; done
log "0. day16 (Onyx) done"
trex_up || trex_start

log "1. Scallop forwarding latency (Figure 15)"
python3 sfubench.py --fwd-lat --variants fc fc-gather fc-bcast sfu-hi sfu-hi-gather sfu-hi-bcast ms \
    --out "$R/sfu-fwdlat" > "$R/sfu-fwdlat.log" 2>&1
log "   exit $?"
clean "$R/sfu-fwdlat.log" || { log "sfubench left the NIC unrestored: stopping"; exit 1; }

log "2. mediasoup NDR on one core, N = 2 .. 64"
python3 sfubench.py --variants ms --fanouts 2 4 8 16 32 64 --out "$R/sfu-ms" > "$R/sfu-ms.log" 2>&1
log "   exit $?"
clean "$R/sfu-ms.log" || { log "sfubench left the NIC unrestored: stopping"; exit 1; }

log "3. mediasoup probe latency"
python3 sfubench.py --lat-only --ndr-from "$R/sfu-ms" --variants ms --fanouts 2 4 8 16 32 64 \
    --out "$R/sfu-ms-lat" > "$R/sfu-ms-lat.log" 2>&1
log "   exit $?"
clean "$R/sfu-ms-lat.log" || { log "sfubench left the NIC unrestored: stopping"; exit 1; }

log "4. Flexicast replicator, last: repbench modes"
python3 repbench.py --variants xdp-gather xdp-bcast xdp xdp-inline --out "$R/modes" \
    > "$R/modes.log" 2>&1
log "   exit $?"
clean "$R/modes.log" || { log "repbench left the NIC unrestored: stopping"; exit 1; }

vars=$(awk -F, 'NR > 1 && $3 ~ /^xdp-(gather|bcast|inline)$/ {print $3}' "$R/modes/summary.csv" \
       2>/dev/null | sort -u | tr '\n' ' ')
if [ -n "$vars" ]; then
    log "5. latcpu modes: $vars"
    python3 latcpu.py --ndr-from "$R/modes" --variants $vars \
        --out "$R/pass3-modes" > "$R/pass3-modes.log" 2>&1
    log "   exit $?"
    clean "$R/pass3-modes.log" || { log "latcpu left the NIC unrestored: stopping"; exit 1; }
else
    log "5. skipped: no NDR for the new modes"
fi

log "6. the rest of pass 3"
P=$R/pass3
cp "$P/windows.csv" "$P/windows-before-resume.csv"
cp "$P/meta.json" "$P/meta-part1.json"
awk -F, 'NR == 1 || !($1 == 1300 && $2 == 1 && $3 == "xdp")' "$P/windows-before-resume.csv" > "$P/windows.csv"
python3 latcpu.py --ndr-from results/night-2026-11-24/pass1 --out "$P" --frames 1300 \
    --fanouts 1 --variants xdp >> "$R/pass3-resume.log" 2>&1
python3 latcpu.py --ndr-from results/night-2026-11-24/pass1 --out "$P" --frames 1300 \
    --fanouts 2 4 8 16 32 64 >> "$R/pass3-resume.log" 2>&1
log "   exit $?"
log "day17 done"
