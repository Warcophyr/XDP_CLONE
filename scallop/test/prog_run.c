// SPDX-License-Identifier: GPL-2.0
/* Run bpf/sfu.bpf.o in the kernel on synthetic RTP, with no NIC and no wire:
 * BPF_PROG_TEST_RUN, once for the original and once per copy, the way the
 * clone driver runs it -- each copy gets its 1-based index in four bytes of
 * metadata and starts from the previous copy's bytes -- and every frame is
 * checked against a model of what scallop's data plane should send.
 *
 *   sudo test/prog_run bpf/sfu.bpf.o [packets]
 *
 * The model is the same L1T3 rule and the same rewriter (bpf/seq_rewriter.h,
 * itself checked against scallop's C++ by test/rewriter_diff), applied per
 * receiver to the sender's own sequence number -- i.e. without the two bugs of
 * data_plane_model.cc the program does not reproduce. What is checked per
 * receiver: whether it got the packet, and if so the destination MAC, IP and
 * port, the SFU as source, the IP checksum, the UDP checksum zeroed, and the
 * RTP sequence number. Plus: STUN and RTCP feedback go up (XDP_PASS), sender
 * reports are replicated untouched, an unknown SSRC goes up.
 *
 * Runs pinned to one CPU: the original leaves the copies a per-CPU slot.
 *
 * The other builds, told apart by the object (sfu_inline / sfu_gather /
 * sfu_bcast), are run the way their driver path runs them:
 *   - inline and gather: the shared page. Every copy starts from the original's
 *     bytes, which no run may change; each run's frame is the header in its
 *     descriptor standing in for the packet's first bytes. Checked too: the
 *     packet left untouched, the descriptor's magic, REPLACE, and GATHER
 *     exactly in the gather build.
 *   - bcast: the original must leave the packet as it came and return
 *     XDP_REDIRECT with its parse in the metadata; sfu_bcast_egress (loaded as a
 *     plain XDP program -- test runs refuse the devmap attach type) then runs
 *     once per frame on a clone of it, frame j for receiver j.
 */
#define _GNU_SOURCE
#include <arpa/inet.h>
#include <errno.h>
#include <linux/bpf.h>
#include <sched.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include <bpf/bpf.h>
#include <bpf/libbpf.h>

#include "sfu_common.h"
#include "seq_rewriter.h"

#define XDP_CLONE_TX_ACT 6
#define DD_ID 12
#define NRCV 6

static const uint8_t SELF_MAC[6] = {0x02, 0x5f, 0x00, 0x00, 0x00, 0x01};
static const uint8_t SND_MAC[6] = {0x02, 0x5e, 0x00, 0x00, 0x00, 0x02};
static uint32_t SFU_IP, SND_IP;
static const uint16_t SFU_PORT = 3000, SND_PORT = 5000;
static const uint32_t SSRC = 0x11223344, SSRC_AUDIO = 0x55667788;

static int prog_fd, eg_fd, fd_streams, fd_cfg, fd_rw, fd_bseq;
enum { M_PLAIN, M_INLINE, M_GATHER, M_BCAST };
static int mode;

#define AXDP_MAGIC 0xa7d9c0deu
#define AXDP_REPLACE 0x80000000u
#define AXDP_GATHER 0x40000000u
#define AXDP_DESC_LEN 12
static long failures, checks;

#define FAIL(...)                                                                      \
  do {                                                                                 \
    if (failures < 20) fprintf(stderr, "FAIL: " __VA_ARGS__);                          \
    failures++;                                                                        \
  } while (0)

struct rcv_model {
  struct sfu_rcv r;
  struct seq_rewriter rw;
};
static struct rcv_model rcv[NRCV];

static uint16_t csum16(const void *p, int len) {
  const uint8_t *b = p;
  uint32_t s = 0;
  for (int i = 0; i + 1 < len; i += 2) s += (b[i] << 8) | b[i + 1];
  while (s >> 16) s = (s & 0xffff) + (s >> 16);
  return (uint16_t)~s;
}

