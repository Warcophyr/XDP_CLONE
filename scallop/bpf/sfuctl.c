/* SPDX-License-Identifier: GPL-2.0 */
/* Loader for the XDP SFU.
 *
 *   sfuctl <ifname> [-o sfu.bpf.o] -c streams.conf [-s sfu-ip:port] [-d dd-ext-id]
 *
 * streams.conf, one stream and its receivers at a time:
 *
 *   stream <sender-ip> <sender-port> <ssrc>[,<ssrc>...]   (e.g. main and RTX)
 *   rcv <ip> <port> <mac> <hi|mid|lo|nosvc>
 *   rcv ...
 *
 * Every ssrc of a stream line gets the same receivers, as scallop's
 * DataPlaneModel::addStream() installs main and RTX. `nosvc` is a receiver
 * without rate adaptation; hi/mid/lo are L1T3 decode targets.
 *
 * Stays in the foreground, prints the usual "BPF program attached", detaches
 * on SIGINT/SIGTERM and prints the program's counters.
 *
 * With the BPF_F_BROADCAST build (sfu_bcast.bpf.o) it also fills the devmap:
 * one slot per receiver, each this interface with sfu_bcast_egress. A broadcast
 * sends to every slot, so every stream must have the same number of receivers;
 * a conf that does not is refused rather than half served.
 */
#include <arpa/inet.h>
#include <errno.h>
#include <net/if.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/resource.h>
#include <sys/socket.h>
#include <unistd.h>

#include <bpf/bpf.h>
#include <bpf/libbpf.h>

#include "sfu_common.h"

static const char *ifname, *objpath = "sfu.bpf.o", *conf_path;
static const char *sfu_addr = "192.168.101.1:3000";
static int dd_id = 12, ifindex, attached, fd_stats;
static struct bpf_object *obj;

static const char *ST_NAMES[SFU_ST_MAX] = {"rtp", "rtp_nomatch", "dd", "sr", "punt",
                                           "copies", "layer_drop", "all_drop", "err"};

static void usage(void) {
  fprintf(stderr, "usage: sfuctl <ifname> [-o obj] -c streams.conf [-s ip:port] [-d dd-id]\n");
  exit(EXIT_FAILURE);
}

static int parse_mac(const char *s, __u8 *o) {
  unsigned v[6];
  if (sscanf(s, "%x:%x:%x:%x:%x:%x", &v[0], &v[1], &v[2], &v[3], &v[4], &v[5]) != 6) return -1;
  for (int i = 0; i < 6; i++) o[i] = (__u8)v[i];
  return 0;
}

static void self_mac(__u8 *out) {
  struct ifreq ifr;
  int fd = socket(AF_INET, SOCK_DGRAM, 0);
  memset(&ifr, 0, sizeof(ifr));
  snprintf(ifr.ifr_name, IFNAMSIZ, "%s", ifname);
  if (fd < 0 || ioctl(fd, SIOCGIFHWADDR, &ifr) < 0) { perror("SIOCGIFHWADDR"); exit(1); }
  close(fd);
  memcpy(out, ifr.ifr_hwaddr.sa_data, 6);
}

static __u32 bcast_n;  /* receivers per stream, the same for all (bcast build) */

static void flush(int fd, __u32 src, __u16 port, __u32 *ssrcs, int nssrc, struct sfu_stream *s) {
  if (bcast_n == 0) bcast_n = s->n;
  else if (bcast_n != s->n) bcast_n = (__u32)-1;
  for (int i = 0; i < nssrc; i++) {
    struct sfu_key k = {.src_ip = src, .src_port = port, .ssrc = ssrcs[i]};
    if (bpf_map_update_elem(fd, &k, s, BPF_ANY)) { perror("streams"); exit(1); }
  }
  printf("stream ssrc %u (+%d): %u receivers\n", ssrcs[0], nssrc - 1, s->n);
}

static void load_conf(void) {
  int fd = bpf_object__find_map_fd_by_name(obj, "streams");
  FILE *fp = fopen(conf_path, "r");
  char line[256], a[64], b[64], c[64], d[64];
  struct sfu_stream s;
  __u32 src = 0, ssrcs[8];
  __u16 port = 0;
  int nssrc = 0, have = 0;

  if (!fp) { fprintf(stderr, "cannot open %s: %s\n", conf_path, strerror(errno)); exit(1); }
  memset(&s, 0, sizeof(s));
  while (fgets(line, sizeof(line), fp)) {
    if (line[0] == '#' || line[0] == '\n') continue;
    if (sscanf(line, "stream %63s %63s %63s", a, b, c) == 3) {
      if (have) flush(fd, src, port, ssrcs, nssrc, &s);
      memset(&s, 0, sizeof(s));
      if (inet_pton(AF_INET, a, &src) != 1) usage();
      port = htons(atoi(b));
      nssrc = 0;
      for (char *t = strtok(c, ","); t && nssrc < 8; t = strtok(NULL, ","))
        ssrcs[nssrc++] = (__u32)strtoul(t, NULL, 0);
      have = 1;
    } else if (sscanf(line, "rcv %63s %63s %63s %63s", a, b, c, d) == 4) {
      struct sfu_rcv *r;
      if (!have || s.n >= SFU_MAX_RCV) { fprintf(stderr, "rcv outside a stream or too many\n"); exit(1); }
      r = &s.rcv[s.n++];
      if (inet_pton(AF_INET, a, &r->ip) != 1 || parse_mac(c, r->mac)) usage();
      r->port = htons(atoi(b));
      r->svc = strcmp(d, "nosvc") != 0;
      r->target = !strcmp(d, "lo") ? SFU_TARGET_LO : !strcmp(d, "mid") ? SFU_TARGET_MID : SFU_TARGET_HI;
    }
  }
  if (have) flush(fd, src, port, ssrcs, nssrc, &s);
  fclose(fp);
}

