// do not change the order of the include
#define BPF_NO_GLOBAL_DATA
#include <linux/bpf.h>

#include <bpf/bpf_endian.h>
#include <bpf/bpf_helpers.h>
#include <linux/if_ether.h>
#include <linux/in.h>
#include <linux/ip.h>
#include <linux/udp.h>

#include "axdp_tx.h"

#ifndef AXDP_TX_GATHER
#error "axdp_tx.h has no AXDP_TX_GATHER: build against the driver's gather branch"
#endif

#define __XDP_CLONE_TX 6
#define XDP_CLONE_TX(num_copy) (((int)(num_copy) << 5) | (int)__XDP_CLONE_TX)

/* Gather counterpart of ../inline-xdp-clone, on the driver's shared-page clone
 * path.
 *
 * Every emission (original and copies) pushes an HDR_LEN-byte header copied
 * from the packet's own first bytes -- ../inline-xdp-clone's MODE 1. The
 * original carries the stamp, so all n+1 frames come out of the one RX page.
 * The only thing GATHER changes is how the driver hands the header to the NIC:
 *
 *   GATHER=1  copied into the SQ's header ring and given a data segment of its
 *             own (axdp_stamp_tx_gather). HDR_LEN up to AXDP_TX_MAX_GATHER
 *             (128). The WQE is one WQEBB at every HDR_LEN.
 *   GATHER=0  inlined into the WQE (axdp_stamp_tx), the reference. HDR_LEN up
 *             to AXDP_TX_MAX_INLINE (64). The WQE is two WQEBBs above 18 bytes.
 *
 * The Makefile builds both from this file, gather_xdp_clone and
 * gather_xdp_clone_inline, at the same HDR_LEN: the frames on the wire are
 * byte-identical between the two, so the rates are directly comparable.
 * Against ../inline-xdp-clone (MODE 0, no header) they are not -- these frames
 * are HDR_LEN bytes longer. ../../gather-ab.py sweeps HDR_LEN.
 *
 * Packets shorter than HDR_LEN are dropped.
 */
#ifndef GATHER
#define GATHER 1
#endif
#ifndef HDR_LEN
#define HDR_LEN 12
#endif

#if HDR_LEN <= 0 || HDR_LEN % 4
#error "HDR_LEN must be a positive multiple of 4 (bpf_xdp_adjust_meta)"
#endif
#if GATHER && HDR_LEN > AXDP_TX_MAX_GATHER
#error "HDR_LEN over AXDP_TX_MAX_GATHER"
#endif
#if !GATHER && HDR_LEN > AXDP_TX_MAX_INLINE
#error "HDR_LEN over AXDP_TX_MAX_INLINE: use GATHER=1"
#endif

#define META_NEED (AXDP_TX_DESC_LEN + HDR_LEN)

#define TX_TAG 0

__u64 n_clone = 4;

/* See ../inline-xdp-clone: @cur_meta is a constant at both call sites on
 * purpose, the patched verifier refuses the clone action on a variable delta.
 */
static __always_inline int stamp(struct xdp_md *ctx, __u32 cur_meta) {
  void *data, *data_end, *meta;

  if (bpf_xdp_adjust_meta(ctx, -(int)(META_NEED - cur_meta)))
    return -1;

  /* Straight from the packet into the metadata, no stack buffer: the two
   * never overlap (the metadata ends where the data starts), and at HDR_LEN
   * 128 a stack copy would blow the BPF stack. Reading the packet is fine on
   * the shared-page path, only writing it is not.
   */
  data = (void *)(long)ctx->data;
  data_end = (void *)(long)ctx->data_end;
  meta = (void *)(long)ctx->data_meta;
  if (meta + META_NEED > data)
    return -1;
  if (data + HDR_LEN > data_end)
    return -1;

  __builtin_memcpy(meta + AXDP_TX_DESC_LEN, data, HDR_LEN);

#if GATHER
  return axdp_stamp_tx_gather(ctx, TX_TAG, HDR_LEN);
#else
  return axdp_stamp_tx(ctx, TX_TAG, HDR_LEN);
#endif
}

SEC("xdp")
int gather_xdp_clone(struct xdp_md *ctx) {
  void *data = (void *)(long)ctx->data;
  void *data_end = (void *)(long)ctx->data_end;
  void *data_meta = (void *)(long)ctx->data_meta;
  struct ethhdr *eth;
  struct iphdr *iph;
  struct udphdr *udph;
  __u32 ip_hdr_len;

  /* A copy: its index in front of the data. Plain actions only from here,
   * the clone action must stay reachable only where the metadata is absent.
   */
  if (data_meta + AXDP_CLONE_META_SIZE <= data) {
    __u32 num_copy = *(__u32 *)data_meta;

    if (num_copy == 0 || num_copy > n_clone)
      return XDP_DROP;
    if (stamp(ctx, AXDP_CLONE_META_SIZE))
      return XDP_DROP;
    return XDP_TX;
  }

  eth = data;
  if ((void *)(eth + 1) > data_end)
    return XDP_DROP;

  if (bpf_ntohs(eth->h_proto) != ETH_P_IP)
    return XDP_DROP;

  iph = (void *)(eth + 1);
  if ((void *)(iph + 1) > data_end)
    return XDP_DROP;

  if (iph->protocol != IPPROTO_UDP)
    return XDP_DROP;

  ip_hdr_len = iph->ihl * 4;
  udph = (void *)iph + ip_hdr_len;
  if ((void *)(udph + 1) > data_end)
    return XDP_DROP;

  if (stamp(ctx, 0))
    return XDP_DROP;

  /* n_clone == 0: one frame, same header, plain XDP_TX -- the reference row. */
  if (n_clone == 0)
    return XDP_TX;

  return XDP_CLONE_TX(n_clone);
}

char LICENSE[] SEC("license") = "GPL";
