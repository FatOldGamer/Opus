#pragma once
#include "box.h"
#ifdef __cplusplus
extern "C" {
#endif
typedef struct OpusShape OpusShape;
typedef struct {
    double x, y;
} OpusPoint;
typedef struct {
    double volume;
    size_t faces, edges, solids;
    int valid;
} OpusMeasure;
int opus_sweep(const OpusPoint *points, size_t count, double amount, int revolve, OpusShape **out);
/* [origin, local unit X, local unit Y] in world coordinates. */
int opus_prism(const OpusPoint *p, size_t n, double height, const double frame[9], OpusShape **out);
/* [point, outward normal] for one planar face. */
int opus_plane(const OpusShape *body, size_t index, size_t orientation, double out[6]);
int opus_holes(const OpusShape *body, const OpusPoint *centers, size_t count, double diameter,
               double depth, int through, OpusShape **out);
int opus_cut(const OpusShape *body, const OpusPoint *centers, size_t count, double diameter,
             double depth, int through, int localize, OpusShape **out);
int opus_localized_cut(const OpusShape *body);
int opus_distinct(const OpusShape *a, const OpusShape *b);
int opus_edge_finish(const OpusShape *body, double size, int chamfer, size_t index,
                     size_t orientation, OpusShape **out);
int opus_measure(const OpusShape *body, OpusMeasure *out, OpusBytes *cylinders);
/* Split route for budgeted callers. Properties alone never certify validity. */
int opus_properties(const OpusShape *body, OpusMeasure *out, OpusBytes *cylinders);
int opus_max_validation_threads(void);
const char *opus_kernel_version(void);
double opus_kernel_tolerance(void);
int opus_validate(const OpusShape *body, int slots, int *valid);
int opus_serialize(const OpusShape *body, OpusBytes *out);
/* Internal only. Thaw requires intact bytes from this process, never file data. */
int opus_freeze(const OpusShape *body, OpusBytes *out);
int opus_thaw(const uint8_t *data, size_t size, OpusShape **out);
/* Native words, one-based global TopExp indices. Zero denotes no image.
   The buffer belongs to the caller and must be released with opus_bytes_free. */
int opus_topology(const OpusShape *body, OpusBytes *out);
/* [TopAbs type, mass, center X, Y, Z] for a single edge or surface. */
int opus_witness(const OpusShape *body, size_t index, size_t orientation, double out[5]);
int opus_bisect(const OpusShape *body, double x, OpusShape **out);
typedef struct {
    int (*poll)(const void *);
    const void *context;
} OpusCancel;
OpusCancel opus_set_cancel(OpusCancel next);
void opus_shape_free(OpusShape *body);
#ifdef __cplusplus
}
#endif
