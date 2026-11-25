TARGET := gather_xdp_clone
BPF_SRC := $(TARGET).bpf.c
USER_SRC := $(TARGET).c

# Two builds of the same (latency) program, differing only in how the driver
# hands the header to the NIC (see the top of $(BPF_SRC)):
#
#   $(TARGET)          GATHER=1  header ring + its own data segment
#   $(TARGET)_inline   GATHER=0  WQE inline header -- the reference
#
# Same HDR_LEN for both, so the frames on the wire are byte-identical and the
# two rates compare directly. HDR_LEN must be a multiple of 4; up to 64 for the
# pair, up to 128 for the gather build alone. Leave it at 12 for the latency
# tests: the header is the MAC pair, and the frames stay byte-identical to
# ../xdp-clone-tstamp's.
HDR_LEN ?= 12

# axdp_tx.h lives with the driver example that documents it. AXDP_TX_GATHER
# is only in it on the driver's `gather` branch: check that branch out in
# ../../../mellanox-clone-xdp, or override with AXDP_INCLUDE=<dir>.
AXDP_INCLUDE ?= ../../../mellanox-clone-xdp/examples/inline-clone

# Rebuild when HDR_LEN / AXDP_INCLUDE change, not only when a file does.
FLAGS_FILE := .build-flags
FLAGS := HDR_LEN=$(HDR_LEN) AXDP_INCLUDE=$(AXDP_INCLUDE)
$(shell echo '$(FLAGS)' | cmp -s - $(FLAGS_FILE) || echo '$(FLAGS)' > $(FLAGS_FILE))

BPF_DEPS := $(BPF_SRC) $(AXDP_INCLUDE)/axdp_tx.h $(FLAGS_FILE)
CLANG := clang -g -O2 --target=bpf -DHDR_LEN=$(HDR_LEN) -I $(AXDP_INCLUDE)

.PHONY : all gather-only clean


all: $(TARGET) $(TARGET)_inline

# The inline build cannot take this HDR_LEN, so drop the one left from an
# earlier one rather than leave it there to be run by mistake.
gather-only: $(TARGET)
	rm -f $(TARGET)_inline $(TARGET)_inline.bpf.o $(TARGET)_inline.bpf.skel.h


$(TARGET).bpf.o: $(BPF_DEPS)
	$(CLANG) -DGATHER=1 -c $< -o $@

$(TARGET)_inline.bpf.o: $(BPF_DEPS)
	$(CLANG) -DGATHER=0 -c $< -o $@

# Both skeletons get the same name, so one loader source serves both builds.
%.bpf.skel.h: %.bpf.o
	bpftool gen skeleton $< name $(TARGET)_bpf > $@

$(TARGET): $(USER_SRC) $(TARGET).bpf.skel.h
	gcc -g -O2 -DSKEL_H='"$(TARGET).bpf.skel.h"' -o $@ $< -lbpf

$(TARGET)_inline: $(USER_SRC) $(TARGET)_inline.bpf.skel.h
	gcc -g -O2 -DSKEL_H='"$(TARGET)_inline.bpf.skel.h"' -o $@ $< -lbpf


clean:
	rm -f $(TARGET) $(TARGET)_inline *.bpf.o *.bpf.skel.h $(FLAGS_FILE)
