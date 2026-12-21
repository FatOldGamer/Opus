#include "part.h"
#include <BRepAdaptor_Surface.hxx>
#include <BRepAlgoAPI_Common.hxx>
#include <BRepAlgoAPI_Cut.hxx>
#include <BRepAlgoAPI_Fuse.hxx>
#include <BRepAlgoAPI_Splitter.hxx>
#include <Message_ProgressIndicator.hxx>
#include <gp_Pln.hxx>
#include <gp_Ax1.hxx>
#include <gp_Ax2.hxx>
#include <gp_Trsf.hxx>
#include <iomanip>
#include <BRepBuilderAPI_Copy.hxx>
#include <BRepBuilderAPI_MakeEdge.hxx>
#include <BRepBuilderAPI_MakeFace.hxx>
#include <BRepBuilderAPI_MakeVertex.hxx>
#include <BRepBuilderAPI_MakeWire.hxx>
#include <BRepBuilderAPI_Transform.hxx>
#include <BRepBndLib.hxx>
#include <BRepCheck_Analyzer.hxx>
#include <OSD_ThreadPool.hxx>
#include <OSD_Parallel.hxx>
#include <Precision.hxx>
#include <Standard_Version.hxx>
#include <BRepFilletAPI_MakeChamfer.hxx>
#include <BRepFilletAPI_MakeFillet.hxx>
#include <BRepGProp.hxx>
#include <BRepPrimAPI_MakeCylinder.hxx>
#include <BRepPrimAPI_MakeBox.hxx>
#include <BRepPrimAPI_MakePrism.hxx>
#include <BRepPrimAPI_MakeRevol.hxx>
#include <BRepTools.hxx>
#include <BRep_Builder.hxx>
#include <BRep_Tool.hxx>
#include <BOPTools_BoxTree.hxx>
#include <Bnd_Tools.hxx>
#include <TopoDS_Iterator.hxx>
#include <GProp_GProps.hxx>
#include <TopExp.hxx>
#include <TopExp_Explorer.hxx>
#include <TopLoc_Location.hxx>
#include <TopoDS.hxx>
#include <TopoDS_Compound.hxx>
#include <TopoDS_Edge.hxx>
#include <TopoDS_Face.hxx>
#include <TopoDS_Vertex.hxx>
#include <NCollection_IndexedMap.hxx>
#include <NCollection_List.hxx>
#include <algorithm>
#include <array>
#include <cmath>
#include <cstring>
#include <limits>
#include <locale>
#include <memory>
#include <numbers>
#include <sstream>
#include <vector>

// Immutable geometric support, shared only while all intervening trims are isolated.
struct Support {
    TopoDS_Shape solid;
    std::array<TopoDS_Shape, 2> caps;
    std::vector<OpusPoint> profile;
};

struct OpusShape {
    TopoDS_Shape shape;
    double stock_height = 0;
    std::vector<TopoDS_Shape> members;
    std::vector<size_t> topology;
    std::vector<std::array<double, 10>> bores;
    std::shared_ptr<const Support> support;
    bool localized = false;
};

namespace {
thread_local OpusCancel cancel = {};
class Progress final : public Message_ProgressIndicator {
    OpusCancel token = cancel;
    bool UserBreak() override { return token.poll && token.poll(token.context); }
    void Show(const Message_ProgressScope &, bool) override {}
};
template <class Fn> int guarded(Fn fn) noexcept {
    try {
        return fn();
    } catch (const std::bad_alloc &) {
        return 3;
    } catch (...) {
        return 2;
    }
}
void bytes(const void *src, size_t count, OpusBytes *out) {
    if (!count)
        return;
    auto data = std::make_unique<uint8_t[]>(count);
    std::memcpy(data.get(), src, count);
    *out = {data.release(), count};
}
} // namespace

#include "topology.hxx"
#include "path.hxx"
#include "loft.hxx"
#include "hollow.hxx"
#include "draft.hxx"
#include "offset.hxx"
#include "volume.hxx"
#include "face_hole.hxx"
#include "finish_edges.hxx"