/* eth/IPv4/UDP from the sender to the SFU, then @l7 of @l7len bytes. */
static int build(uint8_t *f, const uint8_t *l7, int l7len) {
  memset(f, 0, 42);
  memcpy(f, SELF_MAC, 6);
  memcpy(f + 6, SND_MAC, 6);
  f[12] = 0x08;
  f[13] = 0x00;
  uint8_t *ip = f + 14;
  ip[0] = 0x45;
  *(uint16_t *)(ip + 2) = htons(20 + 8 + l7len);
  ip[8] = 64;
  ip[9] = 17;
  memcpy(ip + 12, &SND_IP, 4);
  memcpy(ip + 16, &SFU_IP, 4);
  *(uint16_t *)(ip + 10) = htons(csum16(ip, 20)) ;
  uint8_t *udp = ip + 20;
  *(uint16_t *)udp = htons(SND_PORT);
  *(uint16_t *)(udp + 2) = htons(SFU_PORT);
  *(uint16_t *)(udp + 4) = htons(8 + l7len);
  *(uint16_t *)(udp + 6) = htons(0x1234);   /* a sender checksum the SFU must zero */
  memcpy(f + 42, l7, l7len);
  return 42 + l7len;
}

/* RTP with header extensions: abs-send-time (id 2, 3 bytes), mid (id 9, 1 byte)
 * and the dependency descriptor, one-byte or two-byte profile; or none.
 */
static int rtp(uint8_t *b, uint32_t ssrc, uint16_t seq, int dd_kind, uint16_t frame,
               int tid, int start, int end) {
  int o = 12, ext_start;
  b[0] = 0x80 | (dd_kind ? 0x10 : 0);
  b[1] = 45;
  *(uint16_t *)(b + 2) = htons(seq);
  *(uint32_t *)(b + 4) = htonl(1000 + seq);
  *(uint32_t *)(b + 8) = htonl(ssrc);
  if (dd_kind) {
    uint8_t d0 = (start << 7) | (end << 6) | (tid & 0x3f);
    ext_start = o;
    o += 4;
    if (dd_kind == 1) {               /* one-byte profile */
      b[o++] = (2 << 4) | 2; b[o++] = 1; b[o++] = 2; b[o++] = 3;
      b[o++] = (9 << 4) | 0; b[o++] = '0';
      b[o++] = (DD_ID << 4) | 2; b[o++] = d0; b[o++] = frame >> 8; b[o++] = frame & 0xff;
    } else {                          /* two-byte profile, an extended descriptor */
      b[o++] = 2; b[o++] = 3; b[o++] = 1; b[o++] = 2; b[o++] = 3;
      b[o++] = DD_ID; b[o++] = 20; b[o++] = d0; b[o++] = frame >> 8; b[o++] = frame & 0xff;
      memset(b + o, 0xab, 17); o += 17;
    }
    while ((o - ext_start - 4) % 4) b[o++] = 0;
    b[ext_start] = dd_kind == 1 ? 0xBE : 0x10;
    b[ext_start + 1] = dd_kind == 1 ? 0xDE : 0x00;
    *(uint16_t *)(b + ext_start + 2) = htons((o - ext_start - 4) / 4);
  }
  memset(b + o, 0x55, 100);          /* payload */
  return o + 100;
}

static int run_fd(int fd, uint8_t *in, int inlen, int metalen, uint8_t *out, int *outlen) {
  struct xdp_md ctx = {.data = metalen, .data_end = inlen};
  LIBBPF_OPTS(bpf_test_run_opts, o, .data_in = in, .data_size_in = inlen, .data_out = out,
              .data_size_out = 2048, .repeat = 1);
  if (metalen) {
    o.ctx_in = &ctx;
    o.ctx_size_in = sizeof(ctx);
  }
  if (bpf_prog_test_run_opts(fd, &o)) {
    perror("bpf_prog_test_run_opts");
    exit(2);
  }
  *outlen = o.data_size_out;
  return o.retval;
}

static int run(uint8_t *in, int inlen, int metalen, uint8_t *out, int *outlen) {
  return run_fd(prog_fd, in, inlen, metalen, out, outlen);
}

/* The frame the NIC sends for a stamped run: the descriptor's header in place
 * of the packet's first bytes. @out is the run's output (metadata, then the
 * packet), @orig the packet as it came in. Returns the frame's length, or -1.
 */
