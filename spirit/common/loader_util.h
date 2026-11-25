/* SPDX-License-Identifier: GPL-2.0 */
/* Userspace bits shared by the spirit loaders.
 *
 * Command line, the same as microbenchmark/apps so that the existing scripts
 * can drive them:   <prog> <ifname> [n copies] [--mask 0xNN] [--probe]
 * n becomes the contiguous mask (1 << (n+1)) - 1, i.e. paths 1..n+1; --mask
 * overrides it (e.g. 0x15 for paths 1, 3, 5).
 */
#ifndef SPIRIT_LOADER_UTIL_H
#define SPIRIT_LOADER_UTIL_H

#include <net/if.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/resource.h>

#define SPIRIT_MAX_PATHS 8

struct spirit_args {
  const char *ifname;
  int ifindex;
  int n_copies;
  unsigned int mask;
  int probe; /* --probe: bounce UDP 8902 uncloned (latency test) */
};

static inline void spirit_usage(const char *prog) {
  fprintf(stderr,
          "Usage: %s <ifname> [n copies, 0..%d] [--mask 0xNN] [--probe]\n",
          prog, SPIRIT_MAX_PATHS - 1);
}

static inline int spirit_parse_args(int argc, char **argv,
                                    struct spirit_args *a) {
  int have_mask = 0;

  memset(a, 0, sizeof(*a));
  a->n_copies = 4;

  if (argc < 2) {
    spirit_usage(argv[0]);
    return -1;
  }
  a->ifname = argv[1];

  for (int i = 2; i < argc; i++) {
    if (!strcmp(argv[i], "--probe")) {
      a->probe = 1;
    } else if (!strcmp(argv[i], "--mask")) {
      if (++i >= argc) {
        spirit_usage(argv[0]);
        return -1;
      }
      char *end;
      unsigned long m = strtoul(argv[i], &end, 0);
      if (*end || m > 0xff) {
        fprintf(stderr, "bad mask '%s'\n", argv[i]);
        return -1;
      }
      a->mask = (unsigned int)m;
      have_mask = 1;
    } else {
      char *end;
      long n = strtol(argv[i], &end, 0);
      if (*end || n < 0 || n > SPIRIT_MAX_PATHS - 1) {
        fprintf(stderr, "n copies must be in [0, %d]\n", SPIRIT_MAX_PATHS - 1);
        return -1;
      }
      a->n_copies = (int)n;
    }
  }

  if (!have_mask)
    a->mask = (1u << (a->n_copies + 1)) - 1;
  else
    a->n_copies = (a->mask == 0 || a->mask == 0xff)
                      ? 0
                      : __builtin_popcount(a->mask) - 1;

  a->ifindex = if_nametoindex(a->ifname);
  if (!a->ifindex) {
    fprintf(stderr, "Failed to get ifindex of %s\n", a->ifname);
    return -1;
  }
  return 0;
}

static inline void spirit_bump_memlock(void) {
  struct rlimit r = {RLIM_INFINITY, RLIM_INFINITY};
  if (setrlimit(RLIMIT_MEMLOCK, &r)) {
    fprintf(stderr, "Failed to increase RLIMIT_MEMLOCK limit!\n");
    exit(1);
  }
}

#endif /* SPIRIT_LOADER_UTIL_H */
