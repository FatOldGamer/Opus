#pragma once
#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

typedef struct {
    uint8_t *data;
    size_t size;
} OpusBytes;

/* Transfers an allocation on success. A failure leaves the output empty.
   Status: 0 success, 1 invalid argument, 2 kernel failure, 3 allocation failure. */
int opus_box_brep(double dx, double dy, double dz, OpusBytes *out);
void opus_bytes_free(OpusBytes bytes);

#ifdef __cplusplus
}
#endif
