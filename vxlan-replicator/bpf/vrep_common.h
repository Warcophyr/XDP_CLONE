/* SPDX-License-Identifier: GPL-2.0 */
/* Shared between the replicator programs (XDP and TC) and their loader. */
#ifndef __VREP_COMMON_H__
#define __VREP_COMMON_H__

#ifndef ETH_ALEN
#define ETH_ALEN 6
#endif

#define VREP_VXLAN_PORT 4789

/* One frame in, at most this many out: the original plus 64 copies, which is
 * the driver's hard cap (MLX5E_MAX_XDP_CLONES). A flood list may hold one more
 * entry than that, because the ingress VTEP is skipped when it is on its own
 * list (split horizon), and that leaves 65.
 */
#define VREP_MAX_OUT 65
#define VREP_MAX_VTEPS (VREP_MAX_OUT + 1)
#define VREP_MAX_VNIS 16384

struct vrep_vtep {
  __u32 addr;         /* network order */
  __u8 eth[ETH_ALEN]; /* next hop for that address */
  __u16 pad;
};

/* The flood list of one VNI: every remote VTEP that gets BUM traffic. */
struct vrep_flood {
  __u32 n;
  struct vrep_vtep v[VREP_MAX_VTEPS];
};

struct vrep_cfg {
  __u32 self_ip;      /* network order: the replicator's tunnel address */
  __u16 port;         /* network order */
  __u8 self_mac[ETH_ALEN];
};

/* The 8-byte VXLAN header (RFC 7348). */
struct vxlan_h {
  __u8 flags;         /* 0x08: the VNI is valid */
  __u8 rsvd1[3];
  __u8 vni[3];
  __u8 rsvd2;
};

#define VXLAN_FLAG_VNI 0x08

#endif /* __VREP_COMMON_H__ */