static int unstamp(const uint8_t *out, int outlen, const uint8_t *orig, int len, uint8_t *frame,
                   const char *what) {
  int metalen = outlen - len;
  uint32_t w[3];

  checks++;
  if (metalen < AXDP_DESC_LEN) { FAIL("%s: no descriptor (%d bytes of metadata)\n", what, metalen); return -1; }
  if (memcmp(out + metalen, orig, len)) { FAIL("%s: the packet was written\n", what); return -1; }
  memcpy(w, out, sizeof(w));
  uint32_t hlen = w[1] & 0xffff;
  if (w[2] != AXDP_MAGIC) { FAIL("%s: descriptor magic %#x\n", what, w[2]); return -1; }
  if (!(w[1] & AXDP_REPLACE)) { FAIL("%s: not a REPLACE\n", what); return -1; }
  if (!!(w[1] & AXDP_GATHER) != (mode == M_GATHER)) { FAIL("%s: GATHER flag %#x\n", what, w[1]); return -1; }
  if ((int)hlen > metalen - AXDP_DESC_LEN || (int)hlen > len) { FAIL("%s: header %u\n", what, hlen); return -1; }
  memcpy(frame, out + AXDP_DESC_LEN, hlen);
  memcpy(frame + hlen, orig + hlen, len - hlen);
  return len;
}

static void reset_bseq(void) {
  int ncpu = libbpf_num_possible_cpus();
  uint64_t *v = calloc(ncpu, sizeof(*v));
  uint32_t zero = 0;

  if (fd_bseq >= 0) bpf_map_update_elem(fd_bseq, &zero, v, BPF_ANY);
  free(v);
}

static int l1t3_drop_host(const struct sfu_rcv *r, int tid) {
  int m = tid % 5;
  if (!r->svc || r->target >= SFU_TARGET_HI) return 0;
  if (r->target == SFU_TARGET_MID) return m == 3 || m == 4;
  return m == 2 || m == 3 || m == 4;
}

/* One frame as receiver @k should get it. */
static void check_frame(const uint8_t *f, int len, int k, int want_seq, const char *what) {
  checks++;
  if (len < 46) { FAIL("%s: short frame %d\n", what, len); return; }
  const uint8_t *ip = f + 14, *udp = f + 34;
  uint32_t dst, src;
  memcpy(&dst, ip + 16, 4);
  memcpy(&src, ip + 12, 4);
  if (memcmp(f, rcv[k].r.mac, 6) || memcmp(f + 6, SELF_MAC, 6))
    FAIL("%s: rcv %d MACs wrong\n", what, k);
  if (dst != rcv[k].r.ip || src != SFU_IP) FAIL("%s: rcv %d addresses wrong\n", what, k);
  if (*(uint16_t *)udp != htons(SFU_PORT) || *(uint16_t *)(udp + 2) != rcv[k].r.port)
    FAIL("%s: rcv %d ports wrong\n", what, k);
  if (*(uint16_t *)(udp + 6) != 0) FAIL("%s: rcv %d udp checksum not zero\n", what, k);
  if (csum16(ip, 20) != 0) FAIL("%s: rcv %d ip checksum bad\n", what, k);
  if (want_seq >= 0 && ntohs(*(uint16_t *)(f + 44)) != want_seq)
    FAIL("%s: rcv %d seq %u, want %d\n", what, k, ntohs(*(uint16_t *)(f + 44)), want_seq);
}

