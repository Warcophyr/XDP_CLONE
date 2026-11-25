// SPDX-License-Identifier: GPL-2.0
// XDP packet replication with a devmap + BPF_F_BROADCAST (no XDP_CLONE patch
// needed).
//
// Requirements: Linux >= 5.13 (BPF_F_BROADCAST). Devmap egress programs (5.8+)
// are optional.
#define BPF_NO_GLOBAL_DATA
#include <linux/bpf.h>

#include <bpf/bpf_endian.h>
#include <bpf/bpf_helpers.h>
#include <linux/if_ether.h>
#include <linux/in.h>
#include <linux/ip.h>
#include <linux/udp.h>

/* Copies per packet, as XDP_CLONE_TX(n) counts them: the original is not one. */
#define MAX_CLONES 64
/* Frames per packet: the original and its copies. */
#define MAX_SLOTS (MAX_CLONES + 1)

#ifdef DEBUG
#define bpf_printk(fmt, ...)                                                   \
  ({                                                                           \
    char ____fmt[] = fmt;                                                      \
    bpf_trace_printk(____fmt, sizeof(____fmt), ##__VA_ARGS__);                 \
  })
#else
#define bpf_printk(fmt, ...) ({})
#endif

/*
 * One slot per transmitted *frame*. BPF_F_BROADCAST emits one frame per
 * populated slot and consumes the original in doing so, so n copies need
 * n + 1 slots. Userspace stores the *same* ifindex in slots 0..n_clone, and
 * the program then puts the original and n_clone copies on the wire out of
 * that interface -- the same n_clone + 1 frames as XDP_CLONE_TX(n_clone).
 */
struct {
  __uint(type, BPF_MAP_TYPE_DEVMAP);
  __uint(max_entries, MAX_SLOTS);
  __type(key, __u32);
  __type(value, __u32);
} tx_ports SEC(".maps");

/* Number of copies; tx_ports holds n_clone + 1 populated slots. */
__u64 n_clone = 4;

SEC("xdp") int xdp_bpf_f_broadcast(struct xdp_md *ctx) {
  void *data = (void *)(long)ctx->data;
  void *data_end = (void *)(long)ctx->data_end;

  bpf_printk("XDP: packet received, data %p, data_end %p\n", data, data_end);

  // Basic packet validation
  struct ethhdr *eth = data;
  if ((void *)(eth + 1) > data_end) {
    bpf_printk("XDP: Ethernet header validation failed\n");
    return XDP_DROP;
  }

  bpf_printk("XDP: Ethernet packet received, src %pM, dst %pM\n", eth->h_source,
             eth->h_dest);

  // Only process IP packets
  if (bpf_ntohs(eth->h_proto) != ETH_P_IP) {
    bpf_printk("XDP: Not an IP packet, proto %d\n", bpf_ntohs(eth->h_proto));
    return XDP_DROP;
  }

  struct iphdr *iph = (void *)(eth + 1);
  if ((void *)(iph + 1) > data_end) {
    bpf_printk("XDP: IP header validation failed\n");
    return XDP_DROP;
  }

  bpf_printk("XDP: IP packet received, src %pI4, dst %pI4\n", &iph->saddr,
             &iph->daddr);

  // Only process UDP packets
  if (iph->protocol != IPPROTO_UDP) {
    bpf_printk("XDP: Not a UDP packet, protocol %d\n", iph->protocol);
    return XDP_DROP;
  }

  __u32 ip_hdr_len = iph->ihl * 4;
  struct udphdr *udph = (void *)iph + ip_hdr_len;
  if ((void *)(udph + 1) > data_end) {
    bpf_printk("XDP: UDP header validation failed\n");
    return XDP_DROP;
  }

  bpf_printk("XDP: UDP packet received, src port %d, dst port %d\n",
             bpf_ntohs(udph->source), bpf_ntohs(udph->dest));

  // No clones requested: plain reflect (an empty broadcast map would drop).
  if (n_clone == 0) {
    return XDP_TX;
  }

  /*
   * Replicate to every populated slot of tx_ports. The key (0) is ignored in
   * broadcast mode. BPF_F_EXCLUDE_INGRESS is deliberately NOT set: the copies
   * leave through the interface the packet arrived on, like XDP_TX did.
   */
  return bpf_redirect_map(&tx_ports, 0, BPF_F_BROADCAST);
}

char LICENSE[] SEC("license") = "GPL";