static void print_stats(void) {
  int ncpu = libbpf_num_possible_cpus();
  __u64 *v = calloc(ncpu, sizeof(__u64));
  for (__u32 k = 0; k < SFU_ST_MAX; k++) {
    __u64 t = 0;
    if (bpf_map_lookup_elem(fd_stats, &k, v)) continue;
    for (int c = 0; c < ncpu; c++) t += v[c];
    printf("  %-12s %llu\n", ST_NAMES[k], (unsigned long long)t);
  }
  free(v);
}

static void on_signal(int sig) {
  (void)sig;
  if (attached) bpf_xdp_detach(ifindex, 0, NULL);
  printf("\ndetached\n");
  print_stats();
  exit(0);
}

int main(int argc, char **argv) {
  struct rlimit r = {RLIM_INFINITY, RLIM_INFINITY};
  struct sfu_cfg c;
  char ip[64];
  int port, opt;
  __u32 zero = 0;

  if (argc < 2 || argv[1][0] == '-') usage();
  ifname = argv[1];
  optind = 2;
  while ((opt = getopt(argc, argv, "o:c:s:d:")) != -1) {
    switch (opt) {
    case 'o': objpath = optarg; break;
    case 'c': conf_path = optarg; break;
    case 's': sfu_addr = optarg; break;
    case 'd': dd_id = atoi(optarg); break;
    default: usage();
    }
  }
  if (!conf_path || sscanf(sfu_addr, "%63[^:]:%d", ip, &port) != 2) usage();
  ifindex = if_nametoindex(ifname);
  if (!ifindex) { fprintf(stderr, "no interface %s\n", ifname); return 1; }
  setrlimit(RLIMIT_MEMLOCK, &r);

  obj = bpf_object__open_file(objpath, NULL);
  if (!obj || bpf_object__load(obj)) { fprintf(stderr, "load %s failed\n", objpath); return 1; }
  fd_stats = bpf_object__find_map_fd_by_name(obj, "stats");

  memset(&c, 0, sizeof(c));
  if (inet_pton(AF_INET, ip, &c.sfu_ip) != 1) usage();
  c.sfu_port = htons(port);
  c.dd_ext_id = dd_id;
  self_mac(c.self_mac);
  bpf_map_update_elem(bpf_object__find_map_fd_by_name(obj, "cfg"), &zero, &c, BPF_ANY);
  load_conf();

  {
    int fd_slots = bpf_object__find_map_fd_by_name(obj, "slots");
    struct bpf_program *eg = bpf_object__find_program_by_name(obj, "sfu_bcast_egress");

    if (fd_slots >= 0) {
      struct bpf_devmap_val v;

      if (!eg) { fprintf(stderr, "%s has slots but no sfu_bcast_egress\n", objpath); return 1; }
      if (bcast_n == 0 || bcast_n == (__u32)-1 || bcast_n > SFU_MAX_RCV) {
        fprintf(stderr, "bcast build: every stream needs the same number of receivers\n");
        return 1;
      }
      for (__u32 i = 0; i < bcast_n; i++) {
        memset(&v, 0, sizeof(v));
        v.ifindex = ifindex;
        v.bpf_prog.fd = bpf_program__fd(eg);
        if (bpf_map_update_elem(fd_slots, &i, &v, BPF_ANY)) { perror("devmap slot"); return 1; }
      }
      printf("devmap: %u slots on %s, BPF_F_BROADCAST\n", bcast_n, ifname);
    }
  }

  signal(SIGINT, on_signal);
  signal(SIGTERM, on_signal);
  if (bpf_xdp_attach(ifindex, bpf_program__fd(bpf_object__find_program_by_name(obj, "sfu")), 0,
                     NULL)) {
    fprintf(stderr, "XDP attach on %s: %s\n", ifname, strerror(errno));
    return 1;
  }
  attached = 1;
  printf("sfu %s, dd ext id %d, on %s\npid %d\nBPF program attached\nready\n", sfu_addr, dd_id,
         ifname, (int)getpid());
  fflush(stdout);
  pause();
  return 0;
}