/* Send one RTP packet through the program and check every receiver. */
static void media(uint16_t seq, int dd_kind, uint16_t frame, int tid, int start, int end, int n,
                  uint32_t ssrc) {
  uint8_t l7[512], f[2048], out[2048], in[2048];
  int len = build(f, l7, rtp(l7, ssrc, seq, dd_kind, frame, tid, start, end));
  int want[NRCV], keep[NRCV], r0 = -1, mark = sr_mark(start, end);
  char what[96];

  for (int k = 0; k < n; k++) {
    int drop = dd_kind ? l1t3_drop_host(&rcv[k].r, tid) : 0;
    keep[k] = !drop;
    want[k] = dd_kind ? sr_update(&rcv[k].rw, frame, seq, mark, drop) : seq;
    if (!drop && r0 < 0) r0 = k;
  }

  int outlen, ret = run(f, len, 0, out, &outlen);
  snprintf(what, sizeof(what), "seq %u frame %u tid %d dd %d", seq, frame, tid, dd_kind);
  checks++;
  if (r0 < 0) {
    if (ret != XDP_DROP) FAIL("%s: all drop, ret %d\n", what, ret);
    return;
  }
  if (mode == M_BCAST && n > 1) {
    uint8_t eout[2048];
    int metalen = outlen - len, elen;

    if (ret != XDP_REDIRECT) { FAIL("%s: ret %d, want XDP_REDIRECT\n", what, ret); return; }
    checks++;
    if (metalen <= 0 || memcmp(out + metalen, f, len)) { FAIL("%s: ingress wrote the packet\n", what); return; }
    for (int j = 0; j < n; j++) {
      int r = run_fd(eg_fd, out, outlen, metalen, eout, &elen);
      checks++;
      if (keep[j]) {
        if (r != XDP_PASS) { FAIL("%s: frame %d ret %d, want PASS\n", what, j, r); continue; }
        check_frame(eout + metalen, elen - metalen, j, want[j], what);
      } else if (r != XDP_DROP) {
        FAIL("%s: frame %d ret %d, want DROP\n", what, j, r);
      }
    }
    return;
  }
  int copies = (ret & 0x1f) == XDP_CLONE_TX_ACT ? ret >> 5 : (ret == XDP_TX ? 0 : -1);
  if (copies != n - 1) {
    FAIL("%s: ret %#x, want %d copies\n", what, ret, n - 1);
    return;
  }
  if (mode == M_INLINE || mode == M_GATHER) {
    uint8_t fr[2048];
    int fl = unstamp(out, outlen, f, len, fr, what);

    if (fl > 0) check_frame(fr, fl, r0, want[r0], what);
    for (int i = 1; i <= copies; i++) {
      int k = i - 1 >= r0 ? i : i - 1;
      uint32_t idx = i;
      memcpy(in, &idx, 4);
      memcpy(in + 4, f, len);
      int r = run(in, len + 4, 4, out, &outlen);
      checks++;
      if (keep[k]) {
        if (r != XDP_TX) { FAIL("%s: copy %d (rcv %d) ret %d, want TX\n", what, i, k, r); continue; }
        fl = unstamp(out, outlen, f, len, fr, what);
        if (fl > 0) check_frame(fr, fl, k, want[k], what);
      } else if (r != XDP_DROP) {
        FAIL("%s: copy %d (rcv %d) ret %d, want DROP\n", what, i, k, r);
      }
    }
    return;
  }
  check_frame(out, outlen, r0, want[r0], what);

  /* Copies: index i serves the i-th receiver other than r0, starting from the
   * previous emission's bytes.
   */
  uint8_t prev[2048];
  int prevlen = outlen;
  memcpy(prev, out, outlen);
  for (int i = 1; i <= copies; i++) {
    int k = i - 1 >= r0 ? i : i - 1;
    uint32_t idx = i;
    memcpy(in, &idx, 4);
    memcpy(in + 4, prev, prevlen);
    int r = run(in, prevlen + 4, 4, out, &outlen);
    checks++;
    if (keep[k]) {
      if (r != XDP_TX) { FAIL("%s: copy %d (rcv %d) ret %d, want TX\n", what, i, k, r); continue; }
      check_frame(out + 4, outlen - 4, k, want[k], what);
      prevlen = outlen - 4;
      memcpy(prev, out + 4, prevlen);
    } else if (r != XDP_DROP) {
      FAIL("%s: copy %d (rcv %d) ret %d, want DROP\n", what, i, k, r);
    }
  }
}

static void add_stream(uint32_t ssrc, int n) {
  struct sfu_key k = {.src_ip = SND_IP, .src_port = htons(SND_PORT), .ssrc = ssrc};
  struct sfu_stream s;
  memset(&s, 0, sizeof(s));
  s.n = n;
  for (int i = 0; i < n; i++) s.rcv[i] = rcv[i].r;
  if (bpf_map_update_elem(fd_streams, &k, &s, BPF_ANY)) { perror("streams"); exit(2); }
}

