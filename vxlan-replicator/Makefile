# The VXLAN replication node (RFC 9574 AR-REPLICATOR): XDP copy path, XDP
# shared-page path, devmap BPF_F_BROADCAST, and the TC baseline, all driven by
# one loader. Build on the
# DUT; the XDP builds need the patched mlx5 driver to do anything useful.

CLANG ?= clang
CC := gcc

LIBBPF_CFLAGS := $(shell pkg-config --cflags libbpf)
LIBBPF_LDFLAGS := $(shell pkg-config --libs libbpf)

BPF_CFLAGS := -g -O2 -target bpf -Ibpf $(LIBBPF_CFLAGS) -Wall \
              -Wno-address-of-packed-member -Wno-compare-distinct-pointer-types

HDRS := bpf/vrep_common.h bpf/axdp_tx.h

.PHONY: all clean check

all: bpf/vrep.bpf.o bpf/vrep_inline.bpf.o bpf/vrep_tc.bpf.o bpf/vrep_bcast.bpf.o bpf/vrep bpf/selftest

bpf/vrep.bpf.o: bpf/vrep.bpf.c $(HDRS)
	$(CLANG) $(BPF_CFLAGS) -c $< -o $@

bpf/vrep_inline.bpf.o: bpf/vrep.bpf.c $(HDRS)
	$(CLANG) $(BPF_CFLAGS) -DAXDP_INLINE -c $< -o $@

bpf/vrep_tc.bpf.o: bpf/vrep_tc.bpf.c bpf/vrep_common.h
	$(CLANG) $(BPF_CFLAGS) -c $< -o $@

bpf/vrep_bcast.bpf.o: bpf/vrep_bcast.bpf.c bpf/vrep_common.h
	$(CLANG) $(BPF_CFLAGS) -c $< -o $@

bpf/vrep: bpf/vrep.c bpf/vrep_common.h
	$(CC) -O2 -Wall -Ibpf $(LIBBPF_CFLAGS) -o $@ $< $(LIBBPF_LDFLAGS)

bpf/selftest: bpf/selftest.c bpf/vrep_common.h
	$(CC) -O2 -Wall -Ibpf $(LIBBPF_CFLAGS) -o $@ $< $(LIBBPF_LDFLAGS)

# BPF_PROG_TEST_RUN, no traffic and no patched driver needed.
check: all
	sudo bpf/selftest bpf/vrep.bpf.o
	sudo bpf/selftest bpf/vrep_inline.bpf.o

clean:
	rm -f bpf/*.bpf.o bpf/vrep bpf/selftest