static int sweep_in(const OpusPoint *p, size_t n, double amount, int revolve, const double *frame,
                    OpusShape **out) {
    if (!out)
        return 1;
    *out = nullptr;
    if (!p || n < 3 || !(amount > 0) || !std::isfinite(amount) || (revolve && amount > 360))
        return 1;
    return guarded([&] {
        gp_Pnt origin(0, 0, 0);
        gp_Vec u(1, 0, 0), v(0, 1, 0);
        if (frame) {
            for (size_t j = 0; j < 9; ++j)
                if (!std::isfinite(frame[j]))
                    return 1;
            origin.SetCoord(frame[0], frame[1], frame[2]);
            u.SetCoord(frame[3], frame[4], frame[5]);
            v.SetCoord(frame[6], frame[7], frame[8]);
            if (std::abs(u.Magnitude() - 1) > 1e-10 || std::abs(v.Magnitude() - 1) > 1e-10 ||
                std::abs(u.Dot(v)) > 1e-10)
                return 1;
        }
        std::vector<TopoDS_Vertex> vertices;
        double area = 0;
        for (size_t i = 0; i < n; ++i) {
            if (!std::isfinite(p[i].x) || !std::isfinite(p[i].y))
                return 1;
            const auto next = p[(i + 1) % n];
            area += (p[i].x - p[0].x) * (next.y - p[0].y) - (p[i].y - p[0].y) * (next.x - p[0].x);
            const auto point =
                frame ? origin.Translated(u * p[i].x + v * p[i].y) : gp_Pnt(p[i].x, p[i].y, 0);
            vertices.push_back(BRepBuilderAPI_MakeVertex(point).Vertex());
        }
        if (!(area > 0))
            return 1;
        BRepBuilderAPI_MakeWire wire;
        std::vector<TopoDS_Edge> edges;
        for (size_t i = 0; i < n; ++i) {
            edges.push_back(BRepBuilderAPI_MakeEdge(vertices[i], vertices[(i + 1) % n]).Edge());
            wire.Add(edges.back());
        }
        const auto face = BRepBuilderAPI_MakeFace(wire.Wire()).Face();
        auto body = std::make_unique<OpusShape>();
        if (revolve) {
            BRepPrimAPI_MakeRevol op(face, gp_Ax1(gp_Pnt(0, 0, 0), gp_Dir(0, 1, 0)),
                                     amount * std::numbers::pi / 180);
            sweep_data(*body, op, face, edges);
        } else {
            BRepPrimAPI_MakePrism op(face, frame ? u.Crossed(v) * amount : gp_Vec(0, 0, amount));
            sweep_data(*body, op, face, edges);
            // The local cutting fast path requires stock in the original XY frame.
            if (!frame) {
                body->stock_height = amount;
                body->support = std::make_shared<Support>(
                    Support{body->shape, {op.FirstShape(), op.LastShape()}, {p, p + n}});
            }
        }
        *out = body.release();
        return 0;
    });
}

int opus_sweep(const OpusPoint *p, size_t n, double amount, int revolve, OpusShape **out) {
    return sweep_in(p, n, amount, revolve, nullptr, out);
}

int opus_prism(const OpusPoint *p, size_t n, double height, const double frame[9],
               OpusShape **out) {
    if (!frame)
        return 1;
    return sweep_in(p, n, height, 0, frame, out);
}

int opus_plane(const OpusShape *body, size_t index, size_t orientation, double out[6]) {
    if (!body || !index || index > body->members.size() || orientation > TopAbs_REVERSED || !out)
        return 1;
    return guarded([&] {
        const auto &s = body->members[index - 1];
        if (s.ShapeType() != TopAbs_FACE)
            return 1;
        const BRepAdaptor_Surface surface(TopoDS::Face(s));
        if (surface.GetType() != GeomAbs_Plane)
            return 1;
        const auto plane = surface.Plane();
        const auto p = plane.Location();
        auto n = plane.XAxis().Direction().Crossed(plane.YAxis().Direction());
        // FirstShape can carry the input wire's orientation. Only the occurrence
        // in the result solid supplies the outward side of a cap.
        if (s.Orientation() != TopAbs_FORWARD && s.Orientation() != TopAbs_REVERSED)
            return 1;
        if (s.Orientation() == TopAbs_REVERSED)
            n.Reverse();
        p.Coord(out[0], out[1], out[2]);
        n.Coord(out[3], out[4], out[5]);
        return 0;
    });
}

#include "isolated.hxx"
#include "transport.hxx"

int opus_holes(const OpusShape *base, const OpusPoint *centers, size_t n, double diameter,
               double depth, int through, OpusShape **out) {
    return opus_cut(base, centers, n, diameter, depth, through, 1, out);
}

int opus_cut(const OpusShape *base, const OpusPoint *centers, size_t n, double diameter,
             double depth, int through, int localize, OpusShape **out) {
    if (!out)
        return 1;
    *out = nullptr;
    if (!base || !centers || !n || !(base->stock_height > 0) || !(diameter > 0) ||
        !std::isfinite(diameter) || (!through && (!(depth > 0) || !std::isfinite(depth))))
        return 1;
    return guarded([&] {
        NCollection_List<TopoDS_Shape> args, tools;
        for (size_t i = 0; i < n; ++i) {
            const auto p = centers[i];
            if (!std::isfinite(p.x) || !std::isfinite(p.y))
                return 1;
            gp_Ax2 axis(gp_Pnt(p.x, p.y, base->stock_height + 1), gp_Dir(0, 0, -1));
            tools.Append(BRepPrimAPI_MakeCylinder(axis, diameter / 2,
                                                  through ? base->stock_height + 2 : depth + 1)
                             .Shape());
        }
        const bool eligible = localize && through && n == 1 && base->support &&
                              interior(*base, centers[0], diameter / 2);
        const bool first = eligible && base->shape.IsSame(base->support->solid);
        if (eligible && !first) {
            auto result = isolated_cut(*base, tools);
            if (result) {
                *out = result.release();
                return 0;
            }
            if (cancel.poll && cancel.poll(cancel.context))
                return 2;
        }
        // Even a non-destructive BOP can clear Free on its input container.
        // Give it a new root, retaining the subshape identities used by history.
        args.Append(replace_children(base->shape, children(base->shape)));
        BRepAlgoAPI_Cut cut;
        cut.SetArguments(args);
        cut.SetTools(tools);
        occ::handle<Progress> progress = new Progress();
        cut.SetNonDestructive(true);
        cut.SetRunParallel(false);
        cut.Build(progress->Start());
        if (!cut.IsDone() || cut.HasErrors())
            return 2;
        auto body = std::make_unique<OpusShape>();
        if (first)
            body->support = base->support;
        body->stock_height = base->stock_height;
        body->shape = cut.Shape();
        history_data(*body, *base, cut);
        *out = body.release();
        return 0;
    });
}

