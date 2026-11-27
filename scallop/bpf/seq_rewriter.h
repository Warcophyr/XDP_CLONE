/* SPDX-License-Identifier: GPL-2.0 */
/* Scallop's per-(stream, receiver) RTP sequence-number rewriter, in C.
 *
 * A line-by-line port of p4sfu::SequenceRewriter (scallop lib/
 * sequence_rewriter.cc, commit e0135f6): the heuristic the software model uses
 * when a receiver is rate-adapted and some packets of a sender's stream are
 * dropped for it, so that the receiver still sees a gap-free sequence.
 *
 * Compiles as BPF and as host C, so that test/rewriter_diff.cc can run it
 * against the original on the same inputs. The arithmetic is kept as the C++
 * has it: the state fields are uint16 and wrap where the original's do
 * (`seq - 1` stored into a uint16), the drop count is unsigned, and
 * `seq - drop_count` is computed in unsigned and only cut to 16 bits by the
 * caller, as htons() does in the model. _dropWhenUnsure is false and
 * SKIP_CADENCE 2 in the original; both are constants here.
 *
 * sr_update() returns the rewritten sequence number (0..65535), or -1 when the
 * packet is dropped for this receiver. The original returns nullopt only when
 * `drop` is true (its sim/lost path is test-only), which is what makes the
 * drop decision stateless for the caller.
 *
 * In BPF it is a global function: verified once, not once per call site.
 */
#ifndef __SEQ_REWRITER_H__
#define __SEQ_REWRITER_H__

#ifdef __BPF__
#include <linux/types.h>
typedef __u8 sr_u8;
typedef __u16 sr_u16;
typedef __u32 sr_u32;
#define SR_FUNC __attribute__((noinline))
#else
#include <stdint.h>
typedef uint8_t sr_u8;
typedef uint16_t sr_u16;
typedef uint32_t sr_u32;
#define SR_FUNC static inline
#endif

enum { SR_START = 1, SR_INTER = 2, SR_END = 3 };

struct seq_rewriter {
  sr_u32 drop_count;
  sr_u16 max_frame;
  sr_u16 max_frame_start_seq;
  sr_u16 max_frame_max_seq;
  sr_u16 max_drop_frame;
  sr_u8 drop_max_frame;      /* bool */
  sr_u8 max_frame_end_seen;  /* bool */
  sr_u16 pad;
};

#define SR_SKIP_CADENCE 2u

/* The original takes (start, end) and lets end win when both are set. */
static inline int sr_mark(int start_of_frame, int end_of_frame) {
  int mark = SR_INTER;

  if (start_of_frame) mark = SR_START;
  if (end_of_frame) mark = SR_END;
  return mark;
}

SR_FUNC int sr_update(struct seq_rewriter *st, int frame16, int seq16, int mark, int drop) {
  sr_u16 frame = (sr_u16)frame16;
  sr_u16 seq = (sr_u16)seq16;
  sr_u32 out = 0;
  int have = 0;

  if (!st) return -1;

  if (frame > 1 && st->max_frame == 0) { /* first packet */
    st->max_frame = frame;
    st->drop_max_frame = drop;
    st->max_frame_start_seq = mark == SR_START ? seq : seq - 1;
    st->max_frame_max_seq = mark == SR_END ? seq : seq + 1;
    if (!drop) {
      out = seq;
      have = 1;
    } else if (mark == SR_END) {
      st->drop_count = 2;
    }
    if (mark == SR_END) st->max_frame_end_seen = 1;

  } else if (frame == st->max_frame) { /* in the same frame */
    if (mark == SR_START)
      st->max_frame_start_seq = seq;
    else if (seq == st->max_frame_start_seq)
      st->max_frame_start_seq = seq - 1;

    if (mark == SR_END)
      st->max_frame_max_seq = seq;
    else if (!st->max_frame_end_seen)
      st->max_frame_max_seq = seq + 1;

    if (!drop) {
      out = (sr_u32)seq - st->drop_count;
      have = 1;
    } else if (mark == SR_END) {
      st->drop_count += (sr_u32)(seq - st->max_frame_start_seq + 1);
    }
    if (mark == SR_END) st->max_frame_end_seen = 1;

  } else if (frame == st->max_frame + 1) { /* the next consecutive frame */
    st->max_frame = frame;
    if (st->drop_max_frame && !st->max_frame_end_seen)
      st->drop_count += (sr_u32)(mark == SR_START ? seq - st->max_frame_start_seq : 3);
    else if (drop && mark == SR_END)
      st->drop_count += (sr_u32)(st->max_frame_end_seen ? seq - st->max_frame_max_seq : 2);

    st->drop_max_frame = drop;
    st->max_frame_start_seq = mark == SR_START ? seq : seq - 1;
    st->max_frame_max_seq = mark == SR_END ? seq : seq + 1;
    if (!drop) {
      out = (sr_u32)seq - st->drop_count;
      have = 1;
    }
    st->max_frame_end_seen = mark == SR_END;

  } else if (frame > st->max_frame + 1) { /* skipped to a future frame */
    if (!st->drop_max_frame && !drop &&
        (sr_u32)(frame - st->max_frame + 1) >= SR_SKIP_CADENCE)
      st->drop_count += 2;

    st->max_frame = frame;
    if (st->drop_max_frame && !st->max_frame_end_seen)
      st->drop_count += (sr_u32)(st->max_frame_max_seq - st->max_frame_start_seq);
    st->drop_max_frame = drop;

    if (mark == SR_START)
      st->max_frame_start_seq = seq;
    else if (seq == st->max_frame_start_seq)
      st->max_frame_start_seq = seq - 1;
    else if (mark == SR_INTER)
      st->max_frame_start_seq = seq - 1;
    else if (mark == SR_END)
      st->max_frame_start_seq = seq - 2;

    st->max_frame_max_seq = mark == SR_END ? seq : seq + 1;
    if (!drop) {
      out = (sr_u32)seq - st->drop_count;
      have = 1;
    } else if (mark == SR_END) {
      st->drop_count += 2;
    }
    st->max_frame_end_seen = mark == SR_END;

  } else if (frame < st->max_frame) { /* skipped back to a past frame */
    if (drop) {
      /* dropped */
    } else if (frame + 1 == st->max_frame) {
      if (!st->drop_max_frame || !st->max_frame_end_seen)
        out = (sr_u32)seq - st->drop_count;
      else
        out = (sr_u32)seq - (st->drop_count -
                             (sr_u32)(st->max_frame_max_seq - st->max_frame_start_seq + 1));
      have = 1;
    } else {
      /* frame > max_drop_frame, or unsure with _dropWhenUnsure == false: the
       * original computes the same thing on both branches. */
      out = (sr_u32)seq - st->drop_count;
      have = 1;
    }
  }

  if (drop && frame > st->max_drop_frame) st->max_drop_frame = frame;

  return have ? (int)(out & 0xffff) : -1;
}

#endif /* __SEQ_REWRITER_H__ */
