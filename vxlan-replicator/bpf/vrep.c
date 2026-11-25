/* SPDX-License-Identifier: GPL-2.0 */
/* Loader for the VXLAN replication node, in all three of its builds.
 *
 *   vrep <ifname> -o vrep.bpf.o        -c vteps.conf   XDP, copy path
 *   vrep <ifname> -o vrep_inline.bpf.o -c vteps.conf   XDP, shared-page path
 *   vrep <ifname> -o vrep_tc.bpf.o     -c vteps.conf   TC ingress, skb clones
 *   vrep <ifname> -o vrep_bcast.bpf.o  -c vteps.conf   XDP, devmap BPF_F_BROADCAST
 *
 * The object decides the hook: one with a program called vrep_tc goes on TC
 * ingress, anything else on XDP. vrep_bcast also gets its devmap filled: as
 * many slots as the longest flood list, all this interface, each with the
 * egress program vrep_bcast_egress. Everything else is in maps.
 *
 * vteps.conf, one remote VTEP per line, on one VNI or a range of them:
 *
 *   <vni>[-<vni>] <ipv4> <next-hop mac>
 *
 * The flood list of a VNI is its lines in file order.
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

typedef unsigned int __u32;
typedef unsigned short __u16;
typedef unsigned char __u8;
typedef unsigned long long __u64;
#include "vrep_common.h"

static const char *ifname;
static const char *objpath = "vrep.bpf.o";
static const char *conf_path = "vteps.conf";
static const char *self_ip = "192.168.101.1";

static int ifindex, tc_mode, attached;
static unsigned long max_vteps;
static struct bpf_object *obj;
static struct bpf_tc_hook hook;
static struct bpf_tc_opts opts;

static void usage(const char *a0) {
  fprintf(stderr,
          "usage: %s <ifname> [-o object.o] [-c vteps.conf] [-s self-ip]\n"
          "\n"
          "  -o  vrep.bpf.o (XDP copy path), vrep_inline.bpf.o (XDP shared page)\n"
          "      or vrep_tc.bpf.o (TC ingress)\n"
          "  -c  '<vni>[-<vni>] <ipv4> <mac>' per remote VTEP\n"
          "  -s  the replicator's tunnel address (outer destination of what the\n"
          "      leaves send it)\n",
          a0);
  exit(EXIT_FAILURE);
}

static int parse_mac(const char *s, __u8 out[ETH_ALEN]) {
  unsigned int v[ETH_ALEN];

  if (sscanf(s, "%x:%x:%x:%x:%x:%x", &v[0], &v[1], &v[2], &v[3], &v[4], &v[5]) != 6)
    return -1;
  for (int i = 0; i < ETH_ALEN; i++) out[i] = (__u8)v[i];
  return 0;
}

static void read_self_mac(__u8 out[ETH_ALEN]) {
  struct ifreq ifr;
  int fd = socket(AF_INET, SOCK_DGRAM, 0);

  memset(&ifr, 0, sizeof(ifr));
  snprintf(ifr.ifr_name, IFNAMSIZ, "%s", ifname);
  if (fd < 0 || ioctl(fd, SIOCGIFHWADDR, &ifr) < 0) {
    perror("SIOCGIFHWADDR");
    exit(EXIT_FAILURE);
  }
  close(fd);
  memcpy(out, ifr.ifr_hwaddr.sa_data, ETH_ALEN);
}

static void fill_maps(void) {
  int fd_flood = bpf_object__find_map_fd_by_name(obj, "flood");
  int fd_cfg = bpf_object__find_map_fd_by_name(obj, "cfg");
  static struct vrep_flood f;
  struct vrep_cfg c;
  char line[256], vnis[64], ip[64], mac[64];
  unsigned long lo, hi, lines = 0, vni_count = 0, max_n = 0;
  __u32 zero = 0;
  FILE *fp;

  if (fd_flood < 0 || fd_cfg < 0) {
    fprintf(stderr, "Error: the object is missing one of its maps\n");
    exit(EXIT_FAILURE);
  }
  fp = fopen(conf_path, "r");
  if (!fp) {
    fprintf(stderr, "Error: cannot open %s: %s\n", conf_path, strerror(errno));
    exit(EXIT_FAILURE);
  }

  while (fgets(line, sizeof(line), fp)) {
    struct vrep_vtep v;
    struct in_addr in;
    char *dash;

    if (line[0] == '#' || line[0] == '\n') continue;
    lines++;
    if (sscanf(line, "%63s %63s %63s", vnis, ip, mac) != 3 ||
        inet_pton(AF_INET, ip, &in) != 1 || parse_mac(mac, v.eth)) {
      fprintf(stderr, "Error: %s: '%s' is not '<vni>[-<vni>] <ipv4> <mac>'\n",
              conf_path, strtok(line, "\n"));
      exit(EXIT_FAILURE);
    }
    v.addr = in.s_addr;
    v.pad = 0;
    lo = strtoul(vnis, &dash, 10);
    hi = *dash == '-' ? strtoul(dash + 1, NULL, 10) : lo;
    if (hi < lo || hi > 0xFFFFFF) {
      fprintf(stderr, "Error: %s: bad VNI range %s\n", conf_path, vnis);
      exit(EXIT_FAILURE);
    }

    for (unsigned long vni = lo; vni <= hi; vni++) {
      __u32 key = (__u32)vni;

      if (bpf_map_lookup_elem(fd_flood, &key, &f)) {
        memset(&f, 0, sizeof(f));
        vni_count++;
      }
      if (f.n >= VREP_MAX_VTEPS) {
        fprintf(stderr, "Error: VNI %lu has more than %d VTEPs\n", vni, VREP_MAX_VTEPS);
        exit(EXIT_FAILURE);
      }
      f.v[f.n++] = v;
      if (f.n > max_n) max_n = f.n;
      if (bpf_map_update_elem(fd_flood, &key, &f, BPF_ANY)) {
        fprintf(stderr, "Error: VNI %lu: %s\n", vni, strerror(errno));
        exit(EXIT_FAILURE);
      }
    }
  }
  fclose(fp);
  if (!vni_count) {
    fprintf(stderr, "Error: %s lists no VTEPs\n", conf_path);
    exit(EXIT_FAILURE);
  }

  memset(&c, 0, sizeof(c));
  if (inet_pton(AF_INET, self_ip, &c.self_ip) != 1) usage("vrep");
  c.port = htons(VREP_VXLAN_PORT);
  read_self_mac(c.self_mac);
  if (bpf_map_update_elem(fd_cfg, &zero, &c, BPF_ANY)) {
    fprintf(stderr, "Error: cfg: %s\n", strerror(errno));
    exit(EXIT_FAILURE);
  }
  max_vteps = max_n;
  printf("%lu VNIs from %lu lines, up to %lu VTEPs each; replicator %s:%d on %s\n",
         vni_count, lines, max_n, self_ip, VREP_VXLAN_PORT, ifname);
}

static void print_stats(void) {
  static const char *names[] = {"frames", "copies", "no_vni", "err"};
  int fd = bpf_object__find_map_fd_by_name(obj, "stats");
  int ncpu = libbpf_num_possible_cpus();
  __u64 vals[1024];

  if (fd < 0 || ncpu <= 0 || ncpu > 1024) return;
  for (__u32 k = 0; k < 4; k++) {
    __u64 sum = 0;
    if (bpf_map_lookup_elem(fd, &k, vals)) continue;
    for (int i = 0; i < ncpu; i++) sum += vals[i];
    printf("%s=%llu%s", names[k], sum, k == 3 ? "\n" : " ");
  }
}

static void detach(void) {
  if (!attached) return;
  if (tc_mode) {
    opts.flags = opts.prog_fd = opts.prog_id = 0;
    bpf_tc_detach(&hook, &opts);
    /* Both points, or libbpf only flushes the ingress filters and leaves the
     * clsact qdisc behind.
     */
    hook.attach_point = BPF_TC_INGRESS | BPF_TC_EGRESS;
    bpf_tc_hook_destroy(&hook);
  } else {
    bpf_xdp_detach(ifindex, 0, NULL);
  }
  attached = 0;
}

