// SPDX-License-Identifier: GPL-2.0
// V1 loader: TC clsact ingress + bpf_clone_redirect, per-copy DSCP.
// Usage: <ifname> [n] [--mask 0xNN]
#include <bpf/bpf.h>
#include <bpf/libbpf.h>
#include <errno.h>
#include <signal.h>
#include <unistd.h>

#include "loader_util.h"
#include "tc_clone_dscp.bpf.skel.h"

static volatile sig_atomic_t stop;
static void sig_handler(int sig) { (void)sig; stop = 1; }

int main(int argc, char **argv) {
  struct spirit_args a;
  struct tc_clone_dscp_bpf *skel;
  int err, ret = 1;

  if (spirit_parse_args(argc, argv, &a))
    return 1;
  spirit_bump_memlock();

  skel = tc_clone_dscp_bpf__open();
  if (!skel) {
    fprintf(stderr, "Failed to open BPF object\n");
    return 1;
  }
  skel->data->default_mask = (__u8)a.mask;
  skel->bss->probe_bypass = (__u8)a.probe;
  if (tc_clone_dscp_bpf__load(skel)) {
    fprintf(stderr, "Failed to load BPF object\n");
    goto out_destroy;
  }

  LIBBPF_OPTS(bpf_tc_hook, hook, .ifindex = a.ifindex,
              .attach_point = BPF_TC_INGRESS);
  LIBBPF_OPTS(bpf_tc_opts, opts, .handle = 1, .priority = 1,
              .flags = BPF_TC_F_REPLACE,
              .prog_fd = bpf_program__fd(skel->progs.tc_clone_dscp));

  err = bpf_tc_hook_create(&hook);
  if (err && err != -EEXIST) {
    fprintf(stderr, "Failed to create TC hook: %d\n", err);
    goto out_destroy;
  }
  err = bpf_tc_attach(&hook, &opts);
  if (err) {
    fprintf(stderr, "Failed to attach TC program: %d\n", err);
    goto out_hook;
  }
  printf("TC BPF program attached (tc-clone-dscp, mask 0x%02x, %d copies)\n",
         a.mask, a.n_copies);
  fflush(stdout);

  signal(SIGINT, sig_handler);
  signal(SIGTERM, sig_handler);
  while (!stop)
    pause();

  opts.flags = opts.prog_fd = opts.prog_id = 0;
  bpf_tc_detach(&hook, &opts);
  ret = 0;
out_hook:
  bpf_tc_hook_destroy(&hook);
out_destroy:
  tc_clone_dscp_bpf__destroy(skel);
  return ret;
}
