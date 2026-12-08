#pragma once
#include "box.h"
#ifdef __cplusplus
extern "C" {
#endif
typedef struct OpusShape OpusShape;
typedef struct { double x, y; } OpusPoint;
typedef struct { double volume; size_t faces, edges, solids; int valid; } OpusMeasure;
int opus_sweep(const OpusPoint *points, size_t count, double amount, int revolve, OpusShape **out);
int opus_holes(const OpusShape *body, const OpusPoint *centers, size_t count, double diameter,
               double depth, int through, OpusShape **out);
int opus_edge_finish(const OpusShape *body, double size, int chamfer, int rear_top, OpusShape **out);
int opus_measure(const OpusShape *body, OpusMeasure *out, OpusBytes *cylinders);
int opus_serialize(const OpusShape *body, OpusBytes *out);
int opus_ports(const OpusShape *body, OpusBytes *out);
int opus_bisect(const OpusShape *body, double x, OpusShape **out);
typedef struct { int (*poll)(const void *); const void *context; } OpusCancel;
OpusCancel opus_set_cancel(OpusCancel next);
void opus_shape_free(OpusShape *body);
#ifdef __cplusplus
}
#endif
