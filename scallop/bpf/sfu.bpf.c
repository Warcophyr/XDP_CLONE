/* SPDX-License-Identifier: GPL-2.0 */
/* Scallop's media data plane on the clone driver.
 *
 * What scallop's software model (lib/data_plane_model.cc) does per media
 * packet, done in XDP: match the sender's stream by (source address, port,
 * SSRC), and send one copy to each receiver with
 *
 *   - the receiver's address and port, from the SFU's own address and port 3000
 *     (scallop's P4 egress does the same: set_destination_headers,
 *     set_source_to_sfu, UDP checksum zeroed);
 *   - for video carrying an AV1 dependency descriptor, the receiver's L1T3
 *     decision: the packet is dropped for a rate-adapted receiver when
 *     L1T3::drop(template_id) says so, and the RTP sequence number is rewritten
 *     by that (stream, receiver)'s SequenceRewriter so the receiver sees no gap.
 *     bpf/seq_rewriter.h is a port, checked against the C++ by
 *     test/rewriter_diff.cc.
 *
 * Two corrections to the model, stated rather than silently made: it returns
 * out of the whole receiver loop on the first drop (data_plane_model.cc:247),
 * so every receiver after a rate-adapted one loses the packet too; and it
 * rewrites the sequence number in the shared buffer, so receiver k's rewriter
 * reads receiver k-1's output. Here every receiver gets its own decision and
 * starts from the sender's sequence number.
 *
 * The clone shape. XDP_CLONE_TX always transmits the original, and a receiver
 * may have to drop the packet, so the original serves r0 -- the first receiver
 * that keeps it, a stateless choice since the rewriter only drops when told to
 * -- and copy i serves the i-th of the others. If every receiver drops it,
 * there is no clone: the original runs every receiver's rewriter (they have to
 * count the drop) and is dropped. What the copies need from the original's
 * parse -- the stream, the sender's sequence number, the descriptor's fields,
 * r0 -- is left in a per-CPU slot: the copies run right after the original, in
 * the same NAPI poll on the same CPU (the reasoning bpf-broker's payload_csum
 * and the driver's own clone request rely on). On this copy path every copy
 * starts from the previous one's bytes, so nothing is ever re-read from the
 * packet that an earlier copy rewrote.
 *
 * Everything else addressed to the SFU -- STUN, RTCP feedback -- goes up the
 * stack to whatever owns port 3000 (scallop's switch agent); sender reports are
 * replicated like media, unmodified.
 *
 * Three builds of this one source:
 *
 *   (default)  the copy path above: a page and an in-place rewrite per copy.
 *   -DAXDP_INLINE [-DAXDP_GATHER]
 *              the shared-page path: the original stamps a descriptor, every
 *              frame of the batch is the same RX page, and no run may write the
 *              packet -- a write for one copy would land in frames already queued
 *              for the others. Each run builds its receiver's 46-byte header
 *              (Ethernet, IP with its checksum, UDP with the checksum zeroed, and
 *              RTP's first word with the rewritten sequence number; 42 bytes for
 *              a sender report) in its own metadata and hands it to the NIC as a
 *              REPLACE: inline in the WQE, or with AXDP_GATHER through the
 *              driver's per-SQ header ring as a data segment of its own
 *              (mellanox-clone-xdp 132296b). Copies start from the original's
 *              bytes, which is what the shared page gives them anyway.
 *   -DSFU_BCAST
 *              no clone driver: the stock kernel's bpf_redirect_map with
 *              BPF_F_BROADCAST over a devmap holding this interface once per
 *              receiver (sfuctl fills it), and sfu_bcast_egress doing per frame
 *              what a copy does here. The kernel clones the frame and its
 *              metadata (xdpf_clone copies the headroom), so the original leaves
 *              its parse in the metadata instead of the per-CPU slot, which a
 *              devmap program -- run at flush time, after later packets -- could
 *              not trust. The receiver of a frame is a per-CPU counter modulo N:
 *              a broadcast enqueues its N frames in slot order into this CPU's
 *              bulk queue of the one device, and the egress program runs over
 *              them in that order. Every stream must therefore have the devmap's
 *              N receivers; sfuctl refuses anything else.
 */
