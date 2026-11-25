#include <bpf/bpf.h>
#include <bpf/libbpf.h>
#include <net/if.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <sys/resource.h>
#include <unistd.h>
#include "xdp_bpf_f_broadcast.bpf.skel.h"

/* Must match MAX_CLONES in the BPF program, whose tx_ports holds one slot more
 * (the original is one of the frames BPF_F_BROADCAST emits). */
#define MAX_CLONES 64

int if_index;
int n_clone = 4;
struct xdp_bpf_f_broadcast_bpf *xdp_bpf_f_broadcast;
volatile sig_atomic_t stop;

void sig_handler(int sig) { stop = 1; }

void bump_memlock_rlimit(void) {
  struct rlimit rlim_new = {
      .rlim_cur = RLIM_INFINITY,
      .rlim_max = RLIM_INFINITY,
  };

  if (setrlimit(RLIMIT_MEMLOCK, &rlim_new)) {
    fprintf(stderr, "Failed to increase RLIMIT_MEMLOCK limit!\n");
    exit(1);
  }
}

int main(int argc, char **argv) {
  int err;
  if (argc < 2) {
    fprintf(stderr, "Usage: %s <ifname> [n clones]\n", argv[0]);
    return 1;
  }

  if_index = if_nametoindex(argv[1]);
  if (!if_index) {
    fprintf(stderr, "Failed to get ifindex of %s\n", argv[1]);
    return 1;
  }

  if (argc == 3)
    n_clone = atoi(argv[2]);
  if (n_clone < 0 || n_clone > MAX_CLONES) {
    fprintf(stderr, "n clones must be in [0, %d]\n", MAX_CLONES);
    return 1;
  }

  bump_memlock_rlimit();

  /* open -> set globals -> load, so n_clone is in place before the program runs
   */
  xdp_bpf_f_broadcast = xdp_bpf_f_broadcast_bpf__open();
  if (!xdp_bpf_f_broadcast) {
    fprintf(stderr, "Failed to open BPF object\n");
    return 1;
  }
  xdp_bpf_f_broadcast->data->n_clone = n_clone;
  if (xdp_bpf_f_broadcast_bpf__load(xdp_bpf_f_broadcast)) {
    fprintf(stderr, "Failed to load BPF object\n");
    xdp_bpf_f_broadcast_bpf__destroy(xdp_bpf_f_broadcast);
    return 1;
  }

  /* One slot per frame -- the original and its n_clone copies -- all pointing
   * at the same egress interface, so the wire sees n_clone + 1 frames like
   * XDP_CLONE_TX(n_clone). n_clone == 0 leaves the map empty: the program then
   * returns a plain XDP_TX and never looks at it.
   * Must be filled BEFORE attaching: an empty devmap drops the packet. */
  __u32 slots = n_clone ? (__u32)n_clone + 1 : 0;
  int map_fd = bpf_map__fd(xdp_bpf_f_broadcast->maps.tx_ports);
  for (__u32 i = 0; i < slots; i++) {
    if (bpf_map_update_elem(map_fd, &i, &if_index, BPF_ANY)) {
      perror("tx_ports update");
      xdp_bpf_f_broadcast_bpf__destroy(xdp_bpf_f_broadcast);
      return 1;
    }
  }

  err = bpf_xdp_attach(
      if_index, bpf_program__fd(xdp_bpf_f_broadcast->progs.xdp_bpf_f_broadcast),
      0, NULL);
  if (err) {
    fprintf(stderr, "Failed to attach BPF program\n");
    xdp_bpf_f_broadcast_bpf__destroy(xdp_bpf_f_broadcast);
    return 1;
  }
  printf("BPF program attached (%d copies, %u devmap slots)\n", n_clone, slots);
  fflush(stdout);

  signal(SIGINT, sig_handler);
  signal(SIGTERM, sig_handler);

  while (!stop)
    pause(); /* instead of a busy loop pinning a CPU */

  bpf_xdp_detach(if_index, 0, NULL);
  xdp_bpf_f_broadcast_bpf__destroy(xdp_bpf_f_broadcast);
  return 0;
}