int opus_edge_finish(const OpusShape *base, double size, int chamfer, size_t index,
                     size_t orientation, OpusShape **out) {
    if (!out)
        return 1;
    *out = nullptr;
    if (!base || !(size > 0) || !std::isfinite(size))
        return 1;
    return guarded([&] {
        if (!index || index > base->members.size() || orientation > TopAbs_EXTERNAL ||
            base->members[index - 1].ShapeType() != TopAbs_EDGE)
            return 1;
        const auto edge = base->members[index - 1].Oriented(TopAbs_Orientation(orientation));
        BRepBuilderAPI_Copy copy(base->shape);
        auto body = std::make_unique<OpusShape>();
        body->stock_height = base->stock_height;
        const auto target = TopoDS::Edge(copy.ModifiedShape(edge));
        occ::handle<Progress> progress = new Progress();
        if (chamfer) {
            BRepFilletAPI_MakeChamfer op(copy.Shape());
            op.Add(size, target);
            op.Build(progress->Start());
            if (!op.IsDone())
                return 2;
            body->shape = op.Shape();
            history_data(*body, *base, op, &copy);
        } else {
            BRepFilletAPI_MakeFillet op(copy.Shape());
            op.Add(size, target);
            op.Build(progress->Start());
            if (!op.IsDone())
                return 2;
            body->shape = op.Shape();
            history_data(*body, *base, op, &copy);
        }
        *out = body.release();
        return 0;
    });
}
int opus_measure(const OpusShape *base, OpusMeasure *out, OpusBytes *cylinders) {
    // Keep unbudgeted ABI callers serial. The Rust kernel has a separate lease.
    const int status = opus_properties(base, out, cylinders);
    if (status)
        return status;
    const int checked = opus_validate(base, 1, &out->valid);
    if (checked) {
        opus_bytes_free(*cylinders);
        *cylinders = {};
    }
    return checked;
}

const char *opus_kernel_version(void) { return "OCCT/" OCC_VERSION_COMPLETE; }
double opus_kernel_tolerance(void) { return Precision::Confusion(); }

// Includes the caller. Rust reserves helpers against this same process ceiling.
int opus_max_validation_threads(void) { return 4; }

int opus_validate(const OpusShape *base, int slots, int *valid) {
    if (!base || !valid || slots < 1 || slots > opus_max_validation_threads())
        return 1;
    *valid = 0;
    return guarded([&] {
        if (cancel.poll && cancel.poll(cancel.context))
            return 2;
        // DefaultPool(n) sets the size only on first use. Never resize a live
        // pool, even when some other OCCT operation initialized it earlier.
        const auto &pool = OSD_ThreadPool::DefaultPool(opus_max_validation_threads());
        const int width = pool->NbThreads();
        auto analyze = [&](int cap) {
            const bool parallel = cap > 1;
            const bool ok = BRepCheck_Analyzer(base->shape, true, parallel, false).IsValid();
            if (cancel.poll && cancel.poll(cancel.context))
                return 2;
            *valid = int(ok);
            return 0;
        };
        if (slots == 1 || width == 1 || !OSD_Parallel::ToUseOcctThreads())
            return analyze(1);
        if (width <= slots)
            return analyze(width);
        // OSD_Parallel::For supplies an explicit range to Launcher. Its default
        // launch limit cannot cap this operation. Hold back the surplus helpers
        // without starting them. A Launcher always counts its caller as one.
        const int reserve = width - slots + 1;
        OSD_ThreadPool::Launcher held(*pool, reserve);
        // A busy helper can become idle midway through analysis. Unless we own
        // every exclusion, the only safe upper bound is the serial path.
        return analyze(held.NbThreads() == reserve ? slots : 1);
    });
}

