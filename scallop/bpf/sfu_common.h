/* SPDX-License-Identifier: GPL-2.0 */
/* Shared between the XDP SFU data plane, its loader and its tests. */
#ifndef __SFU_COMMON_H__
#define __SFU_COMMON_H__

#include <linux/types.h>

#ifndef ETH_ALEN
#define ETH_ALEN 6
#endif

/* The original plus MLX5E_MAX_XDP_CLONES copies. */
#define SFU_MAX_RCV 65
/* The array is a power of two so that an index can be masked into it: the
 * verifier loses a bound checked on one register when clang indexes with a
 * copy of it ("R1 unbounded memory access"), and a mask on the index itself is
 * the one bound it keeps. Entries past SFU_MAX_RCV are never used.
 */
#define SFU_RCV_SLOTS 128
/* Overridable for the many-meetings bench (repbench/meetbench.py), which builds
 * its own objects into bpf/big/ with -DSFU_MAX_STREAMS=32768: a meeting of P
 * senders is P streams, and the bench needs enough of them for every meeting a
 * core can carry at 290 packets/s per sender. The default objects keep 4096.
 */
#ifndef SFU_MAX_STREAMS
#define SFU_MAX_STREAMS 4096
#endif
#define SFU_MAX_RW (SFU_MAX_STREAMS * 16)

/* L1T3 decode targets, as scallop's av1::svc::L1T3 numbers them. */
enum { SFU_TARGET_LO = 0, SFU_TARGET_MID = 1, SFU_TARGET_HI = 2 };

/* A sender's stream, as the data plane matches it: scallop's
 * SFUTable::Match{IPv4Port, SSRC}. The RTX ssrc gets an entry of its own with
 * the same receivers, as DataPlaneModel::addStream() does.
 */
struct sfu_key {
  __u32 src_ip;    /* network order */
  __u16 src_port;  /* network order */
  __u16 pad;
  __u32 ssrc;      /* host order */
};

/* One receiver of a stream: SFUTable::Action{to, svcConfig}. scallop's Stream
 * carries no MAC -- its Tofino path writes one constant -- so the loader
 * resolves it; here it is per receiver.
 */
struct sfu_rcv {
  __u32 ip;        /* network order */
  __u16 port;      /* network order */
  __u8 mac[ETH_ALEN];
  __u8 svc;        /* 1: L1T3 rate adaptation configured for this receiver */
  __u8 target;     /* SFU_TARGET_*: what it keeps when svc is set */
  __u16 pad;
};

struct sfu_stream {
  __u32 n;
  __u32 pad;
  struct sfu_rcv rcv[SFU_RCV_SLOTS];
};

/* Rewriter state is per (stream, receiver identity), never per copy index:
 * which receiver the original serves moves from packet to packet.
 */
struct sfu_rw_key {
  struct sfu_key stream;
  __u32 rcv_ip;
  __u16 rcv_port;
  __u16 pad;
};

struct sfu_cfg {
  __u32 sfu_ip;      /* network order: the SFU's media address */
  __u16 sfu_port;    /* network order: 3000 in scallop */
  __u8 self_mac[ETH_ALEN];
  __u8 dd_ext_id;    /* RTP header-extension id of the AV1 dependency descriptor */
  __u8 pad[3];
};

enum {
  SFU_ST_RTP = 0,     /* media packets matched to a stream */
  SFU_ST_RTP_NOMATCH,
  SFU_ST_DD,          /* ... carrying a dependency descriptor */
  SFU_ST_SR,          /* sender reports replicated */
  SFU_ST_PUNT,        /* STUN, RTCP feedback: up to the agent */
  SFU_ST_COPIES,      /* frames sent by copies */
  SFU_ST_LAYER_DROP,  /* per-receiver drops by rate adaptation */
  SFU_ST_ALL_DROP,    /* packets dropped for every receiver */
  SFU_ST_ERR,
  SFU_ST_MAX
};

#endif /* __SFU_COMMON_H__ */
