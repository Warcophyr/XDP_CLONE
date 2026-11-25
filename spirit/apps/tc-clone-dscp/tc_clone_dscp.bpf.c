// SPDX-License-Identifier: GPL-2.0
// V1: the SPIRIT mechanism, bpf_clone_redirect() in TC, one DSCP per copy.
//
// Attached on clsact *ingress* of the one NIC (SPIRIT duplicates on egress of
// skbs that already exist; ingress also pays the RX skb, see README). For
// every active path but the lowest: mark, then clone to egress of the same
// interface. Last, mark the original with the lowest path and redirect it.
// bpf_clone_redirect() makes the original's head private again after cloning
// (bpf_try_make_head_writable), so a later mark does not reach a copy already
// sent; check_dscp.py verifies that on the wire.
//
// After the first helper call the packet pointers are gone, so everything
// past the parse uses bpf_skb_load_bytes / bpf_skb_store_bytes at fixed
// offsets.
#include "spirit.h"
#include <linux/pkt_cls.h>
#include <stddef.h>

#define IP_OFF ETH_HLEN
#define TOS_OFF (IP_OFF + offsetof(struct iphdr, tos))
#define CHECK_OFF (IP_OFF + offsetof(struct iphdr, check))

static __always_inline int set_dscp_tc(struct __sk_buff *skb, __u32 path) {
  __u16 old, new;
  __u8 tos;

  if (bpf_skb_load_bytes(skb, IP_OFF, &old, sizeof(old)) < 0)
    return -1;
  new = old;
  tos = (__u8)((path << 2) | (((__u8 *)&old)[1] & 0x3));
  ((__u8 *)&new)[1] = tos;
  if (new == old)
    return 0;
  if (bpf_skb_store_bytes(skb, TOS_OFF, &tos, sizeof(tos), 0) < 0)
    return -1;
  return bpf_l3_csum_replace(skb, CHECK_OFF, old, new, sizeof(new));
}

SEC("tc")
int tc_clone_dscp(struct __sk_buff *skb) {
  void *data = (void *)(long)skb->data;
  void *data_end = (void *)(long)skb->data_end;
  struct ethhdr *eth;
  struct iphdr *iph;
  struct udphdr *udph;

  if (parse_eth_ipv4_udp(data, data_end, &eth, &iph, &udph) < 0) {
    bump_stat(STAT_PARSE_FAIL);
    return TC_ACT_OK;
  }

  __u32 ifindex = skb->ifindex;

  if (is_probe(udph)) {
    bump_stat(STAT_PROBE);
    return bpf_redirect(ifindex, 0);
  }

  __u8 mask = policy_mask(iph->daddr);
  if (mask_is_off(mask)) {
    bump_stat(STAT_OFF);
    return bpf_redirect(ifindex, 0);
  }
  bump_stat(STAT_ORIG);

  __u32 first = nth_active_path(mask, 0);

  /* Copies, highest path first; the lowest active path is the original's. */
#pragma unroll
  for (int b = MAX_PATHS - 1; b >= 0; b--) {
    __u32 path = b + 1;
    if (!((mask >> b) & 1) || path == first)
      continue;
    if (set_dscp_tc(skb, path) < 0)
      return TC_ACT_SHOT;
    if (bpf_clone_redirect(skb, ifindex, 0) == 0)
      bump_stat(STAT_PATH(path));
  }

  if (set_dscp_tc(skb, first) < 0)
    return TC_ACT_SHOT;
  bump_stat(STAT_PATH(first));
  return bpf_redirect(ifindex, 0);
}

char LICENSE[] SEC("license") = "GPL";
