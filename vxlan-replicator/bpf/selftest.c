/* SPDX-License-Identifier: GPL-2.0 */
/* Offline check of the XDP replicator, with BPF_PROG_TEST_RUN: no traffic, no
 * patched driver. It runs the program the way the driver would -- once on the
 * original, then once per copy with the 1-based index in four bytes of
 * metadata -- and checks the verdicts and every outer header that comes out.
 *
 *   sudo bpf/selftest bpf/vrep.bpf.o
 *   sudo bpf/selftest bpf/vrep_inline.bpf.o
 *
 * Flood list: VNI 100 -> VTEPs 10.200.0.1..5, with the leaf (10.200.0.3) on
 * it, so split horizon is exercised: 4 frames out, and none to the leaf.
 * On the copy path the copies are made from the *rewritten* original, as the
 * driver does; on the inline path from the untouched one, and each copy's
 * header is read from its metadata (AXDP_TX_REPLACE).
 */
#include <arpa/inet.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include <bpf/bpf.h>
#include <bpf/libbpf.h>
#include <linux/if_ether.h>
#include <linux/ip.h>
#include <linux/udp.h>

typedef unsigned int __u32;
#include "vrep_common.h"

#define AXDP_TX_MAGIC 0xa7d9c0deu
#define AXDP_TX_REPLACE 0x80000000u
#define N_VTEPS 5
#define LEAF 3 /* 10.200.0.3 */

static int fails;
#define CHECK(c, ...) do { if (!(c)) { fails++; printf("FAIL: " __VA_ARGS__); printf("\n"); } } while (0)

static void build(unsigned char *p, int len) {
  struct ethhdr *e = (void *)p;
  struct iphdr *ip = (void *)(e + 1);
  struct udphdr *u = (void *)(ip + 1);
  struct vxlan_h *vx = (void *)(u + 1);

  memset(p, 0x42, len);
  memset(e->h_dest, 0xaa, 6);
  memset(e->h_source, 0xbb, 6);
  e->h_proto = htons(ETH_P_IP);
  memset(ip, 0, sizeof(*ip));
  ip->version = 4; ip->ihl = 5; ip->ttl = 64; ip->protocol = IPPROTO_UDP;
  ip->tot_len = htons(len - 14);
  inet_pton(AF_INET, "10.200.0.3", &ip->saddr);
  inet_pton(AF_INET, "192.168.101.1", &ip->daddr);
  u->source = htons(49152); u->dest = htons(4789); u->len = htons(len - 34); u->check = 0x1234;
  memset(vx, 0, sizeof(*vx));
  vx->flags = 0x08; vx->vni[2] = 100;
}

static unsigned short csum(const void *h) {
  const unsigned short *w = h;
  unsigned int s = 0;
  for (int i = 0; i < 10; i++) s += ntohs(w[i]);
  while (s >> 16) s = (s & 0xffff) + (s >> 16);
  return (unsigned short)~s;
}

/* Check one emitted outer header against VTEP @want (1-based host part). */
static void check_hdr(const unsigned char *h, int want, const char *who) {
  const struct ethhdr *e = (const void *)h;
  const struct iphdr *ip = (const void *)(e + 1);
  const struct udphdr *u = (const void *)(ip + 1);
  char a[32];

  inet_ntop(AF_INET, &ip->daddr, a, sizeof(a));
  CHECK(e->h_dest[5] == want && e->h_dest[0] == 0x02, "%s: next hop %02x", who, e->h_dest[5]);
  CHECK(e->h_source[0] == 0x02 && e->h_source[5] == 0xee, "%s: source MAC", who);
  CHECK(((ntohl(ip->daddr)) & 0xff) == (unsigned)want, "%s: daddr %s, want .%d", who, a, want);
  CHECK(csum(ip) == 0, "%s: bad IP checksum", who);
  CHECK(u->check == 0, "%s: UDP checksum not cleared", who);
  CHECK(u->dest == htons(4789), "%s: UDP port", who);
  printf("  %-9s -> %s\n", who, a);
}