int opus_properties(const OpusShape *base, OpusMeasure *out, OpusBytes *cylinders) {
    if (!base || !out || !cylinders)
        return 1;
    *cylinders = {};
    return guarded([&] {
        NCollection_IndexedMap<TopoDS_Shape, TopTools_ShapeMapHasher> faces, edges, solids;
        TopExp::MapShapes(base->shape, TopAbs_FACE, faces);
        TopExp::MapShapes(base->shape, TopAbs_EDGE, edges);
        TopExp::MapShapes(base->shape, TopAbs_SOLID, solids);
        std::vector<std::array<double, 3>> holes;
        bool spherical = false;
        for (size_t i = 1; i <= faces.Size(); ++i) {
            auto face = TopoDS::Face(faces(i));
            BRepAdaptor_Surface s(face);
            spherical |= s.GetType() == GeomAbs_Sphere;
            if (s.GetType() != GeomAbs_Cylinder)
                continue;
            const auto cylinder = s.Cylinder();
            // Reflection reverses both the local cylinder frame and the occurrence.
            // The physical normal on a bore must still point towards its axis.
            const auto inner = cylinder.Position().Direct() ? TopAbs_REVERSED : TopAbs_FORWARD;
            if (face.Orientation() != inner ||
                std::abs(cylinder.Axis().Direction().Z()) < 1 - 1e-12 ||
                s.LastUParameter() - s.FirstUParameter() < 2 * std::numbers::pi - 1e-8)
                continue;
            holes.push_back({cylinder.Location().X(), cylinder.Location().Y(), cylinder.Radius()});
        }
        double mass;
        if (spherical) {
            mass = spherical_volume(base->shape);
        } else if (!base->bores.empty()) {
            mass = bore::volume(base->shape);
        } else {
            GProp_GProps volume;
            BRepGProp::VolumeProperties(base->shape, volume);
            mass = volume.Mass();
        }
        *out = {mass, size_t(faces.Size()), size_t(edges.Size()), size_t(solids.Size()), 0};
        std::sort(holes.begin(), holes.end());
        static_assert(sizeof(holes[0]) == 3 * sizeof(double));
        bytes(holes.data(), holes.size() * sizeof(holes[0]), cylinders);
        return 0;
    });
}
int opus_serialize(const OpusShape *base, OpusBytes *out) {
    if (!base || !out)
        return 1;
    *out = {};
    return guarded([&] {
        std::ostringstream stream;
        stream.imbue(std::locale::classic());
        BRepTools::Write(base->shape, stream);
        const auto data = stream.str();
        if (!stream || data.empty())
            return 2;
        bytes(data.data(), data.size(), out);
        return 0;
    });
}
void opus_shape_free(OpusShape *body) { delete body; }

OpusCancel opus_set_cancel(OpusCancel next) {
    const auto previous = cancel;
    cancel = next;
    return previous;
}

int opus_remove_strip_x(const OpusShape *base, double left, double right, OpusShape **out) {
    if (!out)
        return 1;
    *out = nullptr;
    if (!base || !std::isfinite(left) || !std::isfinite(right) ||
        !(right - left > Precision::Confusion()))
        return 1;
    return guarded([&] {
        ShapeIndex solids;
        TopExp::MapShapes(base->shape, TopAbs_SOLID, solids);
        if (solids.Size() != 1)
            return 1;
        // A face-based drill need not retain the original stock frame.
        // Bound the *current* body and overrun the two transverse directions.
        Bnd_Box bounds;
        BRepBndLib::Add(base->shape, bounds, false);
        if (bounds.IsVoid() || bounds.IsOpen())
            return 1;
        double x0, y0, z0, x1, y1, z1;
        bounds.Get(x0, y0, z0, x1, y1, z1);
        if (left <= x0 || right >= x1)
            return 1;
        const double extra = std::max({1., y1 - y0, z1 - z0});
        BRepPrimAPI_MakeBox box(gp_Pnt(left, y0 - extra, z0 - extra),
                                gp_Pnt(right, y1 + extra, z1 + extra));
        NCollection_List<TopoDS_Shape> args, tools;
        args.Append(replace_children(base->shape, children(base->shape)));
        tools.Append(box.Shape());
        BRepAlgoAPI_Cut cut;
        cut.SetArguments(args);
        cut.SetTools(tools);
        cut.SetNonDestructive(true);
        cut.SetRunParallel(false);
        occ::handle<Progress> progress = new Progress();
        cut.Build(progress->Start());
        if (!cut.IsDone() || cut.HasErrors() || cut.Shape().IsNull())
            return 2;
        solids.Clear();
        TopExp::MapShapes(cut.Shape(), TopAbs_SOLID, solids);
        if (solids.Size() != 2)
            return 2;
        // Two disconnected remnants on just one side do not count as a split.
        bool low = false, high = false;
        for (int i = 1; i <= 2; ++i) {
            GProp_GProps properties;
            BRepGProp::VolumeProperties(solids(i), properties);
            if (!(properties.Mass() > 0.))
                return 2;
            low |= properties.CentreOfMass().X() < left;
            high |= properties.CentreOfMass().X() > right;
        }
        if (!low || !high)
            return 2;
        auto body = std::make_unique<OpusShape>();
        body->shape = cut.Shape();
        body->stock_height = base->stock_height;
        history_data(*body, *base, cut);
        *out = body.release();
        return 0;
    });
}

