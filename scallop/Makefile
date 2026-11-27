# Scallop's media data plane on the clone driver: the XDP program, its loader,
# and the two tests that need no NIC (the rewriter against scallop's C++, and
# the program run in the kernel with BPF_PROG_TEST_RUN).
#
# SCALLOP_SRC is a checkout of github.com/princeton-cabernet/scallop, for the
# differential test only.

CLANG ?= clang
CC := gcc
CXX := g++
SCALLOP_SRC ?= $(CURDIR)/src/scallop

LIBBPF_CFLAGS := $(shell pkg-config --cflags libbpf)
LIBBPF_LDFLAGS := $(shell pkg-config --libs libbpf)
BPF_CFLAGS := -g -O2 -target bpf -Ibpf $(LIBBPF_CFLAGS) -Wall \
              -Wno-address-of-packed-member -Wno-compare-distinct-pointer-types

.PHONY: all big test clean

AXDP_TX := ../mellanox-clone-xdp/examples/inline-clone/axdp_tx.h

all: bpf/sfu.bpf.o bpf/sfu_inline.bpf.o bpf/sfu_gather.bpf.o bpf/sfu_bcast.bpf.o \
     bpf/sfuctl test/prog_run

bpf/sfu.bpf.o: bpf/sfu.bpf.c bpf/sfu_common.h bpf/seq_rewriter.h
	$(CLANG) $(BPF_CFLAGS) -c $< -o $@

bpf/sfu_inline.bpf.o: bpf/sfu.bpf.c bpf/sfu_common.h bpf/seq_rewriter.h $(AXDP_TX)
	$(CLANG) $(BPF_CFLAGS) -DAXDP_INLINE -c $< -o $@

bpf/sfu_gather.bpf.o: bpf/sfu.bpf.c bpf/sfu_common.h bpf/seq_rewriter.h $(AXDP_TX)
	$(CLANG) $(BPF_CFLAGS) -DAXDP_INLINE -DAXDP_GATHER -c $< -o $@

bpf/sfu_bcast.bpf.o: bpf/sfu.bpf.c bpf/sfu_common.h bpf/seq_rewriter.h
	$(CLANG) $(BPF_CFLAGS) -DSFU_BCAST -c $< -o $@

# The same four programs with a stream map of 32768 entries, for
# repbench/meetbench.py (many concurrent meetings). Their own directory, so the
# objects every earlier result was measured with are never rebuilt by this.
BIG := -DSFU_MAX_STREAMS=32768
big: bpf/big/sfu.bpf.o bpf/big/sfu_inline.bpf.o bpf/big/sfu_gather.bpf.o bpf/big/sfu_bcast.bpf.o

bpf/big/sfu.bpf.o: bpf/sfu.bpf.c bpf/sfu_common.h bpf/seq_rewriter.h
	@mkdir -p bpf/big
	$(CLANG) $(BPF_CFLAGS) $(BIG) -c $< -o $@

bpf/big/sfu_inline.bpf.o: bpf/sfu.bpf.c bpf/sfu_common.h bpf/seq_rewriter.h $(AXDP_TX)
	@mkdir -p bpf/big
	$(CLANG) $(BPF_CFLAGS) $(BIG) -DAXDP_INLINE -c $< -o $@

bpf/big/sfu_gather.bpf.o: bpf/sfu.bpf.c bpf/sfu_common.h bpf/seq_rewriter.h $(AXDP_TX)
	@mkdir -p bpf/big
	$(CLANG) $(BPF_CFLAGS) $(BIG) -DAXDP_INLINE -DAXDP_GATHER -c $< -o $@

bpf/big/sfu_bcast.bpf.o: bpf/sfu.bpf.c bpf/sfu_common.h bpf/seq_rewriter.h
	@mkdir -p bpf/big
	$(CLANG) $(BPF_CFLAGS) $(BIG) -DSFU_BCAST -c $< -o $@

bpf/sfuctl: bpf/sfuctl.c bpf/sfu_common.h
	$(CC) -O2 -Wall -Ibpf $(LIBBPF_CFLAGS) -o $@ $< $(LIBBPF_LDFLAGS)

test/prog_run: test/prog_run.c bpf/sfu_common.h bpf/seq_rewriter.h
	$(CC) -O2 -Wall -Ibpf $(LIBBPF_CFLAGS) -o $@ $< $(LIBBPF_LDFLAGS)

test/rewriter_diff: test/rewriter_diff.cc bpf/seq_rewriter.h
	$(CXX) -std=c++20 -O2 -Wall -I$(SCALLOP_SRC)/lib -o $@ $< $(SCALLOP_SRC)/lib/sequence_rewriter.cc

test: test/rewriter_diff test/prog_run
	test/rewriter_diff 2000 3000 1
	sudo test/prog_run bpf/sfu.bpf.o

clean:
	rm -f bpf/*.bpf.o bpf/big/*.bpf.o bpf/sfuctl test/prog_run test/rewriter_diff
