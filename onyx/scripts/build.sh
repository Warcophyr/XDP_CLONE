#!/usr/bin/env bash
# Build Onyx (src/onyx, with patches/onyx-local.patch applied) twice, on the
# machine this runs on:
#
#   build-loss/  config.h as in the repo: LOSS_EXPERIMENT::EXP = true, the
#                receivers record only the gaps in the message ids (losses)
#   build-lat/   EXP = false: the receivers record every message's latency and
#                release time, what the delivery window is computed from
#
#   build-du/    EXP = false and SENDER_PROXY_GENERATES_MESSAGES = false: the
#                client sends every message and the root only replicates -- the
#                paper's direct-unicast baseline (DU), where the root is a leaf
#                with every receiver as its child
#
# These are compile-time switches in their code, so builds rather than a patch.
# KINDS="du" builds only some of them.
# -O2 is ours: their Makefile has no optimisation level, and their socket and
# io_uring proxies are baselines here, which should not be handicapped by -O0.
#
# libzmq is a local build with the draft API (--enable-drafts) in
# ~/ucl/zmq-drafts: Onyx's management plane uses ZMQ_PEER sockets, which the
# distribution's libzmq does not have. DPDK is ~/ucl/dpdk-25.11 on maestrale
# (never ~/dpdk_patched) and the system one on grecale. --disable-new-dtags so
# that the rpath also covers DPDK's own dependencies.
set -euo pipefail
here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
src=$(dirname "$here")/src/onyx/src
Z=$HOME/ucl/zmq-drafts/lib
if [ -d "$HOME/ucl/dpdk-25.11/install_maestrale" ]; then
    D=$HOME/ucl/dpdk-25.11/install_maestrale/lib/x86_64-linux-gnu
    PCP=$Z/pkgconfig:$D/pkgconfig
else
    D=$(pkg-config --variable=libdir libdpdk)
    PCP=$Z/pkgconfig:${PKG_CONFIG_PATH:-}
fi
CFLAGS="-Wall -Wextra -std=c++17 -Wno-missing-field-initializers -DZMQ_BUILD_DRAFT_API=1 -O2"
LDFLAGS="-luring -lpthread -lbpf -Wl,--disable-new-dtags -Wl,-rpath,$D -Wl,-rpath,$Z"

cd "$src"
cp config.h config.h.orig
trap 'mv config.h.orig config.h' EXIT
for kind in ${KINDS:-loss lat du}; do
    exp=true; [ $kind != loss ] && exp=false
    gen=true; [ $kind = du ] && gen=false
    sed -E -e "s/^(\s*const bool EXP = )(true|false);/\1$exp;/" \
        -e "s/^(\s*const bool SENDER_PROXY_GENERATES_MESSAGES = )(true|false);/\1$gen;/" \
        config.h.orig > config.h
    grep -q "const bool EXP = $exp;" config.h
    grep -q "const bool SENDER_PROXY_GENERATES_MESSAGES = $gen;" config.h
    rm -f build/multicast_client build/multicast_proxy build/multicast_receivers
    env -u LD_LIBRARY_PATH PKG_CONFIG_PATH="$PCP" taskset -c 24-31 nice -n 19 \
        make -j8 multicast_protobufs multicast_client multicast_proxy multicast_receivers \
        CFLAGS="$CFLAGS" LDFLAGS="$LDFLAGS" > "build-$kind.log" 2>&1
    mkdir -p "build-$kind"
    cp build/multicast_client build/multicast_proxy build/multicast_receivers "build-$kind/"
    cp config.h "build-$kind/config.h"
    for b in "build-$kind"/multicast_*; do
        if env -u LD_LIBRARY_PATH ldd "$b" | grep -q "not found"; then
            echo "$b: unresolved libraries" >&2; exit 1
        fi
    done
    echo "build-$kind: EXP=$exp SENDER_PROXY_GENERATES_MESSAGES=$gen, $(ls "build-$kind" | tr '\n' ' ')"
done
