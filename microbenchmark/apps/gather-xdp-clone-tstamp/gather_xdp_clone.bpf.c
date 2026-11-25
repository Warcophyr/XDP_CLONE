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

/* Latency counterpart of ../gather-xdp-clone: gather vs inline header, on the
 * driver's shared-page clone path.
 *
 * Unlike ../inline-xdp-clone-tstamp, this stamps the *original*, so all n+1
 * frames come out of the one RX page, the same datapath the throughput app
 * measures. That app's README note says nothing stops the latency app from
 * doing so now that the per-copy payload edit is gone. What used to stop it
 * was bpf_xdp_adjust_head(), the replace that app does in the program, which
 * writes the packet. Here the replace is the driver's (AXDP_TX_REPLACE): it
 * leaves the packet's first HDR_LEN bytes out of the DMA and the header stands
 * in for them. The program never writes the packet, only its metadata.
 *
 * The header is the packet's own first HDR_LEN bytes (12: the MAC pair), so
 * every frame that leaves is byte-identical to what ../xdp-clone-tstamp sends:
 * same bytes, same length, same fanout. GATHER picks how the header reaches
 * the NIC, and the Makefile builds both from this file:
 *
 *   gather_xdp_clone         GATHER=1  header ring + its own data segment
 *   gather_xdp_clone_inline  GATHER=0  WQE inline header, the reference
 *
 * so the latency difference between the two is the mechanism and nothing else.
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

/* The load stream, which gets cloned, and the probe stream, which is bounced
 * back untouched so the generator times one frame per packet it sent. See
 * ../xdp-clone-tstamp.
 */
#define UDP_PORT_LOAD 8901
#define UDP_PORT_PROBE 8902

__u64 n_clone = 4;

/* Hand the packet's first HDR_LEN bytes to the NIC as the header, replacing
 * them: the frame comes out unchanged.
 *
 * @cur_meta is how wide the metadata area is on entry: 4 bytes on a copy (the
 * driver put the copy index there), 0 on an original. A constant at every call
 * site on purpose: with a variable delta the patched verifier refuses the clone
 * action.
 *
 * Returns 0, or -1 if the packet cannot take the header.
 */
static __always_inline int stamp_replace(struct xdp_md *ctx, __u32 cur_meta) {
  void *data, *data_end, *meta;

  if (bpf_xdp_adjust_meta(ctx, -(int)(META_NEED - cur_meta)))
    return -1;

  /* Every pointer taken before that call is stale now. Packet to metadata
   * directly: the two do not overlap, and reading the packet is allowed on
   * the shared page (only writing it is not).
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
  return axdp_stamp_tx_gather_replace(ctx, TX_TAG, HDR_LEN);
#else
  return axdp_stamp_tx_replace(ctx, TX_TAG, HDR_LEN);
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

  if (bpf_ntohs(udph->dest) == UDP_PORT_PROBE)
    return XDP_TX;

  if (bpf_ntohs(udph->dest) != UDP_PORT_LOAD)
    return XDP_DROP;

  /* A copy carries its index in the four bytes in front of the data. Plain
   * actions only from here: the clone action must stay reachable only where
   * that metadata is absent, or the patched verifier calls it a nested clone.
   */
  if (data_meta + AXDP_CLONE_META_SIZE <= data) {
    __u32 num_copy = *(__u32 *)data_meta;

    if (num_copy == 0 || num_copy > n_clone)
      return XDP_DROP;
    if (stamp_replace(ctx, AXDP_CLONE_META_SIZE))
      return XDP_DROP;
    return XDP_TX;
  }

  /* No copies asked for: a plain XDP_TX and no header, the same code path as
   * ../xdp-clone-tstamp and ../inline-xdp-clone-tstamp at copies=0. The
   * shared reference row, identical in both builds.
   */
  if (n_clone == 0)
    return XDP_TX;

  /* The stamp on the original is what asks for the shared-page path. */
  if (stamp_replace(ctx, 0))
    return XDP_DROP;

  return XDP_CLONE_TX(n_clone);
}

char LICENSE[] SEC("license") = "GPL";
