// SPDX-License-Identifier: GPL-2.0
// Offline checks of V2 (xdp_clone_dscp) with BPF_PROG_TEST_RUN: no NIC, no
// traffic. The original branch is run with no metadata, a copy is simulated by
// handing the program 4 bytes of data_meta holding the copy index, exactly what
// the patched mlx5 driver does. Needs root (or CAP_BPF + CAP_NET_ADMIN).
#include <arpa/inet.h>
#include <bpf/bpf.h>
#include <bpf/libbpf.h>
#include <linux/if_ether.h>
#include <linux/ip.h>
#include <linux/udp.h>
#include <stdio.h>
#include <string.h>

#include "loader_util.h"
#include "xdp_clone_dscp.bpf.skel.h"

#define XDP_CLONE_TX(n) (((int)(n) << 5) | 6)
#define PKT_LEN 128
#define META 4

static int failures, checks;

#define CHECK(cond, ...)                                                       \
  do {                                                                         \
    checks++;                                                                  \
    if (!(cond)) {                                                             \
      failures++;                                                              \
      printf("FAIL %s:%d: ", __FILE__, __LINE__);                              \
      printf(__VA_ARGS__);                                                     \
      printf("\n");                                                            \
    }                                                                          \
  } while (0)

static unsigned short ip_csum(const void *hdr, int len) {
  const unsigned short *w = hdr;
  unsigned int sum = 0;
  for (int i = 0; i < len / 2; i++)
    sum += w[i];
  while (sum >> 16)
    sum = (sum & 0xffff) + (sum >> 16);
  return (unsigned short)~sum;
}

/* Eth/IPv4/UDP frame; @tos lets a test start from a pre-marked header. */
static void build_pkt(unsigned char *p, int proto, unsigned short dport,
                      unsigned char tos, const char *daddr) {
  memset(p, 0, PKT_LEN);
  struct ethhdr *eth = (void *)p;
  memset(eth->h_dest, 0x02, 6);
  memset(eth->h_source, 0x04, 6);
  eth->h_proto = htons(ETH_P_IP);

  struct iphdr *ip = (void *)(eth + 1);
  ip->version = 4;
  ip->ihl = 5;
  ip->tos = tos | 0x1; /* an ECN bit, which must survive */
  ip->tot_len = htons(PKT_LEN - sizeof(*eth));
  ip->id = htons(0x1234);
  ip->ttl = 64;
  ip->protocol = proto;
  ip->saddr = inet_addr("16.0.0.1");
  ip->daddr = inet_addr(daddr);
  ip->check = 0;
  ip->check = ip_csum(ip, sizeof(*ip));

  struct udphdr *udp = (void *)(ip + 1);
  udp->source = htons(1025);
  udp->dest = htons(dport);
  udp->len = htons(PKT_LEN - sizeof(*eth) - sizeof(*ip));
  for (int i = sizeof(*eth) + sizeof(*ip) + sizeof(*udp); i < PKT_LEN; i++)
    p[i] = (unsigned char)i;
}

struct result {
  int retval;
  unsigned char pkt[PKT_LEN];
};

/* Run on the original (idx == 0) or on copy @idx. */
static int run(int prog_fd, const unsigned char *pkt, unsigned int idx,
               struct result *r) {
  unsigned char in[META + PKT_LEN], out[META + PKT_LEN + 64];
  struct xdp_md ctx = {0};
  unsigned int off = idx ? META : 0;

  memcpy(in, &idx, META);
  memcpy(in + off, pkt, PKT_LEN);
  ctx.data_meta = 0;
  ctx.data = off; /* bytes of metadata in front of the packet */
  ctx.data_end = off + PKT_LEN;

  LIBBPF_OPTS(bpf_test_run_opts, opts, .data_in = in,
              .data_size_in = off + PKT_LEN, .data_out = out,
              .data_size_out = sizeof(out), .ctx_in = &ctx,
              .ctx_size_in = sizeof(ctx), .repeat = 1);
  int err = bpf_prog_test_run_opts(prog_fd, &opts);
  if (err)
    return err;
  r->retval = opts.retval;
  /* data_out starts at data_meta */
  memcpy(r->pkt, out + off, PKT_LEN);
  return 0;
}

static struct iphdr *iph_of(unsigned char *p) {
  return (struct iphdr *)(p + sizeof(struct ethhdr));
}

static void check_marked(struct result *r, const unsigned char *orig,
                         unsigned int want_path, const char *what) {
  struct iphdr *ip = iph_of(r->pkt);
  CHECK((ip->tos >> 2) == want_path, "%s: dscp %u, want %u", what,
        ip->tos >> 2, want_path);
  CHECK((ip->tos & 3) == 1, "%s: ECN bits not preserved (tos 0x%02x)", what,
        ip->tos);
  CHECK(ip_csum(ip, sizeof(*ip)) == 0, "%s: bad IPv4 checksum 0x%04x", what,
        ntohs(ip->check));
  /* only the tos byte and the checksum may differ */
  unsigned char a[PKT_LEN], b[PKT_LEN];
  memcpy(a, orig, PKT_LEN);
  memcpy(b, r->pkt, PKT_LEN);
  iph_of(a)->tos = iph_of(b)->tos = 0;
  iph_of(a)->check = iph_of(b)->check = 0;
  CHECK(!memcmp(a, b, PKT_LEN), "%s: bytes other than tos/check changed",
        what);
}

/* Original then every copy of it, copies starting from the original's output
 * (what the driver does: memcpy of the page after the verdict) and, separately,
 * from the untouched input, so either copy semantics is covered. */
