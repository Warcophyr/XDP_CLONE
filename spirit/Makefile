APPS := apps/xdp-clone-dscp apps/tc-clone-dscp apps/devmap-dscp

.PHONY: all clean test smoke $(APPS)

all: $(APPS)
	$(MAKE) -C tests

$(APPS):
	$(MAKE) -C $@

test: all
	sudo tests/test_run

smoke: all
	sudo python3 tests/veth_smoke.py

clean:
	for d in $(APPS) tests; do $(MAKE) -C $$d clean; done
