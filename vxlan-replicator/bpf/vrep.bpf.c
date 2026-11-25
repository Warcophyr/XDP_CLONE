/* SPDX-License-Identifier: GPL-2.0 */
/* A VXLAN replication node -- the AR-REPLICATOR of RFC 9574 -- in XDP.
 *
 * A leaf VTEP that has a broadcast, unknown-unicast or multicast frame to flood
 * sends it once, VXLAN-encapsulated, to this node. The node looks the VNI up
 * and sends the same encapsulated frame on to every other VTEP on that VNI's
 * flood list. What it changes per copy is the outer Ethernet/IP/UDP header:
 * the destination VTEP and its next hop. The VXLAN header and the whole inner
 * frame -- the payload, as far as this node is concerned -- are the same bytes
 * for every copy.
 *
 * That is the shape the driver's shared-page path wants, and the reason this
 * use case was picked (docs/use-cases.md, §3.15): a per-copy change that fits in
 * the 42 bytes the NIC can take as an inline header, a payload that is never
 * written, a fan-out of tens of VTEPs, and frames as large as the tenants'.
 *
 * The outer source address stays the ingress leaf's. The extended-AR draft
 * (draft-ietf-bess-extended-evpn-optimized-ir) requires that for multihomed
 * leaves, so that remote VTEPs can apply split horizon, and it is also what
 * lets a copy find the leaf again: the program reads it to skip that VTEP.
 *
 * Two builds:
 *   (default)      a page and a header rewrite per copy (copy path)
 *   -DAXDP_INLINE  descriptor stamped on the original, every frame out of the
 *                  one RX page, each outer header inline in its WQE
 *
 * Split horizon without a per-copy search. The original counts the flood list
 * minus the leaf, if the leaf is on it. Copy k then goes to entry k, unless
 * entry k *is* the leaf, in which case it goes to the last entry -- which no
 * other copy reaches, since there is one copy fewer than entries. O(1) per
 * copy, and the copies need nothing but their index.
 */
#define BPF_NO_GLOBAL_DATA
#include <linux/bpf.h>

#include <bpf/bpf_endian.h>
#include <bpf/bpf_helpers.h>
#include <linux/if_ether.h>
#include <linux/in.h>
#include <linux/ip.h>
#include <linux/udp.h>

#include "axdp_tx.h"
#include "vrep_common.h"

#define __XDP_CLONE_TX 6
#define XDP_CLONE_TX(num_copy) (((int)(num_copy) << 5) | (int)__XDP_CLONE_TX)

struct {
  __uint(type, BPF_MAP_TYPE_HASH);
  __type(key, __u32); /* VNI, host order */
  __type(value, struct vrep_flood);
  __uint(max_entries, VREP_MAX_VNIS);
} flood SEC(".maps");

struct {
  __uint(type, BPF_MAP_TYPE_ARRAY);
  __type(key, __u32);
  __type(value, struct vrep_cfg);
  __uint(max_entries, 1);
} cfg SEC(".maps");

/* Frames replicated / copies asked for / frames dropped for want of a list. */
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
    if (i == 5) continue; /* the checksum field itself */
    sum += bpf_ntohs(w[i]);
  }
  while (sum >> 16) sum = (sum & 0xFFFF) + (sum >> 16);
  return bpf_htons(~sum);
}

struct hdrs {
  struct ethhdr *eth;
  struct iphdr *ip;
  struct udphdr *udp;
  struct vxlan_h *vx;
};

/* Outer Ethernet/IPv4/UDP/VXLAN, no IP options: the 42-byte header the inline
 * build replaces has to be exactly that long.
 */
static __always_inline int parse(struct xdp_md *ctx, struct hdrs *h) {
  void *data = (void *)(long)ctx->data;
  void *data_end = (void *)(long)ctx->data_end;

  h->eth = data;
  if ((void *)(h->eth + 1) > data_end) return -1;
  if (h->eth->h_proto != bpf_htons(ETH_P_IP)) return -1;
  h->ip = (void *)(h->eth + 1);
  if ((void *)(h->ip + 1) > data_end) return -1;
  if (h->ip->ihl != 5 || h->ip->protocol != IPPROTO_UDP) return -1;
  h->udp = (void *)(h->ip + 1);
  if ((void *)(h->udp + 1) > data_end) return -1;
  h->vx = (void *)(h->udp + 1);
  if ((void *)(h->vx + 1) > data_end) return -1;
  return 0;
}

static __always_inline __u32 vni_of(const struct vxlan_h *vx) {
  return ((__u32)vx->vni[0] << 16) | ((__u32)vx->vni[1] << 8) | vx->vni[2];
}

/* Where copy @k goes; see the split-horizon note at the top. */
static __always_inline const struct vrep_vtep *target(const struct vrep_flood *f,
                                                      __u32 k, __u32 leaf) {
  __u32 last;

  if (k >= VREP_MAX_VTEPS || k >= f->n) return 0;
  if (f->v[k].addr != leaf) return &f->v[k];
  last = f->n - 1;
  if (last >= VREP_MAX_VTEPS) return 0;
  return &f->v[last];
}

#ifndef AXDP_INLINE

/* Rewrite the outer header in place and transmit. On the copy path the frame
 * is this run's own -- a fresh page per copy -- so writing it is fine.
 */
