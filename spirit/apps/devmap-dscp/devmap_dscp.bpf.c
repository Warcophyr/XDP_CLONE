// SPDX-License-Identifier: GPL-2.0
// V3: the stock-kernel alternative. A devmap whose slots all hold the same
// ifindex and bpf_redirect_map(..., BPF_F_BROADCAST) on ingress. Every
// populated slot gets its own frame (xdpf_clone() per slot, the original for
// the last one). Two ways to mark them, chosen by the loader:
//
// --per-slot  slot k-1 carries egress program dscp_path_k. The obvious design,
//             and it does NOT work when the slots share a device: the per-CPU
//             bulk queue is per *device* and bq_enqueue() records the egress
//             program of the first frame queued, so in native mode every copy
//             runs slot 0's program (all frames get the lowest path). In
//             generic mode the copies are skb_clone()s sharing the data, and
//             the last egress program to run wins. Kept to show the limit.
//
// default     every slot carries dscp_rotate: one program, which hands out the
//             paths of default_mask in turn from a per-CPU counter. Correct
//             because broadcast queues the n+1 frames of a packet back to back
//             and the bulk queue flushes them in order, and any n+1
//             consecutive turns of the counter are n+1 distinct paths, so a
//             frame lost before the egress program costs that packet one path
//             and does not misalign the ones after it. Only default_mask is
//             honoured: broadcast has no
//             per-packet slot selection, so per-destination masks do not
//             apply to this variant.
#include "spirit.h"

struct {
  __uint(type, BPF_MAP_TYPE_PERCPU_ARRAY);
  __uint(max_entries, 1);
  __type(key, __u32);
  __type(value, __u32);
} rotate SEC(".maps");

struct {
  __uint(type, BPF_MAP_TYPE_DEVMAP);
  __uint(max_entries, MAX_PATHS);
  __type(key, __u32);
  __type(value, struct bpf_devmap_val);
} tx_ports SEC(".maps");

SEC("xdp")
int devmap_dscp(struct xdp_md *ctx) {
  void *data = (void *)(long)ctx->data;
  void *data_end = (void *)(long)ctx->data_end;
  struct ethhdr *eth;
  struct iphdr *iph;
  struct udphdr *udph;

  if (parse_eth_ipv4_udp(data, data_end, &eth, &iph, &udph) < 0) {
    bump_stat(STAT_PARSE_FAIL);
    return XDP_PASS;
  }

  if (is_probe(udph)) {
    bump_stat(STAT_PROBE);
    return XDP_TX;
  }

  /* Lookup kept so every variant pays SPIRIT's hash lookup; see above for
   * why only default_mask decides the fan-out here. */
  __u8 mask = policy_mask(iph->daddr);
  (void)mask;
  mask = default_mask;
  if (mask_is_off(mask)) {
    bump_stat(STAT_OFF);
    return XDP_TX;
  }
  bump_stat(STAT_ORIG);

  /* One path: no broadcast, mark and bounce, as V2 does. */
  if (popcount8(mask) == 1) {
    __u32 path = nth_active_path(mask, 0);
    set_dscp(iph, path);
    bump_stat(STAT_PATH(path));
    return XDP_TX;
  }

  /* No BPF_F_EXCLUDE_INGRESS: the copies leave where the packet came in. */
  return bpf_redirect_map(&tx_ports, 0, BPF_F_BROADCAST);
}

static __always_inline int egress_mark(struct xdp_md *ctx, __u32 path) {
  void *data = (void *)(long)ctx->data;
  void *data_end = (void *)(long)ctx->data_end;
  struct ethhdr *eth;
  struct iphdr *iph;
  struct udphdr *udph;

  if (parse_eth_ipv4_udp(data, data_end, &eth, &iph, &udph) < 0)
    return XDP_DROP;
  set_dscp(iph, path);
  bump_stat(STAT_PATH(path));
  return XDP_PASS; /* devmap egress: XDP_PASS transmits */
}

SEC("xdp/devmap")
int dscp_rotate(struct xdp_md *ctx) {
  __u32 zero = 0;
  __u32 *ctr = bpf_map_lookup_elem(&rotate, &zero);
  __u8 mask = default_mask;
  __u32 paths = popcount8(mask);

  if (!ctr || !paths)
    return XDP_DROP;
  __u32 k = *ctr;
  *ctr = k + 1 >= paths ? 0 : k + 1;
  __u32 path = nth_active_path(mask, k);
  if (!path)
    return XDP_DROP;
  return egress_mark(ctx, path);
}

#define EGRESS_PROG(k)                                                         \
  SEC("xdp/devmap")                                                            \
  int dscp_path_##k(struct xdp_md *ctx) { return egress_mark(ctx, k); }

EGRESS_PROG(1)
EGRESS_PROG(2)
EGRESS_PROG(3)
EGRESS_PROG(4)
EGRESS_PROG(5)
EGRESS_PROG(6)
EGRESS_PROG(7)
EGRESS_PROG(8)

char LICENSE[] SEC("license") = "GPL";
