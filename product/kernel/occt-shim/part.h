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
typedef struct {
    size_t count;
    double xyz[3][3];
} OpusPathSpan;
/* One ordered span is [from,to] or [from,through,to] in world coordinates. */
int opus_path_sweep(const OpusPoint *p, size_t n, const OpusPathSpan *path, size_t spans,
                    const double axis[3], OpusShape **out);
/* Section-major array of count * n XYZ triples. Column i identifies one rail. */
int opus_loft(const double (*xyz)[3], size_t count, size_t n, OpusShape **out);
/* One or more unique face members (one-based index, orientation). */
int opus_shell(const OpusShape *base, const size_t (*openings)[2], size_t count, double thickness,
               int outward, OpusShape **out);
/* Draft planar walls about a shared neutral face or a straight boundary edge. */
int opus_draft(const OpusShape *base, const size_t (*faces)[2], size_t count,
               const size_t neutral[2], const double pull[3], double degrees, OpusShape **out);
/* Closed offset of a single solid. Round joins use arcs where faces separate. */
int opus_offset(const OpusShape *base, double distance, int rounded, OpusShape **out);
/* One selected face. Centres are points in the model frame. Through requires depth 0.
   Topology ends[i+1] names the cutter's wall and its optional floor. */
int opus_face_hole(const OpusShape *base, const size_t support[2], const double (*centres)[3],
                   size_t count, double diameter, double depth, int through, OpusShape **out);
/* One row per centre: entry XYZ, inward unit normal, end XYZ, removed volume. */
int opus_bore_info(const OpusShape *body, size_t count, double (*out)[10]);
/* [origin, local unit X, local unit Y] in world coordinates. */
int opus_prism(const OpusPoint *p, size_t n, double height, const double frame[9], OpusShape **out);
/* [point, outward normal] for one planar face. */
int opus_plane(const OpusShape *body, size_t index, size_t orientation, double out[6]);
/* [signed radius, unit axis] for a cylinder, [signed radius, 0, 0, 0] for a sphere. */
int opus_curvature(const OpusShape *body, size_t index, size_t orientation, double out[4]);
int opus_holes(const OpusShape *body, const OpusPoint *centers, size_t count, double diameter,
               double depth, int through, OpusShape **out);
int opus_cut(const OpusShape *body, const OpusPoint *centers, size_t count, double diameter,
             double depth, int through, int localize, OpusShape **out);
int opus_localized_cut(const OpusShape *body);
int opus_distinct(const OpusShape *a, const OpusShape *b);
int opus_edge_finish(const OpusShape *body, double size, int chamfer, size_t index,
                     size_t orientation, OpusShape **out);
/* One operation for all edge fragments. Equal distances need no first face
   ([0,0]); for a fillet, first is the radius and second is zero. Groups are
   zero-based source selections. Status 4 identifies a bad edge, 5 a group
   spanning solids. Both set failed to a zero-based position in edges. */
int opus_finish_edges(const OpusShape *base, const size_t (*edges)[2], size_t count,
                      const size_t (*supports)[2], const size_t *groups, double first,
                      double second, int chamfer, uint32_t *failed, OpusShape **out);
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
/* One pair of one-based vertex indices per directed edge (index, forward/reversed).
   Both arrays contain count rows. Read out only on success. */
int opus_edge_vertices(const OpusShape *body, const size_t (*edges)[2], size_t count,
                       size_t (*out)[2]);
/* [TopAbs type, mass, center X, Y, Z] for one vertex (mass 0), edge or face. */
int opus_witness(const OpusShape *body, size_t index, size_t orientation, double out[5]);
int opus_bisect(const OpusShape *body, double x, OpusShape **out);
/* Remove the material between two world-X planes, retaining both solids. */
int opus_remove_strip_x(const OpusShape *body, double left, double right, OpusShape **out);
/* mode: 0 union, 1 target minus tool, 2 intersection. History indexes the target. */
int opus_combine(const OpusShape *target, const OpusShape *tool, size_t mode, OpusShape **out);
/* Extract the unique solid containing the indicated face of the result. */
int opus_select_solid(const OpusShape *body, size_t index, size_t orientation, OpusShape **out);
/* [minimum XYZ, maximum XYZ, centre of mass XYZ] at unit volume density. */
int opus_mass_bounds(const OpusShape *body, double out[9]);
/* Plane through point, normal of arbitrary nonzero length. Keep adds the original
   as a separate child of the result, without fusing the two shapes. */
int opus_mirror(const OpusShape *body, const double point[3], const double normal[3], int keep,
                OpusShape **out);
/* Count includes the source at position zero. Status 4 reports the first
   unbuildable position in failed, with no partially constructed output. */
int opus_linear_pattern(const OpusShape *body, const double direction[3], double step, size_t count,
                        uint32_t *failed, OpusShape **out);
/* Right-hand rotation in degrees per position, about point + t * direction.
   The same position and failure rules apply as for the linear pattern. */
int opus_circular_pattern(const OpusShape *body, const double point[3], const double direction[3],
                          double angle, size_t count, uint32_t *failed, OpusShape **out);
typedef struct {
    int (*poll)(const void *);
    const void *context;
} OpusCancel;
OpusCancel opus_set_cancel(OpusCancel next);
void opus_shape_free(OpusShape *body);
#ifdef __cplusplus
}
#endif