static void check_fanout(struct xdp_clone_dscp_bpf *skel, unsigned char mask,
                         const char *daddr, const unsigned int *paths,
                         int npaths) {
  int fd = bpf_program__fd(skel->progs.xdp_clone_dscp);
  unsigned char pkt[PKT_LEN];
  struct result orig, copy;
  char what[96];

  build_pkt(pkt, IPPROTO_UDP, 9000, 0, daddr);
  CHECK(!run(fd, pkt, 0, &orig), "test_run failed");
  snprintf(what, sizeof(what), "mask 0x%02x original", mask);
  if (npaths == 1)
    CHECK(orig.retval == XDP_TX, "%s: retval %d, want XDP_TX", what,
          orig.retval);
  else
    CHECK(orig.retval == XDP_CLONE_TX(npaths - 1),
          "%s: retval 0x%x, want XDP_CLONE_TX(%d) = 0x%x", what, orig.retval,
          npaths - 1, XDP_CLONE_TX(npaths - 1));
  check_marked(&orig, pkt, paths[0], what);

  for (int i = 1; i < npaths; i++) {
    snprintf(what, sizeof(what), "mask 0x%02x copy %d (post-verdict)", mask, i);
    CHECK(!run(fd, orig.pkt, i, &copy), "test_run failed");
    CHECK(copy.retval == XDP_TX, "%s: retval %d, want XDP_TX", what,
          copy.retval);
    check_marked(&copy, pkt, paths[i], what);

    snprintf(what, sizeof(what), "mask 0x%02x copy %d (pre-verdict)", mask, i);
    CHECK(!run(fd, pkt, i, &copy), "test_run failed");
    check_marked(&copy, pkt, paths[i], what);
  }

  /* a copy index past the active paths is dropped */
  CHECK(!run(fd, orig.pkt, npaths, &copy), "test_run failed");
  CHECK(copy.retval == XDP_DROP, "mask 0x%02x copy %d past the end: retval %d",
        mask, npaths, copy.retval);
}

int main(void) {
  struct xdp_clone_dscp_bpf *skel;
  unsigned char pkt[PKT_LEN];
  struct result r;

  spirit_bump_memlock();
  skel = xdp_clone_dscp_bpf__open_and_load();
  if (!skel) {
    fprintf(stderr, "Failed to load xdp_clone_dscp (need root?)\n");
    return 1;
  }
  int fd = bpf_program__fd(skel->progs.xdp_clone_dscp);
  int pol = bpf_map__fd(skel->maps.dup_policy);

  /* default mask (no policy entry) */
  skel->data->default_mask = 0x1f;
  check_fanout(skel, 0x1f, "48.0.0.1", (unsigned int[]){1, 2, 3, 4, 5}, 5);
  skel->data->default_mask = 0x03;
  check_fanout(skel, 0x03, "48.0.0.1", (unsigned int[]){1, 2}, 2);
  skel->data->default_mask = 0x01;
  check_fanout(skel, 0x01, "48.0.0.1", (unsigned int[]){1}, 1);

  /* per-destination policy, with holes and without path 1 */
  unsigned int key = inet_addr("48.0.0.2");
  unsigned char m = 0x15;
  bpf_map_update_elem(pol, &key, &m, BPF_ANY);
  check_fanout(skel, 0x15, "48.0.0.2", (unsigned int[]){1, 3, 5}, 3);
  m = 0x06;
  bpf_map_update_elem(pol, &key, &m, BPF_ANY);
  check_fanout(skel, 0x06, "48.0.0.2", (unsigned int[]){2, 3}, 2);
  m = 0xfe;
  bpf_map_update_elem(pol, &key, &m, BPF_ANY);
  check_fanout(skel, 0xfe, "48.0.0.2",
               (unsigned int[]){2, 3, 4, 5, 6, 7, 8}, 7);

  /* off: 0x00 and 0xff (SPIRIT's deactivation) -> plain XDP_TX, unmarked */
  unsigned char offs[] = {0x00, 0xff};
  for (int i = 0; i < 2; i++) {
    bpf_map_update_elem(pol, &key, &offs[i], BPF_ANY);
    build_pkt(pkt, IPPROTO_UDP, 9000, 0, "48.0.0.2");
    run(fd, pkt, 0, &r);
    CHECK(r.retval == XDP_TX, "mask 0x%02x: retval %d, want XDP_TX", offs[i],
          r.retval);
    CHECK(!memcmp(r.pkt, pkt, PKT_LEN), "mask 0x%02x: packet modified",
          offs[i]);
  }

  /* latency probe: cloned like anything else unless --probe, then an
   * untouched XDP_TX even with duplication on */
  skel->data->default_mask = 0x1f;
  build_pkt(pkt, IPPROTO_UDP, 8902, 0, "48.0.0.1");
  run(fd, pkt, 0, &r);
  CHECK(r.retval == XDP_CLONE_TX(4), "probe, bypass off: retval 0x%x",
        r.retval);
  skel->bss->probe_bypass = 1;
  run(fd, pkt, 0, &r);
  CHECK(r.retval == XDP_TX && !memcmp(r.pkt, pkt, PKT_LEN),
        "probe: retval %d or packet modified", r.retval);
  skel->bss->probe_bypass = 0;

  /* not UDP -> XDP_PASS */
  build_pkt(pkt, IPPROTO_TCP, 9000, 0, "48.0.0.1");
  run(fd, pkt, 0, &r);
  CHECK(r.retval == XDP_PASS, "tcp: retval %d, want XDP_PASS", r.retval);

  xdp_clone_dscp_bpf__destroy(skel);
  printf("%d/%d checks passed\n", checks - failures, checks);
  return failures ? 1 : 0;
}
