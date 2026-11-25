/* SPDX-License-Identifier: GPL-2.0 */
/* The replication node with what upstream XDP has today: bpf_redirect_map()
 * with BPF_F_BROADCAST over a devmap (Linux >= 5.13). No driver patch.
 *
 * Broadcast sends one frame per populated devmap slot. Every slot here holds
 * the same interface, the one the frame came in on, so S slots put S frames on
 * the wire: S - 1 clones (a fresh page and a copy of the whole frame each,
 * xdpf_clone) and the original in the last slot. That makes it the closest
 * upstream equivalent of the XDP_CLONE copy path.
 *
 * What upstream lacks is a way to change each copy. The ingress program runs
 * once, before cloning; the only per-copy hook is the devmap's egress program,
 * and that runs per *bulk queue* rather than per slot: kernel/bpf/devmap.c's
 * bq_enqueue() keeps the first frame's program for all frames to the same
 * device until the flush. So one program serves every slot, and it has to work
 * out which copy it is looking at. It can: the frames of one broadcast reach it
 * in slot order (dev_map_enqueue_multi() visits slots in ascending order and
 * enqueues the original last, bq_xmit_all() runs the program in enqueue order),
 * on the CPU that received the frame. The ingress program stamps a per-CPU
 * sequence number into the metadata, which xdpf_clone() copies with the frame;
 * the egress program keeps its position within the current sequence number.
 * Slot k gets the same destination as copy k of vrep.bpf.c (split horizon
 * included), and slots past the flood list are dropped, because the number of
 * frames is the map's, not the packet's.
 */
#define BPF_NO_GLOBAL_DATA
#include <linux/bpf.h>

#include <bpf/bpf_endian.h>
#include <bpf/bpf_helpers.h>
#include <linux/if_ether.h>
#include <linux/in.h>
#include <linux/ip.h>
#include <linux/udp.h>

#include "vrep_common.h"

#define BCAST_MAGIC 0xb7cad7u

struct bcast_meta {
  __u32 magic;
  __u32 seq;
};

struct bcast_pos {
  __u32 seq;
  __u32 pos;
};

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

/* Slots 0..S-1 all hold this interface, with vrep_bcast_egress attached. */
struct {
  __uint(type, BPF_MAP_TYPE_DEVMAP);
  __type(key, __u32);
  __type(value, struct bpf_devmap_val);
  __uint(max_entries, VREP_MAX_VTEPS);
} tx_ports SEC(".maps");

/* [0]: sequence number for the next broadcast (ingress).
 * [1]: where the egress program is (seq it is in, slot it saw last).
 */
struct {
  __uint(type, BPF_MAP_TYPE_PERCPU_ARRAY);
  __type(key, __u32);
  __type(value, struct bcast_pos);
  __uint(max_entries, 2);
} bstate SEC(".maps");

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

struct hdrs {
  struct ethhdr *eth;
  struct iphdr *ip;
  struct udphdr *udp;
  struct vxlan_h *vx;
};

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

/* As in vrep.bpf.c: entry k, or the last entry when entry k is the leaf. */
static __always_inline const struct vrep_vtep *target(const struct vrep_flood *f,
                                                      __u64 k, __u32 leaf) {
  __u64 last;

  if (k >= VREP_MAX_VTEPS || k >= f->n) return 0;
  if (f->v[k].addr != leaf) return &f->v[k];
  last = f->n - 1;
  if (last >= VREP_MAX_VTEPS) return 0;
  return &f->v[last];
}

static __always_inline __u32 outs_of(const struct vrep_flood *f, __u32 leaf) {
  __u32 outs = f->n;

#pragma clang loop unroll(disable)
  for (__u32 i = 0; i < VREP_MAX_VTEPS; i++) {
    if (i >= f->n) break;
    if (f->v[i].addr == leaf) {
      outs--;
      break;
    }
  }
  return outs;
}

SEC("xdp")
int vrep_bcast(struct xdp_md *ctx) {
  struct bcast_meta *m;
  struct bcast_pos *st;
  struct vrep_flood *f;
  struct vrep_cfg *c;
  struct hdrs h;
  __u32 zero = 0, vni, outs, seq;

  c = bpf_map_lookup_elem(&cfg, &zero);
  if (!c) return XDP_ABORTED;
  if (parse(ctx, &h)) return XDP_PASS;
  if (h.ip->daddr != c->self_ip || h.udp->dest != c->port) return XDP_PASS;
  if (!(h.vx->flags & VXLAN_FLAG_VNI)) return XDP_PASS;

  vni = vni_of(h.vx);
  f = bpf_map_lookup_elem(&flood, &vni);
  if (!f) {
    count(ST_NO_VNI, 1);
    return XDP_DROP;
  }
  outs = outs_of(f, h.ip->saddr);
  if (outs == 0 || outs > VREP_MAX_OUT) {
    count(ST_ERR, 1);
    return XDP_DROP;
  }

  st = bpf_map_lookup_elem(&bstate, &zero);
  if (!st) return XDP_ABORTED;
  seq = ++st->seq;

  if (bpf_xdp_adjust_meta(ctx, -(int)sizeof(*m))) return XDP_DROP;
  m = (void *)(long)ctx->data_meta;
  if ((void *)(m + 1) > (void *)(long)ctx->data) return XDP_DROP;
  m->magic = BCAST_MAGIC;
  m->seq = seq;

  count(ST_FRAMES, 1);
  count(ST_COPIES, outs - 1);
  return bpf_redirect_map(&tx_ports, 0, BPF_F_BROADCAST);
}

SEC("xdp/devmap")
int vrep_bcast_egress(struct xdp_md *ctx) {
  void *data = (void *)(long)ctx->data;
  struct bcast_meta *m = (void *)(long)ctx->data_meta;
  const struct vrep_vtep *t;
  struct bcast_pos *st;
  struct vrep_flood *f;
  struct vrep_cfg *c;
  struct hdrs h;
  __u32 zero = 0, one = 1, vni;
  __u64 k; /* 64-bit: a u32 index gets re-zero-extended and loses its bound */

  if ((void *)(m + 1) > data || m->magic != BCAST_MAGIC) {
    count(ST_ERR, 1);
    return XDP_DROP;
  }
  st = bpf_map_lookup_elem(&bstate, &one);
  c = bpf_map_lookup_elem(&cfg, &zero);
  if (!st || !c) return XDP_DROP;
  if (st->seq != m->seq) {
    st->seq = m->seq;
    st->pos = 0;
  } else {
    st->pos++;
  }
  k = st->pos;
  if (k >= VREP_MAX_OUT) return XDP_DROP;

  if (parse(ctx, &h)) return XDP_DROP;
  vni = vni_of(h.vx);
  f = bpf_map_lookup_elem(&flood, &vni);
  if (!f) return XDP_DROP;
  /* Slots past this VNI's list: the map is sized for the longest one. */
  if (k >= outs_of(f, h.ip->saddr)) return XDP_DROP;
  t = target(f, k, h.ip->saddr);
  if (!t) return XDP_DROP;

  __builtin_memcpy(h.eth->h_source, c->self_mac, ETH_ALEN);
  __builtin_memcpy(h.eth->h_dest, t->eth, ETH_ALEN);
  h.ip->daddr = t->addr;
  h.ip->check = ip_checksum(h.ip);
  h.udp->check = 0;
  return XDP_PASS; /* in a devmap program, PASS is "transmit" */
}

char LICENSE[] SEC("license") = "GPL";
