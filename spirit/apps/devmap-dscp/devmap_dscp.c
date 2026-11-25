// SPDX-License-Identifier: GPL-2.0
// V3 loader: devmap + BPF_F_BROADCAST, same ifindex in every slot.
// Usage: <ifname> [n] [--mask 0xNN] [--skb] [--per-slot]
//   --skb       attach in generic mode (veth smoke test); default native
//   --per-slot  one egress program per slot (shows the shared-device limit,
//               see the BPF source); default: one rotating egress program
#include <bpf/bpf.h>
#include <bpf/libbpf.h>
#include <linux/if_link.h>
#include <signal.h>
#include <unistd.h>

#include "loader_util.h"
#include "devmap_dscp.bpf.skel.h"

static volatile sig_atomic_t stop;
static void sig_handler(int sig) { (void)sig; stop = 1; }

static struct bpf_program *egress_prog(struct devmap_dscp_bpf *s, int path) {
  struct bpf_program *progs[SPIRIT_MAX_PATHS] = {
      s->progs.dscp_path_1, s->progs.dscp_path_2, s->progs.dscp_path_3,
      s->progs.dscp_path_4, s->progs.dscp_path_5, s->progs.dscp_path_6,
      s->progs.dscp_path_7, s->progs.dscp_path_8,
  };
  return progs[path - 1];
}

int main(int argc, char **argv) {
  struct spirit_args a;
  struct devmap_dscp_bpf *skel;
  __u32 xdp_flags = XDP_FLAGS_DRV_MODE;
  int per_slot = 0;
  int nargc = 0;

  /* strip --skb before the common parser sees it */
  for (int i = 0; i < argc; i++) {
    if (!strcmp(argv[i], "--skb"))
      xdp_flags = XDP_FLAGS_SKB_MODE;
    else if (!strcmp(argv[i], "--per-slot"))
      per_slot = 1;
    else
      argv[nargc++] = argv[i];
  }
  if (spirit_parse_args(nargc, argv, &a))
    return 1;
  spirit_bump_memlock();

  skel = devmap_dscp_bpf__open();
  if (!skel) {
    fprintf(stderr, "Failed to open BPF object\n");
    return 1;
  }
  skel->data->default_mask = (__u8)a.mask;
  skel->bss->probe_bypass = (__u8)a.probe;
  if (devmap_dscp_bpf__load(skel)) {
    fprintf(stderr, "Failed to load BPF object\n");
    devmap_dscp_bpf__destroy(skel);
    return 1;
  }

  /* One slot per active path of the default mask, all on this interface.
   * Must be filled before attaching: an empty devmap drops the packet. */
  int map_fd = bpf_map__fd(skel->maps.tx_ports);
  int slots = 0;
  if (a.mask != 0 && a.mask != 0xff) {
    for (int path = 1; path <= SPIRIT_MAX_PATHS; path++) {
      if (!((a.mask >> (path - 1)) & 1))
        continue;
      __u32 key = path - 1;
      struct bpf_devmap_val val = {
          .ifindex = a.ifindex,
          .bpf_prog.fd = bpf_program__fd(per_slot ? egress_prog(skel, path)
                                                  : skel->progs.dscp_rotate),
      };
      if (bpf_map_update_elem(map_fd, &key, &val, BPF_ANY)) {
        perror("tx_ports update (egress program per slot)");
        devmap_dscp_bpf__destroy(skel);
        return 1;
      }
      slots++;
    }
  }

  if (bpf_xdp_attach(a.ifindex, bpf_program__fd(skel->progs.devmap_dscp),
                     xdp_flags, NULL)) {
    fprintf(stderr, "Failed to attach BPF program\n");
    devmap_dscp_bpf__destroy(skel);
    return 1;
  }
  printf("BPF program attached (devmap-dscp, mask 0x%02x, %d copies, %d "
         "slots, %s, %s)\n",
         a.mask, a.n_copies, slots,
         xdp_flags == XDP_FLAGS_SKB_MODE ? "generic" : "native",
         per_slot ? "per-slot egress" : "rotating egress");
  fflush(stdout);

  signal(SIGINT, sig_handler);
  signal(SIGTERM, sig_handler);
  while (!stop)
    pause();

  bpf_xdp_detach(a.ifindex, xdp_flags, NULL);
  devmap_dscp_bpf__destroy(skel);
  return 0;
}
