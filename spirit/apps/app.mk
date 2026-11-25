# Shared rules for the spirit apps; each app Makefile sets TARGET and includes
# this. Same build as microbenchmark/apps, plus the common headers.
COMMON := $(abspath $(dir $(lastword $(MAKEFILE_LIST)))/../common)

BPF_SRC := $(TARGET).bpf.c
BPF_OBJ := $(TARGET).bpf.o
SKEL := $(TARGET).bpf.skel.h
USER_SRC := $(TARGET).c

.PHONY: all clean

all: $(TARGET)

$(BPF_OBJ): $(BPF_SRC) $(COMMON)/spirit.h
	clang -g -O2 --target=bpf -I$(COMMON) -c $< -o $@

$(SKEL): $(BPF_OBJ)
	bpftool gen skeleton $< > $@

$(TARGET): $(USER_SRC) $(SKEL) $(COMMON)/loader_util.h
	gcc -g -O2 -I$(COMMON) -o $@ $< -lbpf

clean:
	rm -f $(TARGET) $(BPF_OBJ) $(SKEL)
