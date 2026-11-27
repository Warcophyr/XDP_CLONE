// Differential test: scallop's p4sfu::SequenceRewriter (the C++ the software
// model runs) against bpf/seq_rewriter.h (the C the XDP data plane runs), on
// the same packet streams. Any packet where one forwards and the other drops,
// or where the 16-bit sequence numbers differ, is a failure.
//
//   make -C test rewriter_diff && test/rewriter_diff [streams] [packets] [seed]
//
// The streams are what an AV1 sender produces and a lossy network delivers:
// frames of 1..6 packets with start/end marks, a per-frame drop decision (as
// L1T3::drop() would make it for a rate-adapted receiver), and occasional
// loss, reordering of neighbours, duplicates and jumps in the frame number,
// starting anywhere in the 16-bit spaces so that wrap-around is exercised.
#include <cstdio>
#include <cstdlib>
#include <random>
#include <vector>

#include "sequence_rewriter.h"  // scallop's, from its lib/

extern "C" {
#include "../bpf/seq_rewriter.h"
}

struct P {
    uint16_t frame, seq;
    bool start, end, drop;
};

int main(int argc, char** argv) {
    int streams = argc > 1 ? atoi(argv[1]) : 2000;
    int packets = argc > 2 ? atoi(argv[2]) : 3000;
    unsigned seed = argc > 3 ? (unsigned) atoi(argv[3]) : 1;
    std::mt19937 rng(seed);
    auto chance = [&](double p) { return std::uniform_real_distribution<>(0, 1)(rng) < p; };
    auto uni = [&](int a, int b) { return std::uniform_int_distribution<>(a, b)(rng); };

    long checked = 0, forwarded = 0, dropped = 0, failures = 0;

    for (int s = 0; s < streams; s++) {
        // Build the sender's stream.
        std::vector<P> tx;
        uint16_t frame = (uint16_t) uni(2, 65535), seq = (uint16_t) uni(0, 65535);
        double drop_p = std::vector<double>{0.0, 0.2, 0.4, 0.6}[uni(0, 3)];
        while ((int) tx.size() < packets) {
            int k = uni(1, 6);
            bool drop = chance(drop_p);
            for (int i = 0; i < k; i++)
                tx.push_back({frame, seq++, i == 0, i == k - 1, drop});
            frame += chance(0.01) ? (uint16_t) uni(2, 5) : 1;   // sender skips frames
        }
        // What the network delivers.
        std::vector<P> rx;
        for (size_t i = 0; i < tx.size(); i++) {
            if (chance(0.01)) continue;                          // loss
            rx.push_back(tx[i]);
            if (chance(0.005)) rx.push_back(tx[i]);              // duplicate
        }
        for (size_t i = 1; i < rx.size(); i++)
            if (chance(0.01)) std::swap(rx[i - 1], rx[i]);       // reordering

        p4sfu::SequenceRewriter ref;
        struct seq_rewriter c = {};
        for (const P& p : rx) {
            auto r = ref(p.frame, p.seq, p.start, p.end, p.drop);
            int o = sr_update(&c, p.frame, p.seq, sr_mark(p.start, p.end), p.drop);
            bool same = r.has_value() ? (o >= 0 && (uint16_t) *r == (uint16_t) o) : (o < 0);
            checked++;
            if (r.has_value()) forwarded++; else dropped++;
            if (!same) {
                if (failures < 10)
                    fprintf(stderr, "stream %d: frame %u seq %u s%d e%d drop%d: ref %s%u, c %d\n",
                            s, p.frame, p.seq, p.start, p.end, p.drop,
                            r ? "" : "nullopt ", r ? (unsigned) (uint16_t) *r : 0u, o);
                failures++;
            }
        }
    }
    printf("%ld packets checked (%ld forwarded, %ld dropped), %ld mismatches\n",
           checked, forwarded, dropped, failures);
    return failures ? 1 : 0;
}
