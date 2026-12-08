#ifndef OPUS_OWNER_SPIKE_H
#define OPUS_OWNER_SPIKE_H

#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

/* Versioned OPE2 messages with little-endian integer fields. Requests are at
   most 64 bytes. Output requires at least 128 bytes of writable capacity.
   A return of zero means no write and, for invalid output, no mutation.
   Buffer memory remains with the caller. Handles used from another thread,
   wrong object class, or a previous generation are rejected. */
size_t opus_owner_call_v1(const uint8_t* input, size_t size, uint8_t* output, size_t capacity);

#ifdef __cplusplus
}
#endif
#endif
