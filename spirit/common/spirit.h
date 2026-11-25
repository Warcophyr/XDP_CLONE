/* SPDX-License-Identifier: GPL-2.0 */
/*
 * Shared bits of the SPIRIT-style duplicators (see spirit/idea.md).
 *
 * Policy, as in SPIRIT: dup_policy maps an IPv4 destination to an 8-bit path
 * bitmask, bit k set => path k+1 active. 0x00 and 0xff both mean "duplication
 * off" (0xff is SPIRIT's deactivation command). A destination that is not in
 * the map gets default_mask, which the loader sets from the copy count, so the
 * benchmark profiles (10k random destinations) work without 10k entries while
 * every packet still pays SPIRIT's hash lookup.
 *
 * Paths: the original leaves on the lowest active path, copy i (1-based, as
 * XDP_CLONE numbers them) on the i-th active path after that one. The path
 * index goes into the DSCP field. Addresses are never rewritten: the frames go
 * back to the generator as they came, like every app in microbenchmark/.
 */
#ifndef SPIRIT_H
#define SPIRIT_H

#include <linux/bpf.h>

#include <bpf/bpf_endian.h>
#include <bpf/bpf_helpers.h>
#include <linux/if_ether.h>
#include <linux/in.h>
#include <linux/ip.h>
#include <linux/udp.h>

/* XDP_CLONE action encoding (microbenchmark/apps/xdp-clone/xdp_clone.bpf.c). */
#define __XDP_CLONE_PASS 5
#define __XDP_CLONE_TX 6
#define XDP_CLONE_PASS(num_copy)                                               \
  (((int)(num_copy) << 5) | (int)__XDP_CLONE_PASS)
#define XDP_CLONE_TX(num_copy) (((int)(num_copy) << 5) | (int)__XDP_CLONE_TX)

#define MAX_PATHS 8 /* u8 mask: at most 7 copies */

/* Latency probe: bounced back untouched and never cloned (profiles/clonlat.py). */
#define UDP_PORT_PROBE 8902

/* stats slots */
#define STAT_ORIG 0     /* packets that went through the policy, duplicated or not */
#define STAT_PATH(p) (p) /* frames emitted on path p, 1..MAX_PATHS */
#define STAT_PARSE_FAIL 9
#define STAT_OFF 10   /* packets with duplication off (mask 0 / 0xff) */
#define STAT_BAD_IDX 11 /* copy index with no matching active path */
#define STAT_PROBE 12
#define STAT_MAX 16

struct {
  __uint(type, BPF_MAP_TYPE_HASH);
  __uint(max_entries, 1024);
  __type(key, __u32);  /* IPv4 destination, network order */
  __type(value, __u8); /* path bitmask */
} dup_policy SEC(".maps");

struct {
  __uint(type, BPF_MAP_TYPE_PERCPU_ARRAY);
  __uint(max_entries, STAT_MAX);
  __type(key, __u32);
  __type(value, __u64);
} stats SEC(".maps");

/* Mask for destinations not in dup_policy; set by the loader. */
__u8 default_mask = 0x1f;

/* Bounce UDP_PORT_PROBE uncloned (loader --probe). Off by default: the zipf
 * throughput profile has a flow on that port, which every other app clones. */
__u8 probe_bypass = 0;

static __always_inline int is_probe(struct udphdr *udph) {
  return probe_bypass && udph->dest == bpf_htons(UDP_PORT_PROBE);
}

static __always_inline void bump_stat(__u32 slot) {
  __u64 *v = bpf_map_lookup_elem(&stats, &slot);
  if (v)
    *v += 1;
}

static __always_inline __u8 policy_mask(__u32 daddr) {
  __u8 *m = bpf_map_lookup_elem(&dup_policy, &daddr);
  return m ? *m : default_mask;
}

static __always_inline int mask_is_off(__u8 mask) {
  return mask == 0x00 || mask == 0xff;
}

static __always_inline __u32 popcount8(__u8 m) {
  __u32 c = 0;
#pragma unroll
  for (int b = 0; b < MAX_PATHS; b++)
    c += (m >> b) & 1;
  return c;
}

/* Path (1..8) of the k-th active bit of @mask, k = 0 being the lowest; 0 if
 * the mask has fewer than k+1 bits set. */
static __always_inline __u32 nth_active_path(__u8 mask, __u32 k) {
  __u32 seen = 0, path = 0;
#pragma unroll
  for (int b = 0; b < MAX_PATHS; b++) {
    if ((mask >> b) & 1) {
      if (seen == k && !path)
        path = b + 1;
      seen++;
    }
  }
  return path;
}

/* Bounds-checked Eth/IPv4/UDP parse. Returns 0 on success. */
static __always_inline int parse_eth_ipv4_udp(void *data, void *data_end,
                                              struct ethhdr **eth,
                                              struct iphdr **iph,
                                              struct udphdr **udph) {
  struct ethhdr *e = data;
  if ((void *)(e + 1) > data_end)
    return -1;
  if (e->h_proto != bpf_htons(ETH_P_IP))
    return -1;

  struct iphdr *ip = (void *)(e + 1);
  if ((void *)(ip + 1) > data_end)
    return -1;
  if (ip->ihl < 5 || ip->protocol != IPPROTO_UDP)
    return -1;

  struct udphdr *u = (void *)ip + ip->ihl * 4;
  if ((void *)(u + 1) > data_end)
    return -1;

  *eth = e;
  *iph = ip;
  *udph = u;
  return 0;
}

static __always_inline __u16 csum_fold32(__u32 sum) {
  sum = (sum & 0xffff) + (sum >> 16);
  sum = (sum & 0xffff) + (sum >> 16);
  return (__u16)sum;
}

/*
 * Write DSCP = @path, keep ECN, and fix the IPv4 checksum incrementally
 * (RFC 1624, HC' = ~(~HC + ~m + m')) over the 16-bit word holding
 * version/ihl and tos. The write is absolute and the update starts from the
 * header as it is now, so it is right whether a copy was taken before or
 * after the original was marked.
 */
static __always_inline void set_dscp(struct iphdr *iph, __u32 path) {
  __u16 *word = (__u16 *)iph;
  __u16 old = *word;
  __u8 tos = (__u8)((path << 2) | (iph->tos & 0x3));

  if (tos == iph->tos)
    return;
  iph->tos = tos;
  __u16 new = *word;

  __u32 sum = (__u16)~iph->check;
  sum += (__u16)~old;
  sum += new;
  iph->check = ~csum_fold32(sum);
}

#endif /* SPIRIT_H */