int main(int argc, char **argv) {
  const char *obj_path = argc > 1 ? argv[1] : "bpf/sfu.bpf.o";
  int npkts = argc > 2 ? atoi(argv[2]) : 20000;
  cpu_set_t cpus;
  CPU_ZERO(&cpus);
  CPU_SET(28, &cpus);
  sched_setaffinity(0, sizeof(cpus), &cpus);

  inet_pton(AF_INET, "10.0.0.1", &SFU_IP);
  inet_pton(AF_INET, "10.0.0.2", &SND_IP);

  struct bpf_object *obj = bpf_object__open_file(obj_path, NULL);
  if (!obj) { fprintf(stderr, "open %s failed\n", obj_path); return 2; }
  struct bpf_program *eg = bpf_object__find_program_by_name(obj, "sfu_bcast_egress");
  if (eg) {
    mode = M_BCAST;
    bpf_program__set_expected_attach_type(eg, BPF_XDP);
  } else if (strstr(obj_path, "gather")) {
    mode = M_GATHER;
  } else if (strstr(obj_path, "inline")) {
    mode = M_INLINE;
  }
  if (bpf_object__load(obj)) { fprintf(stderr, "load %s failed\n", obj_path); return 2; }
  printf("%s: %s build\n", obj_path, (const char *[]){"copy-path", "inline", "gather", "bcast"}[mode]);
  prog_fd = bpf_program__fd(bpf_object__find_program_by_name(obj, "sfu"));
  eg_fd = eg ? bpf_program__fd(eg) : -1;
  fd_bseq = bpf_object__find_map_fd_by_name(obj, "bcast_seq");
  reset_bseq();
  fd_streams = bpf_object__find_map_fd_by_name(obj, "streams");
  fd_cfg = bpf_object__find_map_fd_by_name(obj, "cfg");
  fd_rw = bpf_object__find_map_fd_by_name(obj, "rewriters");

  struct sfu_cfg c = {.sfu_ip = SFU_IP, .sfu_port = htons(SFU_PORT), .dd_ext_id = DD_ID};
  memcpy(c.self_mac, SELF_MAC, 6);
  uint32_t zero = 0;
  bpf_map_update_elem(fd_cfg, &zero, &c, BPF_ANY);

  /* Receivers: hi without svc, mid, lo, hi with svc, lo, mid. */
  int targets[NRCV][2] = {{0, 2}, {1, 1}, {1, 0}, {1, 2}, {1, 0}, {1, 1}};
  for (int i = 0; i < NRCV; i++) {
    memset(&rcv[i], 0, sizeof(rcv[i]));
    char ip[32];
    snprintf(ip, sizeof(ip), "10.1.0.%d", 10 + i);
    inet_pton(AF_INET, ip, &rcv[i].r.ip);
    rcv[i].r.port = htons(40000 + i);
    uint8_t m[6] = {0x02, 0x52, 0, 0, 0, (uint8_t)i};
    memcpy(rcv[i].r.mac, m, 6);
    rcv[i].r.svc = targets[i][0];
    rcv[i].r.target = targets[i][1];
  }

  /* 1. Video, all six receivers: frames of 1..4 packets, template ids cycling
   *    through every class of the %5 rule, one-byte and two-byte profiles.
   */
  add_stream(SSRC, NRCV);
  srand(1);
  uint16_t seq = 65000, frame = 100;
  for (int p = 0; p < npkts;) {
    int k = 1 + rand() % 4, tid = rand() % 64, kind = rand() % 8 == 0 ? 2 : 1;
    for (int i = 0; i < k && p < npkts; i++, p++)
      media(seq++, kind, frame, tid, i == 0, i == k - 1, NRCV, SSRC);
    frame++;
  }

  /* 2. Every receiver rate-adapted to lo: the all-drop path, then frames that
   *    pass again, so that the rewriters' counting of the drops is checked.
   */
  struct rcv_model saved[NRCV];
  memcpy(saved, rcv, sizeof(rcv));
  for (int i = 0; i < NRCV; i++) { rcv[i].r.svc = 1; rcv[i].r.target = 0; }
  add_stream(SSRC, NRCV);
  for (int p = 0; p < 2000; p++, frame++)
    media(seq++, 1, frame, p % 5, 1, 1, NRCV, SSRC);
  memcpy(rcv, saved, sizeof(rcv));
  add_stream(SSRC, NRCV);

  /* 3. Audio: no descriptor, replicated with the sequence number unchanged;
   *    a single-receiver stream is a plain XDP_TX.
   */
  add_stream(SSRC_AUDIO, NRCV);
  for (int p = 0; p < 500; p++) media(seq++, 0, 0, 0, 0, 0, NRCV, SSRC_AUDIO);
  add_stream(SSRC_AUDIO, 1);
  for (int p = 0; p < 50; p++) media(seq++, 0, 0, 0, 0, 0, 1, SSRC_AUDIO);

  /* 4. What must go up the stack: STUN, RTCP feedback, an unknown SSRC. */
  {
    uint8_t l7[512] = {0}, f[1024], out[2048];
    int outlen, len;
    l7[0] = 0x00; l7[1] = 0x01; l7[4] = 0x21; l7[5] = 0x12; l7[6] = 0xa4; l7[7] = 0x42;
    len = build(f, l7, 20);
    checks++;
    if (run(f, len, 0, out, &outlen) != XDP_PASS) FAIL("STUN not passed\n");
    memset(l7, 0, sizeof(l7));
    l7[0] = 0x81; l7[1] = 205;          /* RTPFB (NACK) */
    len = build(f, l7, 16);
    checks++;
    if (run(f, len, 0, out, &outlen) != XDP_PASS) FAIL("NACK not passed\n");
    len = build(f, l7, rtp(l7, 0xdeadbeef, 1, 0, 0, 0, 0, 0));
    checks++;
    if (run(f, len, 0, out, &outlen) != XDP_PASS) FAIL("unknown ssrc not passed\n");
  }

  /* 5. A sender report: replicated to the stream's receivers, the report's
   *    own bytes untouched (44-45 are its length, not a sequence number).
   */
  {
    uint8_t l7[64] = {0}, f[256], out[2048], in[2048], prev[2048];
    l7[0] = 0x80; l7[1] = 200; *(uint16_t *)(l7 + 2) = htons(6);
    *(uint32_t *)(l7 + 4) = htonl(SSRC);
    memset(l7 + 8, 0x77, 20);
    int len = build(f, l7, 28), outlen;
    int ret = run(f, len, 0, out, &outlen);
    checks++;
    if (mode == M_BCAST) {
      uint8_t eout[2048];
      int metalen = outlen - len, elen;

      if (ret != XDP_REDIRECT) FAIL("SR ret %d, want XDP_REDIRECT\n", ret);
      for (int j = 0; ret == XDP_REDIRECT && j < NRCV; j++) {
        int r = run_fd(eg_fd, out, outlen, metalen, eout, &elen);
        checks++;
        if (r != XDP_PASS) { FAIL("SR frame %d ret %d\n", j, r); continue; }
        check_frame(eout + metalen, elen - metalen, j, 6, "SR frame");
        if (memcmp(eout + metalen + 42, l7, 28)) FAIL("SR frame %d payload changed\n", j);
      }
      goto sr_done;
    }
    if ((ret & 0x1f) != XDP_CLONE_TX_ACT || (ret >> 5) != NRCV - 1) FAIL("SR ret %#x\n", ret);
    if (mode == M_INLINE || mode == M_GATHER) {
      uint8_t fr[2048];
      int fl = unstamp(out, outlen, f, len, fr, "SR original");

      if (fl > 0) {
        check_frame(fr, fl, 0, 6, "SR original");
        if (memcmp(fr + 42, l7, 28)) FAIL("SR payload changed\n");
      }
      for (int i = 1; i < NRCV; i++) {
        uint32_t idx = i;
        memcpy(in, &idx, 4);
        memcpy(in + 4, f, len);
        int r = run(in, len + 4, 4, out, &outlen);
        checks++;
        if (r != XDP_TX) { FAIL("SR copy %d ret %d\n", i, r); continue; }
        fl = unstamp(out, outlen, f, len, fr, "SR copy");
        if (fl > 0) {
          check_frame(fr, fl, i, 6, "SR copy");
          if (memcmp(fr + 42, l7, 28)) FAIL("SR copy %d payload changed\n", i);
        }
      }
      goto sr_done;
    }
    check_frame(out, outlen, 0, 6, "SR original");
    if (memcmp(out + 42, l7, 28)) FAIL("SR payload changed\n");
    memcpy(prev, out, outlen);
    int prevlen = outlen;
    for (int i = 1; i < NRCV; i++) {
      uint32_t idx = i;
      memcpy(in, &idx, 4);
      memcpy(in + 4, prev, prevlen);
      int r = run(in, prevlen + 4, 4, out, &outlen);
      checks++;
      if (r != XDP_TX) { FAIL("SR copy %d ret %d\n", i, r); continue; }
      check_frame(out + 4, outlen - 4, i, 6, "SR copy");
      if (memcmp(out + 4 + 42, l7, 28)) FAIL("SR copy %d payload changed\n", i);
      prevlen = outlen - 4;
      memcpy(prev, out + 4, prevlen);
    }
  }

sr_done:
  printf("%ld checks, %ld failures\n", checks, failures);
  return failures ? 1 : 0;
}