#define BPF_NO_GLOBAL_DATA
#include <linux/bpf.h>

#include <bpf/bpf_endian.h>
#include <bpf/bpf_helpers.h>
#include <linux/if_ether.h>
#include <linux/in.h>
#include <linux/ip.h>
#include <linux/udp.h>

#include "sfu_common.h"
#include "seq_rewriter.h"
#ifdef AXDP_INLINE
#include "../../mellanox-clone-xdp/examples/inline-clone/axdp_tx.h"
#endif

#define __XDP_CLONE_TX 6
#define XDP_CLONE_TX(num_copy) (((int)(num_copy) << 5) | (int)__XDP_CLONE_TX)
#define CLONE_META_SIZE 4

struct {
  __uint(type, BPF_MAP_TYPE_HASH);
  __type(key, struct sfu_key);
  __type(value, struct sfu_stream);
  __uint(max_entries, SFU_MAX_STREAMS);
} streams SEC(".maps");

struct {
  __uint(type, BPF_MAP_TYPE_LRU_HASH);
  __type(key, struct sfu_rw_key);
  __type(value, struct seq_rewriter);
  __uint(max_entries, SFU_MAX_RW);
} rewriters SEC(".maps");

struct {
  __uint(type, BPF_MAP_TYPE_ARRAY);
  __type(key, __u32);
  __type(value, struct sfu_cfg);
  __uint(max_entries, 1);
} cfg SEC(".maps");

struct sfu_scratch {
  struct sfu_key key;
  __u32 n;
  __u32 r0;
  __u16 seq;       /* the sender's, host order */
  __u16 frame;
  __u8 mark;
  __u8 tid;
  __u8 has_dd;
  __u8 is_rtp;     /* 0 for a sender report: bytes 44-45 are its length */
  __u32 valid;
};

struct {
  __uint(type, BPF_MAP_TYPE_PERCPU_ARRAY);
  __type(key, __u32);
  __type(value, struct sfu_scratch);
  __uint(max_entries, 1);
} scratch SEC(".maps");

struct {
  __uint(type, BPF_MAP_TYPE_PERCPU_ARRAY);
  __type(key, __u32);
  __type(value, __u64);
  __uint(max_entries, SFU_ST_MAX);
} stats SEC(".maps");

#ifdef SFU_BCAST
struct {
  __uint(type, BPF_MAP_TYPE_DEVMAP);
  __uint(key_size, sizeof(__u32));
  __uint(value_size, sizeof(struct bpf_devmap_val));
  __uint(max_entries, SFU_MAX_RCV);
} slots SEC(".maps");

struct {
  __uint(type, BPF_MAP_TYPE_PERCPU_ARRAY);
  __type(key, __u32);
  __type(value, __u64);
  __uint(max_entries, 1);
} bcast_seq SEC(".maps");

/* The original's parse, carried to every frame of the broadcast in its
 * metadata.
 */
struct sfu_bmeta {
  struct sfu_key key;
  __u32 n;
  __u16 seq;       /* the sender's, host order */
  __u16 frame;
  __u8 mark;
  __u8 tid;
  __u8 has_dd;
  __u8 is_rtp;
};
#endif

