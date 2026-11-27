# The socket baseline of repbench: the replicator as an application would write
# it -- recvmmsg, then one sendmmsg to all N. It started as Jasper's socket
# proxy (removed 25-11-2026, Onyx took its place) and is a generic replicator.
CC := gcc

sockproxy: sockproxy.c
	$(CC) -O2 -Wall -pthread -o $@ $<

clean:
	rm -f sockproxy
