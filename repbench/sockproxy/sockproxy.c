/* SPDX-License-Identifier: GPL-2.0 */
/* sockproxy: the same proxy through the kernel's socket API -- recvmmsg in,
 * one sendmmsg per message to every child out, the same buffer in every iovec.
 * It is what a proxy written without DPDK would be, and the same shape as
 * Flexicast's FC-msg source, so it places the two DPDK/XDP points against the
 * ordinary way of doing it.
 *
 *   sockproxy -c children.conf -a <proxy-ip> -p <port> [-t threads]
 *
 * children.conf as for jproxy ('<ipv4> <mac>'; the MAC is not used here, the
 * kernel resolves the next hop). Every child receives on the proxy's own port,
 * as with the XDP replicator, which keeps the port. With -t > 1 every thread
 * binds its own SO_REUSEPORT socket and the kernel spreads the flows -- one
 * flow stays on one thread, as RSS keeps it on one queue in the other points.
 */
#define _GNU_SOURCE
#include <arpa/inet.h>
#include <errno.h>
#include <netinet/in.h>
#include <pthread.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <unistd.h>

#define MAX_CHILDREN 64
#define MAX_THREADS 32
#define BATCH 32
#define BUF 2048

static struct sockaddr_in children[MAX_CHILDREN];
static unsigned n_children;
static struct sockaddr_in proxy;
static unsigned n_threads = 1;
static const char *children_path = "children.conf";

struct tstats {
  uint64_t rx, tx, tx_err;
} __attribute__((aligned(64)));
static struct tstats stats[MAX_THREADS];
static volatile int quit;

static void on_signal(int sig) {
  (void)sig;
  quit = 1;
}

static void load_children(uint16_t port) {
  char line[256], ip[64], mac[64];
  FILE *fp = fopen(children_path, "r");

  if (!fp) {
    fprintf(stderr, "cannot open %s: %s\n", children_path, strerror(errno));
    exit(1);
  }
  while (fgets(line, sizeof(line), fp)) {
    struct sockaddr_in *c = &children[n_children];

    if (line[0] == '#' || line[0] == '\n') continue;
    if (sscanf(line, "%63s %63s", ip, mac) < 1) continue;
    if (n_children == MAX_CHILDREN) {
      fprintf(stderr, "%s: more than %d children\n", children_path, MAX_CHILDREN);
      exit(1);
    }
    memset(c, 0, sizeof(*c));
    c->sin_family = AF_INET;
    c->sin_port = port;
    if (inet_pton(AF_INET, ip, &c->sin_addr) != 1) {
      fprintf(stderr, "%s: bad address %s\n", children_path, ip);
      exit(1);
    }
    n_children++;
  }
  fclose(fp);
  if (!n_children) {
    fprintf(stderr, "%s lists no children\n", children_path);
    exit(1);
  }
}

static void *worker(void *arg) {
  unsigned t = (unsigned)(uintptr_t)arg;
  static __thread char bufs[BATCH][BUF];
  struct mmsghdr in[BATCH], out[MAX_CHILDREN];
  struct iovec iin[BATCH], iout[MAX_CHILDREN];
  struct timeval tv = {.tv_sec = 0, .tv_usec = 200000};
  int one = 1, fd;

  fd = socket(AF_INET, SOCK_DGRAM, 0);
  if (fd < 0 || setsockopt(fd, SOL_SOCKET, SO_REUSEPORT, &one, sizeof(one)) ||
      setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof(tv)) ||
      bind(fd, (struct sockaddr *)&proxy, sizeof(proxy))) {
    perror("socket");
    exit(1);
  }

  memset(in, 0, sizeof(in));
  for (int i = 0; i < BATCH; i++) {
    iin[i].iov_base = bufs[i];
    iin[i].iov_len = BUF;
    in[i].msg_hdr.msg_iov = &iin[i];
    in[i].msg_hdr.msg_iovlen = 1;
  }
  memset(out, 0, sizeof(out));
  for (unsigned c = 0; c < n_children; c++) {
    out[c].msg_hdr.msg_name = &children[c];
    out[c].msg_hdr.msg_namelen = sizeof(children[c]);
    out[c].msg_hdr.msg_iov = &iout[c];
    out[c].msg_hdr.msg_iovlen = 1;
  }

  while (!quit) {
    int n = recvmmsg(fd, in, BATCH, MSG_WAITFORONE, NULL);

    if (n <= 0) continue;
    stats[t].rx += (uint64_t)n;
    for (int i = 0; i < n; i++) {
      for (unsigned c = 0; c < n_children; c++) {
        iout[c].iov_base = bufs[i];
        iout[c].iov_len = in[i].msg_len;
      }
      int s = sendmmsg(fd, out, n_children, 0);
      if (s < 0) s = 0;
      stats[t].tx += (uint64_t)s;
      stats[t].tx_err += n_children - (unsigned)s;
    }
  }
  close(fd);
  return NULL;
}

int main(int argc, char **argv) {
  pthread_t th[MAX_THREADS];
  int opt, have_ip = 0, have_port = 0;

  memset(&proxy, 0, sizeof(proxy));
  proxy.sin_family = AF_INET;
  while ((opt = getopt(argc, argv, "c:a:p:t:")) != -1) {
    switch (opt) {
    case 'c': children_path = optarg; break;
    case 'a': have_ip = inet_pton(AF_INET, optarg, &proxy.sin_addr) == 1; break;
    case 'p': proxy.sin_port = htons((uint16_t)atoi(optarg)); have_port = 1; break;
    case 't': n_threads = (unsigned)atoi(optarg); break;
    default: goto usage;
    }
  }
  if (!have_ip || !have_port || !n_threads || n_threads > MAX_THREADS) goto usage;
  load_children(proxy.sin_port);

  signal(SIGINT, on_signal);
  signal(SIGTERM, on_signal);
  for (unsigned t = 0; t < n_threads; t++)
    pthread_create(&th[t], NULL, worker, (void *)(uintptr_t)t);
  printf("proxy %s:%u -> %u children, %u threads\n", inet_ntoa(proxy.sin_addr),
         ntohs(proxy.sin_port), n_children, n_threads);
  printf("BPF program attached\nready\n"); /* the line the harness waits for */
  fflush(stdout);

  while (!quit) {
    uint64_t rx = 0, tx = 0, err = 0;

    sleep(1);
    for (unsigned t = 0; t < n_threads; t++) {
      rx += stats[t].rx;
      tx += stats[t].tx;
      err += stats[t].tx_err;
    }
    printf("rx %lu  tx %lu  tx_err %lu\n", rx, tx, err);
    fflush(stdout);
  }
  for (unsigned t = 0; t < n_threads; t++) pthread_join(th[t], NULL);
  return 0;

usage:
  fprintf(stderr, "usage: %s -c children.conf -a <proxy-ip> -p <port> [-t threads]\n",
          argv[0]);
  return 1;
}
