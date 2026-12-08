#ifndef OPUS_REFERENCE_SPIKE_H
#define OPUS_REFERENCE_SPIKE_H

#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

/* Buffers remain readable until return. No pointers are retained.
   Gate returns 0 unknown, 1 same, 2 exact difference, 3 proven cheap difference.
   Reference/follow pack status in the high 32 bits and the resolved ordinal
   in the low 32: 0 unknown, 1 missing, 2 ambiguous, 3 incompatible,
   4 provenance changed, 5 resolved. Ordinals are local to the current B-rep. */
uint32_t opus_spike_gate_v1(const uint8_t* before, size_t before_size,
                          const uint8_t* after, size_t after_size);
uint64_t opus_spike_reference_v1(const uint8_t* data, size_t size);
uint64_t opus_spike_follow_v1(const uint8_t* data, size_t size);

#ifdef __cplusplus
}
#endif
#endif