namespace {
// A count of solids alone can hide a loose face or wire alongside a solid.
// Check every branch of the container before accepting its material.
bool solid_tree(const TopoDS_Shape &s) {
    if (s.IsNull() || !s.NbChildren())
        return false;
    if (s.ShapeType() == TopAbs_SOLID)
        return true;
    if (s.ShapeType() != TopAbs_COMPOUND && s.ShapeType() != TopAbs_COMPSOLID)
        return false;
    for (TopoDS_Iterator child(s); child.More(); child.Next())
        if (!solid_tree(child.Value()))
            return false;
    return true;
}

bool valid_material(const TopoDS_Shape &s) {
    if (!solid_tree(s) || !BRepCheck_Analyzer(s).IsValid())
        return false;
    for (TopExp_Explorer shell(s, TopAbs_SHELL); shell.More(); shell.Next())
        if (!BRep_Tool::IsClosed(shell.Current()))
            return false;
    for (TopExp_Explorer solid(s, TopAbs_SOLID); solid.More(); solid.Next()) {
        if (cancel.poll && cancel.poll(cancel.context))
            return false;
        GProp_GProps properties;
        BRepGProp::VolumeProperties(solid.Current(), properties);
        if (!std::isfinite(properties.Mass()) || properties.Mass() <= 0)
            return false;
    }
    return true;
}

template <class Op>
int combine_material(const OpusShape &target, const OpusShape &tool, OpusShape **out) {
    // Both inputs can still be live in the document. Isolate even root flags
    // and tolerance updates, then map the target through its own copy.
    BRepBuilderAPI_Copy left(target.shape), right(tool.shape);
    if (!left.IsDone() || !right.IsDone())
        return 2;
    NCollection_List<TopoDS_Shape> args, tools;
    args.Append(left.Shape());
    tools.Append(right.Shape());
    Op op;
    op.SetArguments(args);
    op.SetTools(tools);
    op.SetNonDestructive(true);
    op.SetRunParallel(false);
    occ::handle<Progress> progress = new Progress();
    op.Build(progress->Start());
    if (!op.IsDone() || op.HasErrors() || !valid_material(op.Shape()))
        return 2;
    auto body = std::make_unique<OpusShape>();
    body->shape = op.Shape();
    // Neither the clipped stock bounds nor local-cut support can be inferred
    // from one input after a general boolean.
    history_data(*body, target, op, &left);
    if (cancel.poll && cancel.poll(cancel.context))
        return 2;
    *out = body.release();
    return 0;
}
} // namespace

int opus_combine(const OpusShape *target, const OpusShape *tool, size_t mode, OpusShape **out) {
    if (!out)
        return 1;
    *out = nullptr;
    if (!target || !tool || target == tool || mode > 2)
        return 1;
    return guarded([&] {
        if (cancel.poll && cancel.poll(cancel.context))
            return 2;
        if (!solid_tree(target->shape) || !solid_tree(tool->shape))
            return 1;
        switch (mode) {
        case 0:
            return combine_material<BRepAlgoAPI_Fuse>(*target, *tool, out);
        case 1:
            return combine_material<BRepAlgoAPI_Cut>(*target, *tool, out);
        default:
            return combine_material<BRepAlgoAPI_Common>(*target, *tool, out);
        }
    });
}

int opus_select_solid(const OpusShape *base, size_t index, size_t orientation, OpusShape **out) {
    if (!out)
        return 1;
    *out = nullptr;
    if (!base || !index || index > base->members.size() || orientation > TopAbs_REVERSED)
        return 1;
    return guarded([&] {
        const auto &face = base->members[index - 1];
        if (face.ShapeType() != TopAbs_FACE)
            return 1;
        TopoDS_Shape selected;
        for (TopExp_Explorer solid(base->shape, TopAbs_SOLID); solid.More(); solid.Next()) {
            if (cancel.poll && cancel.poll(cancel.context))
                return 2;
            for (TopExp_Explorer it(solid.Current(), TopAbs_FACE); it.More(); it.Next()) {
                if (!face.IsSame(it.Current()))
                    continue;
                if (!selected.IsNull())
                    return 1; // A shared face does not identify a unique side.
                selected = solid.Current();
                break;
            }
        }
        if (selected.IsNull())
            return 1;
        ShapeIndex retained;
        TopExp::MapShapes(selected, retained);
        BRepBuilderAPI_Copy copy(selected);
        if (!copy.IsDone() || !valid_material(copy.Shape()))
            return 2;
        auto body = std::make_unique<OpusShape>();
        body->shape = copy.Shape();
        write_topology(*body, base->members.size(), [&](auto &output) {
            output.words.push_back(0);
            output.words.push_back(base->members.size());
            for (const auto &prior : base->members) {
                Member image{};
                if (retained.Contains(prior)) {
                    image = output.id(copy.ModifiedShape(prior));
                    if (!image[0])
                        throw std::logic_error("incomplete solid selection history");
                    image[1] = size_t(body->members.at(image[0] - 1).Orientation());
                }
                output.words.push_back(!image[0]);
                output.append(image);
                output.words.push_back(0);
                output.words.push_back(0);
            }
        });
        if (cancel.poll && cancel.poll(cancel.context))
            return 2;
        *out = body.release();
        return 0;
    });
}

int opus_mass_bounds(const OpusShape *body, double out[9]) {
    if (!body || !out)
        return 1;
    return guarded([&] {
        if (cancel.poll && cancel.poll(cancel.context))
            return 2;
        Bnd_Box box;
        BRepBndLib::AddOptimal(body->shape, box, false, false);
        if (box.IsVoid() || box.IsOpen())
            return 2;
        GProp_GProps properties;
        BRepGProp::VolumeProperties(body->shape, properties);
        if (!std::isfinite(properties.Mass()) || properties.Mass() <= 0)
            return 2;
        box.Get(out[0], out[1], out[2], out[3], out[4], out[5]);
        properties.CentreOfMass().Coord(out[6], out[7], out[8]);
        return 0;
    });
}