static void on_signal(int sig) {
  (void)sig;
  print_stats();
  detach();
  printf("detached\n");
  exit(0);
}

int main(int argc, char **argv) {
  struct rlimit r = {RLIM_INFINITY, RLIM_INFINITY};
  struct bpf_program *prog;
  int opt, err;

  if (argc < 2 || argv[1][0] == '-') usage(argv[0]);
  ifname = argv[1];
  optind = 2;
  while ((opt = getopt(argc, argv, "o:c:s:")) != -1) {
    switch (opt) {
    case 'o': objpath = optarg; break;
    case 'c': conf_path = optarg; break;
    case 's': self_ip = optarg; break;
    default: usage(argv[0]);
    }
  }

  ifindex = if_nametoindex(ifname);
  if (!ifindex) {
    fprintf(stderr, "Error: no interface %s\n", ifname);
    return 1;
  }
  setrlimit(RLIMIT_MEMLOCK, &r);

  obj = bpf_object__open_file(objpath, NULL);
  if (!obj) {
    fprintf(stderr, "Error: cannot open %s: %s\n", objpath, strerror(errno));
    return 1;
  }
  if ((err = bpf_object__load(obj))) {
    fprintf(stderr, "Error: load %s failed: %s\n", objpath, strerror(-err));
    return 1;
  }
  prog = bpf_object__find_program_by_name(obj, "vrep_tc");
  tc_mode = prog != NULL;
  if (!prog) prog = bpf_object__find_program_by_name(obj, "vrep_xdp");
  if (!prog) prog = bpf_object__find_program_by_name(obj, "vrep_bcast");
  if (!prog) {
    fprintf(stderr, "Error: no vrep_xdp, vrep_tc or vrep_bcast in %s\n", objpath);
    return 1;
  }

  fill_maps();
  if (!strcmp(bpf_program__name(prog), "vrep_bcast")) {
    struct bpf_program *eg = bpf_object__find_program_by_name(obj, "vrep_bcast_egress");
    int fd_tx = bpf_object__find_map_fd_by_name(obj, "tx_ports");
    struct bpf_devmap_val val = {.ifindex = (__u32)ifindex};

    if (!eg || fd_tx < 0) {
      fprintf(stderr, "Error: %s has no vrep_bcast_egress or tx_ports\n", objpath);
      return 1;
    }
    val.bpf_prog.fd = bpf_program__fd(eg);
    /* Must be filled before attaching: an empty devmap drops the frame. */
    for (__u32 i = 0; i < max_vteps; i++) {
      if (bpf_map_update_elem(fd_tx, &i, &val, BPF_ANY)) {
        fprintf(stderr, "Error: tx_ports[%u]: %s\n", i, strerror(errno));
        return 1;
      }
    }
    printf("devmap: %lu slots on %s, egress program attached\n", max_vteps, ifname);
  }
  signal(SIGINT, on_signal);
  signal(SIGTERM, on_signal);

  if (tc_mode) {
    hook.sz = sizeof(hook);
    hook.ifindex = ifindex;
    hook.attach_point = BPF_TC_INGRESS;
    err = bpf_tc_hook_create(&hook);
    if (err && err != -EEXIST) {
      fprintf(stderr, "Error: clsact on %s: %s\n", ifname, strerror(-err));
      return 1;
    }
    opts.sz = sizeof(opts);
    opts.handle = 1;
    opts.priority = 1;
    opts.prog_fd = bpf_program__fd(prog);
    if ((err = bpf_tc_attach(&hook, &opts))) {
      fprintf(stderr, "Error: TC ingress attach on %s: %s\n", ifname, strerror(-err));
      bpf_tc_hook_destroy(&hook);
      return 1;
    }
  } else if (bpf_xdp_attach(ifindex, bpf_program__fd(prog), 0, NULL)) {
    fprintf(stderr, "Error: XDP attach on %s: %s\n", ifname, strerror(errno));
    return 1;
  }
  attached = 1;
  printf("%s %s on %s\npid %d\nready\n", tc_mode ? "tc ingress" : "xdp",
         bpf_program__name(prog), ifname,
         (int)getpid());
  fflush(stdout);

  pause();
  return 0;
}