int main(int argc, char **argv) {
  unsigned char pkt[256], in[512], out[512];
  struct bpf_object *obj;
  struct bpf_program *prog;
  struct vrep_cfg c = {0};
  static struct vrep_flood f;
  int inline_build, fd, ret, seen[N_VTEPS + 1] = {0};
  __u32 zero = 0, vni = 100, ncopies;

  if (argc < 2) { fprintf(stderr, "usage: %s <vrep*.bpf.o>\n", argv[0]); return 2; }
  inline_build = strstr(argv[1], "inline") != NULL;
  obj = bpf_object__open_file(argv[1], NULL);
  if (!obj || bpf_object__load(obj)) { fprintf(stderr, "load failed\n"); return 2; }
  prog = bpf_object__find_program_by_name(obj, "vrep_xdp");
  fd = bpf_program__fd(prog);

  inet_pton(AF_INET, "192.168.101.1", &c.self_ip);
  c.port = htons(4789);
  memcpy(c.self_mac, "\x02\x00\x00\x00\x00\xee", 6);
  bpf_map_update_elem(bpf_object__find_map_fd_by_name(obj, "cfg"), &zero, &c, 0);
  f.n = N_VTEPS;
  for (int i = 0; i < N_VTEPS; i++) {
    char a[32];
    snprintf(a, sizeof(a), "10.200.0.%d", i + 1);
    inet_pton(AF_INET, a, &f.v[i].addr);
    memcpy(f.v[i].eth, "\x02\x00\x00\x00\x00\x00", 6);
    f.v[i].eth[5] = i + 1;
  }
  bpf_map_update_elem(bpf_object__find_map_fd_by_name(obj, "flood"), &vni, &f, 0);

  build(pkt, sizeof(pkt));
  printf("%s build, VNI 100, VTEPs .1-.%d, leaf .%d\n", inline_build ? "inline" : "copy",
         N_VTEPS, LEAF);

  /* The original. */
  {
    LIBBPF_OPTS(bpf_test_run_opts, o, .data_in = pkt, .data_size_in = sizeof(pkt),
                .data_out = out, .data_size_out = sizeof(out));
    CHECK(bpf_prog_test_run_opts(fd, &o) == 0, "test_run original");
    ret = o.retval;
    CHECK((ret & 31) == 6, "original verdict %d is not XDP_CLONE_TX", ret);
    ncopies = ret >> 5;
    CHECK(ncopies == N_VTEPS - 2, "asked for %u copies, want %d", ncopies, N_VTEPS - 2);
    if (!inline_build) {
      check_hdr(out, 1, "original");
      memcpy(pkt, out, sizeof(pkt)); /* the driver copies the rewritten frame */
    } else {
      /* test_run hands back the metadata in front of the data. */
      unsigned meta = o.data_size_out - sizeof(pkt);
      CHECK(meta >= 12 + 42, "original: only %u bytes of metadata", meta);
      CHECK(memcmp(out + meta, pkt, sizeof(pkt)) == 0, "inline build wrote into the packet");
      CHECK(((__u32 *)out)[2] == AXDP_TX_MAGIC, "original: no descriptor magic");
      check_hdr(out + 12, 1, "original");
    }
    seen[1]++;
  }

  /* The copies, index 1..n in four bytes of metadata. */
  for (__u32 k = 1; k <= ncopies; k++) {
    char who[16];
    struct xdp_md ctx = {.data = 4, .data_end = 4 + sizeof(pkt)};
    LIBBPF_OPTS(bpf_test_run_opts, o, .data_in = in, .data_size_in = 4 + sizeof(pkt),
                .data_out = out, .data_size_out = sizeof(out),
                .ctx_in = &ctx, .ctx_size_in = sizeof(ctx));
    memcpy(in, &k, 4);
    memcpy(in + 4, pkt, sizeof(pkt));
    snprintf(who, sizeof(who), "copy %u", k);
    CHECK(bpf_prog_test_run_opts(fd, &o) == 0, "test_run %s", who);
    CHECK(o.retval == XDP_TX, "%s verdict %d", who, o.retval);
    /* test_run hands back the metadata in front of the data. */
    unsigned meta = o.data_size_out - sizeof(pkt);
    if (!inline_build) {
      const struct iphdr *ip = (const void *)(out + meta + 14);
      CHECK(meta == 4, "%s: %u bytes of metadata, want the 4 it came with", who, meta);
      check_hdr(out + meta, ntohl(ip->daddr) & 0xff, who);
      seen[ntohl(ip->daddr) & 0xff]++;
    } else {
      __u32 *desc = (__u32 *)out;
      CHECK(meta >= 12 + 42, "%s: only %u bytes of metadata", who, meta);
      CHECK(desc[2] == AXDP_TX_MAGIC, "%s: no descriptor magic", who);
      CHECK(desc[1] == (42 | AXDP_TX_REPLACE), "%s: descriptor len/flags %#x", who, desc[1]);
      CHECK(memcmp(out + meta, pkt, sizeof(pkt)) == 0, "%s: packet was written", who);
      const struct iphdr *ip = (const void *)(out + 12 + 14);
      check_hdr(out + 12, ntohl(ip->daddr) & 0xff, who);
      seen[ntohl(ip->daddr) & 0xff]++;
    }
  }

  CHECK(seen[LEAF] == 0, "a frame went back to the leaf");
  for (int i = 1; i <= N_VTEPS; i++)
    if (i != LEAF) CHECK(seen[i] == 1, "VTEP .%d got %d frames", i, seen[i]);

  printf(fails ? "%d FAILED\n" : "all good\n", fails);
  return fails != 0;
}