int opus_bisect(const OpusShape *base, double x, OpusShape **out) {
    if (!out)
        return 1;
    *out = nullptr;
    if (!base || !std::isfinite(x))
        return 1;
    return guarded([&] {
        NCollection_List<TopoDS_Shape> args, tools;
        args.Append(replace_children(base->shape, children(base->shape)));
        tools.Append(BRepBuilderAPI_MakeFace(gp_Pln(gp_Pnt(x, 0, 0), gp_Dir(1, 0, 0))).Face());
        BRepAlgoAPI_Splitter split;
        occ::handle<Progress> progress = new Progress();
        split.SetArguments(args);
        split.SetTools(tools);
        split.SetNonDestructive(true);
        split.SetRunParallel(false);
        split.Build(progress->Start());
        if (!split.IsDone() || split.HasErrors())
            return 2;
        auto body = std::make_unique<OpusShape>();
        body->stock_height = base->stock_height;
        body->shape = split.Shape();
        history_data(*body, *base, split);
        *out = body.release();
        return 0;
    });
}

int opus_mirror(const OpusShape *base, const double point[3], const double normal[3], int keep,
                OpusShape **out) {
    if (!out)
        return 1;
    *out = nullptr;
    if (!base || !point || !normal || (keep != 0 && keep != 1))
        return 1;
    double scale = 0;
    for (size_t i = 0; i < 3; ++i) {
        if (!std::isfinite(point[i]) || !std::isfinite(normal[i]))
            return 1;
        scale = std::max(scale, std::abs(normal[i]));
    }
    if (!(scale > 0))
        return 1;
    return guarded([&] {
        // Keep the norm in [1, sqrt(3)] before gp_Dir takes a squared magnitude.
        const gp_Dir axis(normal[0] / scale, normal[1] / scale, normal[2] / scale);
        gp_Trsf transform;
        transform.SetMirror(gp_Ax2(gp_Pnt(point[0], point[1], point[2]), axis));
        for (int i = 1; i <= 3; ++i)
            if (!std::isfinite(transform.Value(i, 4)))
                return 1;
        BRepBuilderAPI_Transform mirror(base->shape, transform, true);
        if (!mirror.IsDone() || mirror.Shape().IsNull())
            return 2;
        auto body = std::make_unique<OpusShape>();
        TopoDS_Shape retained;
        if (keep) {
            // Add clears Free on its argument. Only put a new root into the
            // compound, preserving both the live input and its member identities.
            retained = replace_children(base->shape, children(base->shape));
            BRep_Builder builder;
            TopoDS_Compound pair;
            builder.MakeCompound(pair);
            builder.Add(pair, retained);
            builder.Add(pair, mirror.Shape());
            body->shape = pair;
        } else {
            body->shape = mirror.Shape();
        }
        // Only a vertical plane preserves the complete stock Z interval.
        // The original local-trim support belongs to a different XY profile.
        if (normal[2] == 0)
            body->stock_height = base->stock_height;
        write_topology(*body, base->members.size(), [&](auto &output) {
            output.words.push_back(0);
            output.words.push_back(base->members.size());
            for (const auto &source : base->members) {
                const auto &image = mirror.ModifiedShape(source);
                auto mapped = output.id(image);
                if (!mapped[0] || image.ShapeType() != source.ShapeType())
                    throw std::logic_error("incomplete mirror history");
                // ModifiedShape supplies the identity, not necessarily the
                // orientation of the occurrence inside the resulting solid.
                mapped[1] = size_t(body->members.at(mapped[0] - 1).Orientation());
                Member original{};
                if (keep) {
                    original = output.id(source.IsSame(base->shape) ? retained : source);
                    if (!original[0] || original[0] == mapped[0])
                        throw std::logic_error("invalid retained mirror member");
                }
                output.words.push_back(0); // deleted
                output.append(original);
                output.words.push_back(keep ? 0 : 1); // modified count
                if (keep)
                    output.words.push_back(1); // generated count
                output.append(mapped);
                if (!keep)
                    output.words.push_back(0); // generated count
            }
        });
        *out = body.release();
        return 0;
    });
}

