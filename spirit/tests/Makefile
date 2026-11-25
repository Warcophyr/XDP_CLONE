V2 := ../apps/xdp-clone-dscp

.PHONY: all run clean

all: test_run

$(V2)/xdp_clone_dscp.bpf.skel.h:
	$(MAKE) -C $(V2)

test_run: test_run.c $(V2)/xdp_clone_dscp.bpf.skel.h ../common/loader_util.h
	gcc -g -O2 -Wall -I../common -I$(V2) -o $@ $< -lbpf

run: test_run
	sudo ./test_run

clean:
	rm -f test_run
