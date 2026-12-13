#pragma once
#include <stdint.h>
#ifdef __cplusplus
extern "C" {
#endif
/* Counters are process-wide. The current id is local to the calling thread.
   Zero denotes the unmodified OCCT allocator. Read totals at a quiescent point. */
typedef struct {
    uint64_t created, released, destroyed, current_id;
} OpusWorkerStats;

/* 0 = acquired, 1 = stock library, 2 = invalid nesting, 3 = allocation failure.
   A successful acquisition must be paired with leave on the same thread. */
int opus_worker_enter(void);
void opus_worker_leave(void);
int opus_worker_stats(OpusWorkerStats *out);

typedef struct {
    int (*enter)(void);
    void (*leave)(void);
    void (*stats)(OpusWorkerStats *);
} OpusWorkerApiV1;
#ifdef __cplusplus
}
#endif