static __always_inline void count(__u32 what) {
  __u64 *v = bpf_map_lookup_elem(&stats, &what);
  if (v) (*v)++;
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

/* A receiver index the verifier can see is inside rcv[]. The mask is in asm on
 * purpose: written in C, clang drops it as redundant after the caller's
 * `< SFU_MAX_RCV` check, and the verifier -- which saw that check on another
 * register -- rejects the access as unbounded.
 */
static __always_inline __u32 slot(__u32 i) {
  asm volatile("%[i] &= 127" : [i] "+r"(i));
  return i;
}

/* av1::svc::L1T3::drop(): what a receiver at @target does not get. */
static __always_inline int l1t3_drop(const struct sfu_rcv *r, __u8 tid) {
  __u8 m = tid % 5;

  if (!r->svc || r->target >= SFU_TARGET_HI) return 0;
  if (r->target == SFU_TARGET_MID) return m == 3 || m == 4;
  return m == 2 || m == 3 || m == 4;
}

static __always_inline struct seq_rewriter *rewriter_of(const struct sfu_key *k,
                                                        const struct sfu_rcv *r) {
  struct sfu_rw_key rk = {};
  struct seq_rewriter *st;

  rk.stream = *k;
  rk.rcv_ip = r->ip;
  rk.rcv_port = r->port;
  st = bpf_map_lookup_elem(&rewriters, &rk);
  if (st) return st;
  {
    struct seq_rewriter zero = {};
    bpf_map_update_elem(&rewriters, &rk, &zero, BPF_NOEXIST);
  }
  return bpf_map_lookup_elem(&rewriters, &rk);
}

struct hdrs {
  struct ethhdr *eth;
  struct iphdr *ip;
  struct udphdr *udp;
  __u8 *l7;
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
  h->l7 = (void *)(h->udp + 1);
  if ((void *)(h->l7 + 12) > data_end) return -1;
  return 0;
}

/* The AV1 dependency descriptor's mandatory fields (av1.cc), found by walking
 * the RTP header extensions: one-byte (0xBEDE) or two-byte (0x100x) profile,
 * the latter being what Chrome switches to for key frames with an extended
 * descriptor. CSRCs are refused, as the model refuses them (rtp.h:212).
 */
struct dd {
  __u16 frame;
  __u8 tid;
  __u8 start;
  __u8 end;
};

/* Elements looked at before giving up. Chrome sends a handful (mid,
 * abs-send-time, transport-cc, the descriptor); scallop's Tofino parser looks
 * at three before the descriptor.
 */
#define DD_MAX_ELEMENTS 8
#define DD_MAX_OFF 1400
#define RTP_OFF (ETH_HLEN + sizeof(struct iphdr) + sizeof(struct udphdr))

static __always_inline void dd_fill(struct dd *dd, const __u8 *d) {
  dd->start = d[0] >> 7;
  dd->end = (d[0] >> 6) & 1;
  dd->tid = d[0] & 0x3f;
  dd->frame = ((__u16)d[1] << 8) | d[2];
}

/* The three loops of this program are global functions, verified once each:
 * inlined, the extension walk times the receiver scan times the all-drop loop
 * took the verifier past its million instructions. The walk reads through
 * bpf_xdp_load_bytes() at a scalar offset rather than through packet pointers
 * with variable offsets, whose ranges kept every iteration a distinct state.
 */
__attribute__((noinline)) int sfu_parse_dd(struct xdp_md *ctx, __u32 ext_id, struct dd *dd) {
  __u8 b[5];
  __u32 profile, words, off, lim;

  if (!dd) return 0;
  if (bpf_xdp_load_bytes(ctx, RTP_OFF, b, 1)) return 0;
  if (!(b[0] & 0x10) || (b[0] & 0x0f)) return 0;
  if (bpf_xdp_load_bytes(ctx, RTP_OFF + 12, b, 4)) return 0;
  profile = ((__u32)b[0] << 8) | b[1];
  words = ((__u32)b[2] << 8) | b[3];
  off = 16;                       /* from rtp: fixed header + extension header */
  lim = 16 + words * 4;
  if (lim > DD_MAX_OFF) lim = DD_MAX_OFF;

  if (profile == 0xBEDE) {        /* one-byte header: id<<4 | (len-1) */
#pragma clang loop unroll(disable)
    for (int i = 0; i < DD_MAX_ELEMENTS; i++) {
      __u32 id, len;

      if (off >= lim) return 0;
      off &= 0x7ff;
      if (bpf_xdp_load_bytes(ctx, RTP_OFF + off, b, 4)) return 0;
      if (b[0] == 0) {            /* padding */
        off += 1;
        continue;
      }
      id = b[0] >> 4;
      len = (b[0] & 0x0f) + 1;
      if (id == 15) return 0;
      if (id == ext_id) {
        if (len < 3) return 0;
        dd_fill(dd, b + 1);
        return 1;
      }
      off += 1 + len;
    }
  } else if ((profile & 0xfff0) == 0x1000) {  /* two-byte header: id, len */
#pragma clang loop unroll(disable)
    for (int i = 0; i < DD_MAX_ELEMENTS; i++) {
      __u32 id, len;

      if (off >= lim) return 0;
      off &= 0x7ff;
      if (bpf_xdp_load_bytes(ctx, RTP_OFF + off, b, 2)) return 0;
      if (b[0] == 0) {
        off += 1;
        continue;
      }
      id = b[0];
      len = b[1];
      if (id == ext_id) {
        if (len < 3 || bpf_xdp_load_bytes(ctx, RTP_OFF + off + 2, b, 3)) return 0;
        dd_fill(dd, b);
        return 1;
      }
      off += 2 + len;
    }
  }
  return 0;
}

#ifndef AXDP_INLINE
/* Point the frame at receiver @r: from the SFU, to the receiver, the RTP
 * sequence number replaced when @seq >= 0.
 */
static __always_inline int send_to(struct xdp_md *ctx, struct hdrs *h, const struct sfu_rcv *r,
                                   const struct sfu_cfg *c, int seq) {
  void *data_end = (void *)(long)ctx->data_end;

  __builtin_memcpy(h->eth->h_source, c->self_mac, ETH_ALEN);
  __builtin_memcpy(h->eth->h_dest, r->mac, ETH_ALEN);
  h->ip->saddr = c->sfu_ip;
  h->ip->daddr = r->ip;
  h->ip->check = ip_checksum(h->ip);
  h->udp->source = c->sfu_port;
  h->udp->dest = r->port;
  h->udp->check = 0;
  if (seq >= 0) {
    if ((void *)(h->l7 + 4) > data_end) return XDP_DROP;
    *(__u16 *)(h->l7 + 2) = bpf_htons((__u16)seq);
  }
  count(SFU_ST_COPIES);
  return XDP_TX;
}
#else /* AXDP_INLINE */

#ifdef AXDP_GATHER
#define sfu_stamp(ctx, len) axdp_stamp_tx_gather_replace(ctx, 0, len)
#else
#define sfu_stamp(ctx, len) axdp_stamp_tx_replace(ctx, 0, len)
#endif
#define SFU_HDR_LEN (ETH_HLEN + sizeof(struct iphdr) + sizeof(struct udphdr))
#define SFU_HDR_SEQ_LEN (SFU_HDR_LEN + 4)
#define SFU_META_NEED (((AXDP_TX_DESC_LEN + SFU_HDR_SEQ_LEN) + 3) & ~3U)

/* send_to() without touching the packet: receiver @r's header is built here
 * and handed to the NIC to stand in for the packet's first 46 bytes (42 for a
 * sender report, whose bytes 44-45 are its length). @cur_meta is constant at
 * both call sites on purpose: bpf_xdp_adjust_meta() with a variable delta
 * leaves the metadata unknown to the patched verifier, which then refuses the
 * clone action.
 */
static __always_inline int send_to_inline(struct xdp_md *ctx, struct hdrs *h,
                                          const struct sfu_rcv *r, const struct sfu_cfg *c,
                                          int seq, __u32 cur_meta) {
  /* Separately aligned locals: overlaying them puts the IP header at an odd
   * stack offset, and the verifier rejects the misaligned access.
   */
  struct ethhdr e;
  struct iphdr ip;
  struct udphdr udp;
  __u32 rtp0;
  void *meta;

  __builtin_memcpy(&e, h->eth, sizeof(e));
  __builtin_memcpy(&ip, h->ip, sizeof(ip));
  __builtin_memcpy(&udp, h->udp, sizeof(udp));
  __builtin_memcpy(&rtp0, h->l7, sizeof(rtp0));

  __builtin_memcpy(e.h_source, c->self_mac, ETH_ALEN);
  __builtin_memcpy(e.h_dest, r->mac, ETH_ALEN);
  ip.saddr = c->sfu_ip;
  ip.daddr = r->ip;
  ip.check = ip_checksum(&ip);
  udp.source = c->sfu_port;
  udp.dest = r->port;
  udp.check = 0;
  if (seq >= 0) {
    __u16 s = bpf_htons((__u16)seq);

    __builtin_memcpy((__u8 *)&rtp0 + 2, &s, sizeof(s));
  }

  if (bpf_xdp_adjust_meta(ctx, -(int)(SFU_META_NEED - cur_meta))) return XDP_DROP;
  meta = (void *)(long)ctx->data_meta;
  if (meta + SFU_META_NEED > (void *)(long)ctx->data) return XDP_DROP;
  meta += AXDP_TX_DESC_LEN;
  __builtin_memcpy(meta, &e, sizeof(e));
  __builtin_memcpy(meta + ETH_HLEN, &ip, sizeof(ip));
  __builtin_memcpy(meta + ETH_HLEN + sizeof(ip), &udp, sizeof(udp));
  __builtin_memcpy(meta + SFU_HDR_LEN, &rtp0, sizeof(rtp0));

  if (seq >= 0) {
    if (sfu_stamp(ctx, SFU_HDR_SEQ_LEN)) return XDP_DROP;
  } else {
    if (sfu_stamp(ctx, SFU_HDR_LEN)) return XDP_DROP;
  }
  count(SFU_ST_COPIES);
  return XDP_TX;
}
#endif /* AXDP_INLINE */

/* r0: the first receiver that keeps this packet, or SFU_MAX_RCV if none. */
__attribute__((noinline)) int sfu_first_keeper(struct sfu_stream *st, __u32 n, __u32 tid) {
  if (!st) return SFU_MAX_RCV;
#pragma clang loop unroll(disable)
  for (__u32 i = 0; i < SFU_MAX_RCV; i++) {
    if (i >= n) break;
    if (!l1t3_drop(&st->rcv[slot(i)], (__u8)tid)) return i;
  }
  return SFU_MAX_RCV;
}

/* Dropped for everyone: every receiver's rewriter still has to count it. */
__attribute__((noinline)) int sfu_drop_all(struct sfu_key *key, struct sfu_stream *st, __u32 n,
                                           struct dd *dd, __u32 seq) {
  int mark;

  if (!key || !st || !dd) return 0;
  mark = sr_mark(dd->start, dd->end);
#pragma clang loop unroll(disable)
  for (__u32 i = 0; i < SFU_MAX_RCV; i++) {
    struct seq_rewriter *rw;

    if (i >= n) break;
    rw = rewriter_of(key, &st->rcv[slot(i)]);
    if (rw) sr_update(rw, dd->frame, seq, mark, 1);
  }
  return 0;
}

SEC("xdp")
int sfu(struct xdp_md *ctx) {
  void *data = (void *)(long)ctx->data;
  void *data_meta = (void *)(long)ctx->data_meta;
  struct sfu_scratch *sc;
  struct sfu_stream *st;
  struct sfu_cfg *c;
  struct sfu_key key = {};
  struct hdrs h;
  struct dd dd = {};
  __u32 zero = 0, n, r0;
  int has_dd = 0, is_rtp, seq = -1;

  c = bpf_map_lookup_elem(&cfg, &zero);
  if (!c) return XDP_ABORTED;

#ifndef SFU_BCAST
  /* A copy carries its 1-based index in the four bytes in front of the data.
   * Every exit of this block is a plain action: the clone action below has to
   * stay reachable only from the branch where that metadata is absent.
   */
  if (data_meta + CLONE_META_SIZE <= data) {
    __u32 idx = *(__u32 *)data_meta;
    struct seq_rewriter *rw;
    struct sfu_rcv *r;
    __u32 j;

    sc = bpf_map_lookup_elem(&scratch, &zero);
    if (!sc || !sc->valid || idx == 0 || idx >= sc->n) return XDP_DROP;
    j = idx - 1;
    if (j >= sc->r0) j++;
    if (j >= SFU_MAX_RCV) return XDP_DROP;
    key = sc->key;
    st = bpf_map_lookup_elem(&streams, &key);
    if (!st) return XDP_DROP;
    r = &st->rcv[slot(j)];
    if (parse(ctx, &h)) return XDP_DROP;

    if (sc->is_rtp) {
      seq = sc->seq;
      if (sc->has_dd) {
        int drop = l1t3_drop(r, sc->tid);

        rw = rewriter_of(&key, r);
        if (!rw) return XDP_DROP;
        seq = sr_update(rw, sc->frame, sc->seq, sc->mark, drop);
        if (drop || seq < 0) {
          count(SFU_ST_LAYER_DROP);
          return XDP_DROP;
        }
      }
    }
#ifndef AXDP_INLINE
    return send_to(ctx, &h, r, c, seq);
#else
    return send_to_inline(ctx, &h, r, c, seq, CLONE_META_SIZE);
#endif
  }
#else
  (void)data;
  (void)data_meta;
#endif

  /* An original. Not for the SFU's media port: not ours. */
  if (parse(ctx, &h)) return XDP_PASS;
  if (h.ip->daddr != c->sfu_ip || h.udp->dest != c->sfu_port) return XDP_PASS;

  /* STUN: top two bits 0 and the magic cookie. */
  if ((h.l7[0] >> 6) == 0 && h.l7[4] == 0x21 && h.l7[5] == 0x12 && h.l7[6] == 0xa4 &&
      h.l7[7] == 0x42) {
    count(SFU_ST_PUNT);
    return XDP_PASS;
  }
  if ((h.l7[0] >> 6) != 2) return XDP_PASS;

  key.src_ip = h.ip->saddr;
  key.src_port = h.udp->source;
  if (h.l7[1] >= 200 && h.l7[1] <= 207) {
    /* RTCP: a sender report goes to the stream's receivers as it is,
     * everything else is feedback for the agent.
     */
    if (h.l7[1] != 200) {
      count(SFU_ST_PUNT);
      return XDP_PASS;
    }
    is_rtp = 0;
    key.ssrc = ((__u32)h.l7[4] << 24) | ((__u32)h.l7[5] << 16) | ((__u32)h.l7[6] << 8) | h.l7[7];
    count(SFU_ST_SR);
  } else {
    is_rtp = 1;
    key.ssrc = ((__u32)h.l7[8] << 24) | ((__u32)h.l7[9] << 16) | ((__u32)h.l7[10] << 8) | h.l7[11];
    seq = ((__u32)h.l7[2] << 8) | h.l7[3];
  }

  st = bpf_map_lookup_elem(&streams, &key);
  if (!st) {
    count(SFU_ST_RTP_NOMATCH);
    return XDP_PASS;
  }
  n = st->n;
  if (n == 0 || n > SFU_MAX_RCV) return XDP_DROP;
  if (is_rtp) {
    count(SFU_ST_RTP);
    has_dd = sfu_parse_dd(ctx, c->dd_ext_id, &dd);
    if (has_dd) count(SFU_ST_DD);
  }

  r0 = has_dd ? (__u32)sfu_first_keeper(st, n, dd.tid) : 0;
  if (r0 >= SFU_MAX_RCV) {
    sfu_drop_all(&key, st, n, &dd, (__u32)seq);
    count(SFU_ST_ALL_DROP);
    return XDP_DROP;
  }

#ifdef SFU_BCAST
  /* Every frame, the original among them, is given its receiver in
   * sfu_bcast_egress, from the parse left here in the metadata.
   */
  if (n > 1) {
    struct sfu_bmeta m = {};
    void *mp;

    m.key = key;
    m.n = n;
    m.seq = (__u16)seq;
    m.frame = dd.frame;
    m.mark = sr_mark(dd.start, dd.end);
    m.tid = dd.tid;
    m.has_dd = has_dd;
    m.is_rtp = is_rtp;
    if (bpf_xdp_adjust_meta(ctx, -(int)sizeof(m))) return XDP_DROP;
    mp = (void *)(long)ctx->data_meta;
    if (mp + sizeof(m) > (void *)(long)ctx->data) return XDP_DROP;
    __builtin_memcpy(mp, &m, sizeof(m));
    return bpf_redirect_map(&slots, 0, BPF_F_BROADCAST);
  }
#endif

  sc = bpf_map_lookup_elem(&scratch, &zero);
  if (!sc) return XDP_ABORTED;
  sc->key = key;
  sc->n = n;
  sc->r0 = r0;
  sc->seq = (__u16)seq;
  sc->frame = dd.frame;
  sc->mark = sr_mark(dd.start, dd.end);
  sc->tid = dd.tid;
  sc->has_dd = has_dd;
  sc->is_rtp = is_rtp;
  sc->valid = 1;

  if (has_dd) {
    struct seq_rewriter *rw = rewriter_of(&key, &st->rcv[slot(r0)]);

    if (!rw) return XDP_DROP;
    seq = sr_update(rw, dd.frame, sc->seq, sc->mark, 0);
  }
#ifndef AXDP_INLINE
  if (send_to(ctx, &h, &st->rcv[slot(r0)], c, is_rtp ? seq : -1) != XDP_TX) return XDP_DROP;
#else
  if (send_to_inline(ctx, &h, &st->rcv[slot(r0)], c, is_rtp ? seq : -1, 0) != XDP_TX)
    return XDP_DROP;
#endif

  if (n == 1) return XDP_TX;
#ifdef SFU_BCAST
  return XDP_DROP; /* n > 1 broadcast above */
#else
  return XDP_CLONE_TX(n - 1);
#endif
}

#ifdef SFU_BCAST
SEC("xdp/devmap")
int sfu_bcast_egress(struct xdp_md *ctx) {
  void *data = (void *)(long)ctx->data;
  void *data_meta = (void *)(long)ctx->data_meta;
  struct seq_rewriter *rw;
  struct sfu_bmeta m;
  struct sfu_stream *st;
  struct sfu_rcv *r;
  struct sfu_cfg *c;
  struct hdrs h;
  __u32 zero = 0, j;
  __u64 *cnt;
  int seq = -1;

  c = bpf_map_lookup_elem(&cfg, &zero);
  cnt = bpf_map_lookup_elem(&bcast_seq, &zero);
  if (!c || !cnt) return XDP_DROP;
  if (data_meta + sizeof(m) > data) return XDP_DROP;
  __builtin_memcpy(&m, data_meta, sizeof(m));
  if (m.n == 0 || m.n > SFU_MAX_RCV) return XDP_DROP;

  /* Advance before anything can fail, so a bad frame costs only itself. */
  j = *cnt % m.n;
  *cnt += 1;

  st = bpf_map_lookup_elem(&streams, &m.key);
  if (!st) return XDP_DROP;
  r = &st->rcv[slot(j)];
  if (parse(ctx, &h)) return XDP_DROP;

  if (m.is_rtp) {
    seq = m.seq;
    if (m.has_dd) {
      int drop = l1t3_drop(r, m.tid);

      rw = rewriter_of(&m.key, r);
      if (!rw) return XDP_DROP;
      seq = sr_update(rw, m.frame, m.seq, m.mark, drop);
      if (drop || seq < 0) {
        count(SFU_ST_LAYER_DROP);
        return XDP_DROP;
      }
    }
  }
  /* Each frame is its own page (xdpf_clone), the original included: the
   * in-place rewrite of the copy build is safe. XDP_PASS sends it.
   */
  return send_to(ctx, &h, r, c, seq) == XDP_TX ? XDP_PASS : XDP_DROP;
}
#endif

char LICENSE[] SEC("license") = "GPL";
