// SPDX-License-Identifier: GPL-2.0
// V2: SPIRIT duplication with XDP_CLONE_TX(n), one DSCP per copy.
//
// The original is marked with its path and asks for n = popcount(mask) - 1
// copies. The driver copies the original's page *after* this program ran on it
// and re-runs the program on every copy with the copy index (1..n) in the 4
// bytes of data_meta; each copy re-marks itself with its own path. Both writes
// are absolute, so the result does not depend on when the copy was taken.
#include "spirit.h"

/* Debug (loader --no-copy-mark): copies skip their own marking, so what they
 * carry on the wire is whatever the driver copied -- the original's DSCP if
 * the page is copied after the verdict, the generator's tos if before. Only
 * check_dscp.py's copy-semantics case sets it. */
__u8 copy_mark = 1;

static __always_inline int handle_copy(struct xdp_md *ctx, __u32 idx) {
  void *data = (void *)(long)ctx->data;
  void *data_end = (void *)(long)ctx->data_end;
  struct ethhdr *eth;
  struct iphdr *iph;
  struct udphdr *udph;

  if (parse_eth_ipv4_udp(data, data_end, &eth, &iph, &udph) < 0) {
    bump_stat(STAT_PARSE_FAIL);
    return XDP_DROP;
  }

  /* daddr is never rewritten, so the copy sees the same policy entry. */
  __u8 mask = policy_mask(iph->daddr);
  __u32 path = idx < MAX_PATHS ? nth_active_path(mask, idx) : 0;
  if (!path) {
    /* The policy changed between the original and this copy. */
    bump_stat(STAT_BAD_IDX);
    return XDP_DROP;
  }

  if (copy_mark)
    set_dscp(iph, path);
  bump_stat(STAT_PATH(path));
  return XDP_TX;
}

SEC("xdp")
int xdp_clone_dscp(struct xdp_md *ctx) {
  /* The shape the XDP_CLONE verifier patch accepts: the data_meta check comes
   * first, with sizeof() so it is done in 64 bits, and XDP_CLONE_TX is only
   * returned where it failed (no nested clones). */
  if (ctx->data_meta + sizeof(__u32) <= ctx->data) {
    void *data_meta = (void *)(long)ctx->data_meta;
    __u32 idx = *(__u32 *)data_meta;
    return handle_copy(ctx, idx);
  }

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

  __u8 mask = policy_mask(iph->daddr);
  if (mask_is_off(mask)) {
    bump_stat(STAT_OFF);
    return XDP_TX;
  }

  __u32 first = nth_active_path(mask, 0);
  set_dscp(iph, first);
  bump_stat(STAT_ORIG);
  bump_stat(STAT_PATH(first));

  __u32 n = popcount8(mask) - 1;
  /* One path only: a plain XDP_TX, not XDP_CLONE_TX(0), as in xdp-clone. */
  if (n == 0)
    return XDP_TX;
  return XDP_CLONE_TX(n);
}

char LICENSE[] SEC("license") = "GPL";