static __always_inline int send_to(struct xdp_md *ctx, struct hdrs *h,
                                   const struct vrep_vtep *t,
                                   const struct vrep_cfg *c, __u32 cur_meta) {
  (void)ctx;
  (void)cur_meta;
  __builtin_memcpy(h->eth->h_source, c->self_mac, ETH_ALEN);
  __builtin_memcpy(h->eth->h_dest, t->eth, ETH_ALEN);
  h->ip->daddr = t->addr;
  h->ip->check = ip_checksum(h->ip);
  h->udp->check = 0; /* optional over IPv4, and RFC 7348 says SHOULD be 0 */
  return XDP_TX;
}

#else /* AXDP_INLINE */

#define OUTER_LEN (ETH_HLEN + sizeof(struct iphdr) + sizeof(struct udphdr))
#define META_NEED (((AXDP_TX_DESC_LEN + OUTER_LEN) + 3) & ~3U)

/* Build this copy's 42-byte outer header in its own metadata and have the NIC
 * put it in place of the packet's first 42 bytes. The packet itself is never
 * written: every frame of the batch is DMA'd out of the same RX page.
 *
 * @cur_meta is a constant at each call site: a variable delta to
 * bpf_xdp_adjust_meta() leaves the metadata size unknown to the patched
 * verifier, which then refuses the clone action.
 */
static __always_inline int send_to(struct xdp_md *ctx, struct hdrs *h,
                                   const struct vrep_vtep *t,
                                   const struct vrep_cfg *c, __u32 cur_meta) {
  struct ethhdr e;
  struct iphdr ip;
  struct udphdr udp;
  void *meta;

  __builtin_memcpy(&e, h->eth, sizeof(e));
  __builtin_memcpy(&ip, h->ip, sizeof(ip));
  __builtin_memcpy(&udp, h->udp, sizeof(udp));

  __builtin_memcpy(e.h_source, c->self_mac, ETH_ALEN);
  __builtin_memcpy(e.h_dest, t->eth, ETH_ALEN);
  ip.daddr = t->addr;
  ip.check = ip_checksum(&ip);
  udp.check = 0;

  if (bpf_xdp_adjust_meta(ctx, -(int)(META_NEED - cur_meta))) return XDP_DROP;
  meta = (void *)(long)ctx->data_meta;
  if (meta + META_NEED > (void *)(long)ctx->data) return XDP_DROP;

  meta += AXDP_TX_DESC_LEN;
  __builtin_memcpy(meta, &e, sizeof(e));
  __builtin_memcpy(meta + ETH_HLEN, &ip, sizeof(ip));
  __builtin_memcpy(meta + ETH_HLEN + sizeof(struct iphdr), &udp, sizeof(udp));

  if (axdp_stamp_tx_replace(ctx, 0, OUTER_LEN)) return XDP_DROP;
  return XDP_TX;
}

#endif /* AXDP_INLINE */

SEC("xdp")
int vrep_xdp(struct xdp_md *ctx) {
  void *data = (void *)(long)ctx->data;
  void *data_meta = (void *)(long)ctx->data_meta;
  const struct vrep_vtep *t;
  struct vrep_flood *f;
  struct vrep_cfg *c;
  struct hdrs h;
  __u32 zero = 0, vni, outs, leaf;

  c = bpf_map_lookup_elem(&cfg, &zero);
  if (!c) return XDP_ABORTED;

  /* A copy: its 1-based index sits in the four bytes in front of the data.
   * Every exit here is a plain action, so that the clone action below is
   * reachable only where the metadata was proven absent (no nested clones).
   */
  if (data_meta + AXDP_CLONE_META_SIZE <= data) {
    __u32 idx = *(__u32 *)data_meta;

    if (idx == 0 || idx >= VREP_MAX_OUT) return XDP_DROP;
    if (parse(ctx, &h)) return XDP_DROP;
    vni = vni_of(h.vx);
    f = bpf_map_lookup_elem(&flood, &vni);
    if (!f) return XDP_DROP;
    t = target(f, idx, h.ip->saddr);
    if (!t) return XDP_DROP;
    return send_to(ctx, &h, t, c, AXDP_CLONE_META_SIZE);
  }

  /* An original. Anything that is not VXLAN to this node goes up the stack. */
  if (parse(ctx, &h)) return XDP_PASS;
  if (h.ip->daddr != c->self_ip || h.udp->dest != c->port) return XDP_PASS;
  if (!(h.vx->flags & VXLAN_FLAG_VNI)) return XDP_PASS;

  vni = vni_of(h.vx);
  f = bpf_map_lookup_elem(&flood, &vni);
  if (!f) {
    count(ST_NO_VNI, 1);
    return XDP_DROP;
  }

  leaf = h.ip->saddr;
  outs = f->n;
#pragma clang loop unroll(disable)
  for (__u32 i = 0; i < VREP_MAX_VTEPS; i++) {
    if (i >= f->n) break;
    if (f->v[i].addr == leaf) {
      outs--;
      break;
    }
  }
  if (outs == 0 || outs > VREP_MAX_OUT) {
    count(ST_ERR, 1);
    return XDP_DROP;
  }

  t = target(f, 0, leaf);
  if (!t) return XDP_DROP;
  if (send_to(ctx, &h, t, c, 0) != XDP_TX) return XDP_DROP;

  count(ST_FRAMES, 1);
  count(ST_COPIES, outs - 1);
  /* One destination is a plain transmission: XDP_CLONE_TX(0) would put the
   * driver through the whole clone tail for no copy.
   */
  if (outs == 1) return XDP_TX;
  return XDP_CLONE_TX(outs - 1);
}

char LICENSE[] SEC("license") = "GPL";
