// SPDX-License-Identifier: GPL-2.0
// V2 loader: XDP_CLONE_TX + per-copy DSCP.
// Usage: <ifname> [n] [--mask 0xNN] [--probe] [--no-copy-mark]
//   --no-copy-mark  debug: copies are not re-marked (see the BPF source)
#include <bpf/bpf.h>
#include <bpf/libbpf.h>
#include <signal.h>
#include <unistd.h>

#include "loader_util.h"
#include "xdp_clone_dscp.bpf.skel.h"

static volatile sig_atomic_t stop;
static void sig_handler(int sig) { (void)sig; stop = 1; }

int main(int argc, char **argv) {
  struct spirit_args a;
  struct xdp_clone_dscp_bpf *skel;
  int copy_mark = 1, nargc = 0;

  for (int i = 0; i < argc; i++) {
    if (!strcmp(argv[i], "--no-copy-mark"))
      copy_mark = 0;
    else
      argv[nargc++] = argv[i];
  }
  if (spirit_parse_args(nargc, argv, &a))
    return 1;
  spirit_bump_memlock();

  skel = xdp_clone_dscp_bpf__open();
  if (!skel) {
    fprintf(stderr, "Failed to open BPF object\n");
    return 1;
  }
  skel->data->default_mask = (__u8)a.mask;
  skel->bss->probe_bypass = (__u8)a.probe;
  skel->data->copy_mark = (__u8)copy_mark;
  if (xdp_clone_dscp_bpf__load(skel)) {
    fprintf(stderr, "Failed to load BPF object\n");
    xdp_clone_dscp_bpf__destroy(skel);
    return 1;
  }

  if (bpf_xdp_attach(a.ifindex, bpf_program__fd(skel->progs.xdp_clone_dscp), 0,
                     NULL)) {
    fprintf(stderr, "Failed to attach BPF program\n");
    xdp_clone_dscp_bpf__destroy(skel);
    return 1;
  }
  printf("BPF program attached (xdp-clone-dscp, mask 0x%02x, %d copies%s)\n",
         a.mask, a.n_copies, copy_mark ? "" : ", copies NOT re-marked");
  fflush(stdout);

  signal(SIGINT, sig_handler);
  signal(SIGTERM, sig_handler);
  while (!stop)
    pause();

  bpf_xdp_detach(a.ifindex, 0, NULL);
  xdp_clone_dscp_bpf__destroy(skel);
  return 0;
}