namespace {
// Equal envelopes are candidates, never a proof of coincidence. The common
// case is the same solid from an earlier pattern, at the same placement.
bool same_material(const TopoDS_Shape &a, const TopoDS_Shape &b) {
    if (a.IsPartner(b)) {
        const auto &ta = a.Location().Transformation();
        const auto &tb = b.Location().Transformation();
        bool same_frame = true;
        for (int i = 1; i <= 3; ++i)
            for (int j = 1; j <= 3; ++j)
                same_frame &= ta.Value(i, j) == tb.Value(i, j);
        if (same_frame)
            return (ta.TranslationPart() - tb.TranslationPart()).Modulus() <=
                   Precision::Confusion();
    }
    // Independent solids (e.g. reflected parts with asymmetric holes).
    // Run each direction on private copies. If a cut fails, refuse this
    // position rather than assuming that the two solids are different.
    auto empty_difference = [](const TopoDS_Shape &lhs, const TopoDS_Shape &rhs) {
        NCollection_List<TopoDS_Shape> args, tools;
        args.Append(BRepBuilderAPI_Copy(lhs).Shape());
        tools.Append(BRepBuilderAPI_Copy(rhs).Shape());
        BRepAlgoAPI_Cut cut;
        cut.SetArguments(args);
        cut.SetTools(tools);
        cut.SetNonDestructive(true);
        cut.SetRunParallel(false);
        occ::handle<Progress> progress = new Progress();
        cut.Build(progress->Start());
        if (!cut.IsDone() || cut.HasErrors() || cut.Shape().IsNull())
            throw std::logic_error("indeterminate pattern coincidence");
        return !TopExp_Explorer(cut.Shape(), TopAbs_SOLID).More();
    };
    return empty_difference(a, b) && empty_difference(b, a);
}

struct PatternSolid {
    TopoDS_Shape shape;
    gp_Pnt low, high;
};

Bnd_Box pattern_bounds(const TopoDS_Shape &part) {
    Bnd_Box box;
    BRepBndLib::AddOptimal(part, box, false, false);
    if (box.IsOpen() || box.IsVoid())
        throw std::logic_error("unbounded pattern solid");
    return box;
}

// For repeated translations or rotations, coincidence at i and j implies
// coincidence at i-j and zero. Index the source only, even for nested rows.
struct PatternSource {
    std::vector<PatternSolid> solids;
    BOPTools_BoxTree tree;

    explicit PatternSource(const OpusShape &base) {
        for (const auto &part : base.members) {
            if (part.ShapeType() != TopAbs_SOLID)
                continue;
            const auto box = pattern_bounds(part);
            solids.push_back({part, box.CornerMin(), box.CornerMax()});
        }
        if (solids.size() < 2)
            return;
        tree.SetSize(int(solids.size()));
        for (size_t i = 0; i < solids.size(); ++i) {
            const auto &p = solids[i].low;
            tree.Add(int(i), Bnd_Tools::Bnd2BVH(Bnd_Box(p, p)));
        }
        tree.Build();
    }

