/* SPDX-License-Identifier: GPL-2.0 */
/* The same replication node at the TC ingress hook, with bpf_clone_redirect().
 *
 * Same maps, same lookup, same split horizon and the same outer-header rewrite
 * as vrep.bpf.c; only the mechanism differs. It is the paper's TC baseline
 * applied to this use case: an sk_buff for the frame, and per copy a clone
 * redirected to the egress of the same device. bpf_clone_redirect() unclones
 * the original after every clone (bpf_try_make_head_writable()), so with a
 * linear frame each copy also costs a copy of the linear data.
 */
#include <linux/bpf.h>
#include <linux/if_ether.h>
#include <linux/in.h>
#include <linux/ip.h>
#include <linux/pkt_cls.h>
#include <linux/udp.h>

#include <bpf/bpf_endian.h>
#include <bpf/bpf_helpers.h>

#include "vrep_common.h"

struct {
  __uint(type, BPF_MAP_TYPE_HASH);
  __type(key, __u32);
  __type(value, struct vrep_flood);
  __uint(max_entries, VREP_MAX_VNIS);
} flood SEC(".maps");

struct {
  __uint(type, BPF_MAP_TYPE_ARRAY);
  __type(key, __u32);
  __type(value, struct vrep_cfg);
  __uint(max_entries, 1);
} cfg SEC(".maps");

struct {
  __uint(type, BPF_MAP_TYPE_PERCPU_ARRAY);
  __type(key, __u32);
  __type(value, __u64);
  __uint(max_entries, 4);
} stats SEC(".maps");

enum { ST_FRAMES, ST_COPIES, ST_NO_VNI, ST_ERR };

static __always_inline void count(__u32 k, __u64 n) {
  __u64 *v = bpf_map_lookup_elem(&stats, &k);
  if (v) *v += n;
}

static __always_inline __u16 ip_checksum(struct iphdr *ip) {
  __u32 sum = 0;
  __u16 *w = (__u16 *)ip;

#pragma unroll
  for (int i = 0; i < 10; i++) {
    if (i == 5) continue;
    sum += bpf_ntohs(w[i]);
  }
  while (sum >> 16) sum = (sum & 0xFFFF) + (sum >> 16);
  return bpf_htons(~sum);
}

#define IP_OFF ((int)sizeof(struct ethhdr))
#define UDP_OFF (IP_OFF + (int)sizeof(struct iphdr))
#define VX_OFF (UDP_OFF + (int)sizeof(struct udphdr))
#define NEED (VX_OFF + (int)sizeof(struct vxlan_h))

struct loop_ctx {
  struct __sk_buff *skb;
  struct vrep_flood *f;
  struct vrep_cfg *c;
  struct iphdr ih;
  __u32 leaf;
  __u32 outs;
};

/* One copy: rewrite the outer header through bpf_skb_store_bytes() from the
 * copy on the stack, then clone it out of the egress of the same device.
 */
static long one_copy(__u64 i, void *data) {
  struct loop_ctx *lc = data;
  struct vrep_vtep *t;
  __u8 macs[2 * ETH_ALEN];
  __u16 zero16 = 0;

  if (i >= lc->f->n || i >= VREP_MAX_VTEPS) return 1;
  t = &lc->f->v[i];
  if (t->addr == lc->leaf) return 0; /* split horizon */

  __builtin_memcpy(macs, t->eth, ETH_ALEN);
  __builtin_memcpy(macs + ETH_ALEN, lc->c->self_mac, ETH_ALEN);
  lc->ih.daddr = t->addr;
  lc->ih.check = ip_checksum(&lc->ih);

  if (bpf_skb_store_bytes(lc->skb, 0, macs, sizeof(macs), 0) ||
      bpf_skb_store_bytes(lc->skb, IP_OFF + __builtin_offsetof(struct iphdr, check),
                          &lc->ih.check, 2, 0) ||
      bpf_skb_store_bytes(lc->skb, IP_OFF + __builtin_offsetof(struct iphdr, daddr),
                          &lc->ih.daddr, 4, 0) ||
      bpf_skb_store_bytes(lc->skb, UDP_OFF + __builtin_offsetof(struct udphdr, check),
                          &zero16, 2, 0))
    return 1;

  bpf_clone_redirect(lc->skb, lc->skb->ifindex, 0);
  lc->outs++;
  return 0;
}

SEC("tc")
int vrep_tc(struct __sk_buff *skb) {
  struct vrep_flood *f;
  struct vrep_cfg *c;
  struct ethhdr *eth;
  struct iphdr *ip;
  struct udphdr *udp;
  struct vxlan_h *vx;
  void *data, *data_end;
  __u32 zero = 0, vni, leaf;

  c = bpf_map_lookup_elem(&cfg, &zero);
  if (!c) return TC_ACT_OK;

  if (bpf_skb_pull_data(skb, NEED)) return TC_ACT_OK;
  data = (void *)(long)skb->data;
  data_end = (void *)(long)skb->data_end;
  if (data + NEED > data_end) return TC_ACT_OK;

  eth = data;
  if (eth->h_proto != bpf_htons(ETH_P_IP)) return TC_ACT_OK;
  ip = data + IP_OFF;
  if (ip->ihl != 5 || ip->protocol != IPPROTO_UDP) return TC_ACT_OK;
  udp = data + UDP_OFF;
  if (ip->daddr != c->self_ip || udp->dest != c->port) return TC_ACT_OK;
  vx = data + VX_OFF;
  if (!(vx->flags & VXLAN_FLAG_VNI)) return TC_ACT_OK;

  vni = ((__u32)vx->vni[0] << 16) | ((__u32)vx->vni[1] << 8) | vx->vni[2];
  f = bpf_map_lookup_elem(&flood, &vni);
  if (!f) {
    count(ST_NO_VNI, 1);
    return TC_ACT_SHOT;
  }
  leaf = ip->saddr;

  struct loop_ctx lc = {.skb = skb, .f = f, .c = c, .leaf = leaf};
  __builtin_memcpy(&lc.ih, ip, sizeof(lc.ih));

  /* bpf_loop() and not a bounded loop: the verifier walks a bounded loop
   * once per round, and sixty-odd rounds of clone + rewrite exhaust its
   * instruction budget. The callback is verified once.
   */
  bpf_loop(VREP_MAX_VTEPS, one_copy, &lc, 0);

  count(ST_FRAMES, 1);
  count(ST_COPIES, lc.outs ? lc.outs - 1 : 0);
  return TC_ACT_SHOT;
}

char LICENSE[] SEC("license") = "GPL";