    bool accepts(const TopLoc_Location &move, const gp_Vec &previous, bool rotation) {
        const double tol = Precision::Confusion();
        const gp_Vec shift(move.Transformation().TranslationPart());
        for (const auto &s : solids) {
            auto low = s.low.Translated(shift), high = s.high.Translated(shift);
            if (rotation) {
                // Rotating the old bounding box would give the wrong extrema
                // for non-box solids. Query the actual placed geometry instead.
                const auto box = pattern_bounds(s.shape.Moved(move));
                low = box.CornerMin();
                high = box.CornerMax();
            }
            for (int j = 1; j <= 3; ++j) {
                if (!std::isfinite(low.Coord(j)) || !std::isfinite(high.Coord(j)))
                    return false;
                const double scale = std::max(
                    {std::abs(shift.Coord(j)), std::abs(low.Coord(j)), std::abs(high.Coord(j))});
                if (!std::isfinite(scale) || scale * std::numeric_limits<double>::epsilon() > tol)
                    return false;
            }
            if (!rotation && (low.Distance(s.low.Translated(previous)) <= tol ||
                              high.Distance(s.high.Translated(previous)) <= tol))
                return false;
            auto duplicate = [&](const PatternSolid &t) {
                return low.Distance(t.low) <= tol && high.Distance(t.high) <= tol &&
                       same_material(s.shape.Moved(move), t.shape);
            };
            if (solids.size() == 1) {
                // A rotation can map a symmetric body onto itself.
                if (rotation && duplicate(s))
                    return false;
                continue;
            }
            Bnd_Box query(low, low);
            query.Enlarge(tol);
            BOPTools_BoxTreeSelector matches;
            matches.SetBVHSet(&tree);
            matches.SetBox(Bnd_Tools::Bnd2BVH(query));
            matches.Select();
            for (int j : matches.Indices()) {
                if (duplicate(solids[j]))
                    return false;
            }
        }
        return true;
    }
};

gp_Trsf pattern_rotation(const double point[3], const gp_Vec &unit, double degrees) {
    gp_Trsf transform;
    transform.SetRotation(gp_Ax1(gp_Pnt(), gp_Dir(unit)), degrees * std::numbers::pi / 180.);
    // A quarter turn about a coordinate axis is a signed permutation.
    // Make it exact before multiplying by the (possibly distant) axis point.
    if (std::remainder(degrees, 90.) == 0 &&
        (unit.X() == 0) + (unit.Y() == 0) + (unit.Z() == 0) == 2) {
        const auto m = [&](int i, int j) { return double(std::lround(transform.Value(i, j))); };
        transform.SetValues(m(1, 1), m(1, 2), m(1, 3), 0., m(2, 1), m(2, 2), m(2, 3), 0., m(3, 1),
                            m(3, 2), m(3, 3), 0.);
    }
    const gp_Pnt pivot(point[0], point[1], point[2]);
    transform.SetTranslationPart(gp_Vec(pivot.Transformed(transform), pivot));
    return transform;
}

// A point selects an axis of rotation. Without it, step is a distance in mm.
int place_pattern(const OpusShape *base, const double *point, const double direction[3],
                  double step, size_t count, uint32_t *failed, OpusShape **out) {
    if (!out || !failed)
        return 1;
    *out = nullptr;
    *failed = 0;
    if (!base || !direction || count < 2 || count > 1024 || !std::isfinite(step))
        return 1;
    double scale = 0;
    for (size_t j = 0; j < 3; ++j) {
        if (!std::isfinite(direction[j]) || (point && !std::isfinite(point[j])))
            return 1;
        scale = std::max(scale, std::abs(direction[j]));
    }
    if (!(scale > 0) || base->members.empty())
        return 1;
    const double x = direction[0] / scale, y = direction[1] / scale, z = direction[2] / scale;
    const double norm = std::sqrt(x * x + y * y + z * z);
    const gp_Vec unit(x / norm, y / norm, z / norm);
    const bool rotation = point != nullptr;
    if (rotation)
        step = std::remainder(step, 360.);
    const int code = guarded([&] {
        *failed = 1;
        if (!rotation && step <= Precision::Confusion())
            return 4;
        const size_t n = base->members.size();
        constexpr size_t max_words = (32u << 20) / sizeof(size_t);
        PatternSource source(*base);
        if (source.solids.empty())
            return 1;
        auto body = std::make_unique<OpusShape>();
        // Adding a child clears its Free flag. Never add the live input root.
        // Use the same location objects for placement and history: OCCT uses
        // location identity, not matrix equality, when looking up a member.
        const auto root = replace_children(base->shape, children(base->shape));
        BRep_Builder builder;
        TopoDS_Compound result;
        builder.MakeCompound(result);
        builder.Add(result, root);
        std::vector<TopLoc_Location> moves;
        moves.reserve(count - 1);
        gp_Vec previous(0, 0, 0);
        for (size_t i = 1; i < count; ++i) {
            if (cancel.poll && cancel.poll(cancel.context))
                return 2;
            *failed = uint32_t(i);
            const double amount = step * double(i);
            // Budget raw topology before allocating the position. It contains
            // 4 header words and n * (3 * positions + 3) kinds/history words.
            if (!std::isfinite(amount) || n > (max_words - 4) / (3 * (i + 1) + 3))
                return 4;
            gp_Trsf transform;
            if (rotation) {
                // Always rotate the source directly, without accumulating
                // drift from previous positions. A full turn repeats slot 0.
                const double degrees = std::remainder(amount, 360.);
                if (degrees == 0)
                    return 4;
                transform = pattern_rotation(point, unit, degrees);
                for (int j = 1; j <= 3; ++j)
                    if (!std::isfinite(transform.Value(j, 4)) ||
                        std::abs(transform.Value(j, 4)) * std::numeric_limits<double>::epsilon() >
                            Precision::Confusion())
                        return 4;
            } else {
                transform.SetTranslation(unit * amount);
            }
            moves.emplace_back(transform);
            if (!source.accepts(moves.back(), previous, rotation))
                return 4;
            builder.Add(result, root.Moved(moves.back()));
            previous = gp_Vec(transform.TranslationPart());
        }
        body->shape = result;
        if (rotation ? (direction[0] == 0 && direction[1] == 0) : direction[2] == 0)
            body->stock_height = base->stock_height;
        write_topology(*body, n, [&](auto &output) {
            if (body->members.size() != 1 + count * n)
                throw std::logic_error("incomplete pattern");
            output.words.reserve(4 + n * (3 * count + 3));
            output.words.push_back(0);
            output.words.push_back(n);
            for (const auto &member : base->members) {
                const auto &original = member.IsSame(base->shape) ? root : member;
                const auto id = output.id(original);
                if (!id[0])
                    throw std::logic_error("missing retained pattern member");
                output.words.push_back(0); // deleted
                output.append(id);
                output.words.push_back(0); // modified count
                output.words.push_back(moves.size());
                for (size_t j = 0; j < moves.size(); ++j) {
                    *failed = uint32_t(j + 1);
                    const auto image = output.id(original.Moved(moves[j]));
                    if (image[0] != id[0] + n * (j + 1) || image[1] != id[1])
                        throw std::logic_error("incomplete pattern history");
                    output.append(image);
                }
            }
        });
        *out = body.release();
        *failed = 0;
        return 0;
    });
    if (code == 2 && !(cancel.poll && cancel.poll(cancel.context)))
        return 4;
    return code;
}
} // namespace

int opus_linear_pattern(const OpusShape *base, const double direction[3], double step, size_t count,
                        uint32_t *failed, OpusShape **out) {
    return place_pattern(base, nullptr, direction, step, count, failed, out);
}

int opus_circular_pattern(const OpusShape *base, const double point[3], const double direction[3],
                          double angle, size_t count, uint32_t *failed, OpusShape **out) {
    if (!point)
        return 1;
    return place_pattern(base, point, direction, angle, count, failed, out);
}
