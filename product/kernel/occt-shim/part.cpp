#include "part.h"
#include <BRepAdaptor_Surface.hxx>
#include <BRepAlgoAPI_Cut.hxx>
#include <BRepAlgoAPI_Splitter.hxx>
#include <Message_ProgressIndicator.hxx>
#include <gp_Pln.hxx>
#include <iomanip>
#include <BRepBuilderAPI_Copy.hxx>
#include <BRepBuilderAPI_MakeEdge.hxx>
#include <BRepBuilderAPI_MakeFace.hxx>
#include <BRepBuilderAPI_MakeVertex.hxx>
#include <BRepBuilderAPI_MakeWire.hxx>
#include <BRepCheck_Analyzer.hxx>
#include <OSD_ThreadPool.hxx>
#include <OSD_Parallel.hxx>
#include <Precision.hxx>
#include <Standard_Version.hxx>
#include <BRepFilletAPI_MakeChamfer.hxx>
#include <BRepFilletAPI_MakeFillet.hxx>
#include <BRepGProp.hxx>
#include <BRepPrimAPI_MakeCylinder.hxx>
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
#include <TopoDS.hxx>
#include <TopoDS_Edge.hxx>
#include <TopoDS_Face.hxx>
#include <TopoDS_Vertex.hxx>
#include <NCollection_IndexedMap.hxx>
#include <NCollection_List.hxx>
#include <algorithm>
#include <array>
#include <cmath>
#include <cstring>
#include <locale>
#include <memory>
#include <numbers>
#include <sstream>
#include <vector>

// Immutable geometric support, shared only while all intervening trims are isolated.
struct Support {
    TopoDS_Shape solid, top;
    std::vector<OpusPoint> profile;
};
// The two named edges are established by the extrusion history. A lost or ambiguous
// edge stays unresolved. Later edits must never bind it to a new extremal edge.
struct OpusShape {
    TopoDS_Shape shape;
    TopoDS_Edge front_bottom, rear_top;
    double stock_height = 0;
    std::array<std::vector<TopoDS_Shape>, 4> refs;
    using Members = std::vector<std::array<size_t, 2>>;
    struct Change {
        bool deleted, retained;
        Members modified, generated;
    };
    std::array<std::vector<Change>, 4> history;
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
template <class Op>
void forward(OpusShape &dest, const OpusShape &src, Op &op, BRepBuilderAPI_Copy *copy = nullptr) {
    NCollection_IndexedMap<TopoDS_Shape, TopTools_ShapeMapHasher> index;
    TopExp::MapShapes(dest.shape, index);
    for (size_t i = 0; i < src.refs.size(); ++i) {
        dest.refs[i].clear();
        dest.history[i].clear();
        for (const auto &source : src.refs[i]) {
            const auto prior = copy ? copy->ModifiedShape(source) : source;
            const auto &modified = op.Modified(prior);
            auto members = [&](const auto &shapes) {
                OpusShape::Members list;
                for (const auto &s : shapes)
                    list.push_back({size_t(index.FindIndex(s)), size_t(s.Orientation())});
                std::sort(list.begin(), list.end());
                return list;
            };
            const auto modified_ids = members(modified);
            auto add = [&](const TopoDS_Shape &s) {
                if (s.ShapeType() != prior.ShapeType() || !index.Contains(s))
                    return;
                auto &v = dest.refs[i];
                if (std::none_of(v.begin(), v.end(),
                                 [&](const auto &old) { return old.IsSame(s); }))
                    v.push_back(s);
            };
            add(prior);
            for (const auto &s : modified)
                add(s);
            const auto &generated = op.Generated(prior);
            for (const auto &s : generated)
                add(s);
            dest.history[i].push_back(
                {op.IsDeleted(prior), index.Contains(prior), modified_ids, members(generated)});
        }
    }
}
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
void retain_edges(OpusShape &body) {
    auto unique = [&](size_t i) {
        return body.refs[i].size() == 1 ? TopoDS::Edge(body.refs[i][0]) : TopoDS_Edge();
    };
    body.front_bottom = unique(1);
    body.rear_top = unique(3);
}
} // namespace

int opus_sweep(const OpusPoint *p, size_t n, double amount, int revolve, OpusShape **out) {
    if (!out)
        return 1;
    *out = nullptr;
    if (!p || n < 3 || !(amount > 0) || !std::isfinite(amount) || (revolve && amount > 360))
        return 1;
    return guarded([&] {
        std::vector<TopoDS_Vertex> vertices;
        double ymin = p[0].y, ymax = ymin, area = 0;
        for (size_t i = 0; i < n; ++i) {
            if (!std::isfinite(p[i].x) || !std::isfinite(p[i].y))
                return 1;
            const auto next = p[(i + 1) % n];
            area += (p[i].x - p[0].x) * (next.y - p[0].y) - (p[i].y - p[0].y) * (next.x - p[0].x);
            ymin = std::min(ymin, p[i].y);
            ymax = std::max(ymax, p[i].y);
            vertices.push_back(BRepBuilderAPI_MakeVertex(gp_Pnt(p[i].x, p[i].y, 0)).Vertex());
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
            body->shape = op.Shape();
        } else {
            BRepPrimAPI_MakePrism op(face, gp_Vec(0, 0, amount));
            body->shape = op.Shape();
            body->stock_height = amount;
            body->refs[0].push_back(op.LastShape());
            size_t front = 0, rear = 0;
            for (size_t i = 0; i < n; ++i) {
                const auto next = p[(i + 1) % n];
                if (std::abs(p[i].y - ymin) <= 1e-7 && std::abs(next.y - ymin) <= 1e-7) {
                    body->front_bottom = TopoDS::Edge(op.FirstShape(edges[i]));
                    ++front;
                    body->refs[1].push_back(body->front_bottom);
                    body->refs[2].push_back(op.LastShape(edges[i]));
                }
                if (std::abs(p[i].y - ymax) <= 1e-7 && std::abs(next.y - ymax) <= 1e-7) {
                    body->rear_top = TopoDS::Edge(op.LastShape(edges[i]));
                    ++rear;
                    body->refs[3].push_back(body->rear_top);
                }
            }
            if (front != 1)
                body->front_bottom.Nullify();
            if (rear != 1)
                body->rear_top.Nullify();
            body->support =
                std::make_shared<Support>(Support{body->shape, op.LastShape(), {p, p + n}});
        }
        *out = body.release();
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
        auto body = std::make_unique<OpusShape>(*base);
        if (!first)
            body->support.reset();
        body->localized = false;
        body->shape = cut.Shape();
        forward(*body, *base, cut);
        retain_edges(*body);
        *out = body.release();
        return 0;
    });
}

int opus_edge_finish(const OpusShape *base, double size, int chamfer, int rear, OpusShape **out) {
    if (!out)
        return 1;
    *out = nullptr;
    if (!base || !(size > 0) || !std::isfinite(size))
        return 1;
    return guarded([&] {
        const auto edge = rear ? base->rear_top : base->front_bottom;
        if (edge.IsNull())
            return 1;
        BRepBuilderAPI_Copy copy(base->shape);
        auto body = std::make_unique<OpusShape>();
        body->stock_height = base->stock_height;
        if (!base->front_bottom.IsNull())
            body->front_bottom = TopoDS::Edge(copy.ModifiedShape(base->front_bottom));
        if (!base->rear_top.IsNull())
            body->rear_top = TopoDS::Edge(copy.ModifiedShape(base->rear_top));
        const auto target = TopoDS::Edge(copy.ModifiedShape(edge));
        occ::handle<Progress> progress = new Progress();
        if (chamfer) {
            BRepFilletAPI_MakeChamfer op(copy.Shape());
            op.Add(size, target);
            op.Build(progress->Start());
            if (!op.IsDone())
                return 2;
            body->shape = op.Shape();
            forward(*body, *base, op, &copy);
        } else {
            BRepFilletAPI_MakeFillet op(copy.Shape());
            op.Add(size, target);
            op.Build(progress->Start());
            if (!op.IsDone())
                return 2;
            body->shape = op.Shape();
            forward(*body, *base, op, &copy);
        }
        retain_edges(*body);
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
        GProp_GProps volume;
        BRepGProp::VolumeProperties(base->shape, volume);
        *out = {volume.Mass(), size_t(faces.Size()), size_t(edges.Size()), size_t(solids.Size()),
                0};
        std::vector<std::array<double, 3>> holes;
        for (int i = 1; i <= faces.Size(); ++i) {
            auto face = TopoDS::Face(faces(i));
            BRepAdaptor_Surface s(face);
            if (s.GetType() != GeomAbs_Cylinder || face.Orientation() != TopAbs_REVERSED)
                continue;
            const auto cylinder = s.Cylinder();
            if (std::abs(cylinder.Axis().Direction().Z()) < 1 - 1e-12 ||
                s.LastUParameter() - s.FirstUParameter() < 2 * std::numbers::pi - 1e-8)
                continue;
            holes.push_back({cylinder.Location().X(), cylinder.Location().Y(), cylinder.Radius()});
        }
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
        auto body = std::make_unique<OpusShape>(*base);
        body->support.reset();
        body->localized = false;
        body->shape = split.Shape();
        forward(*body, *base, split);
        retain_edges(*body);
        *out = body.release();
        return 0;
    });
}

int opus_ports(const OpusShape *base, OpusBytes *out) {
    if (!base || !out)
        return 1;
    *out = {};
    return guarded([&] {
        NCollection_IndexedMap<TopoDS_Shape, TopTools_ShapeMapHasher> index;
        TopExp::MapShapes(base->shape, index);
        const char *names[] = {"face", "front_bottom", "front_top", "rear_top"};
        std::ostringstream s;
        s.imbue(std::locale::classic());
        s << std::setprecision(17) << "{";
        for (size_t i = 0; i < base->refs.size(); ++i) {
            if (i)
                s << ",";
            s << '"' << names[i] << "\":{\"indices\":[";
            bool first = true;
            for (const auto &ref : base->refs[i]) {
                if (!first)
                    s << ',';
                first = false;
                s << '[' << index.FindIndex(ref) << ',' << int(ref.Orientation()) << ']';
            }
            s << "],\"witness\":[";
            first = true;
            for (const auto &ref : base->refs[i]) {
                GProp_GProps p;
                if (ref.ShapeType() == TopAbs_FACE)
                    BRepGProp::SurfaceProperties(ref, p);
                else
                    BRepGProp::LinearProperties(ref, p);
                auto c = p.CentreOfMass();
                if (!first)
                    s << ',';
                first = false;
                s << '[' << int(ref.ShapeType()) << ',' << p.Mass() << ',' << c.X() << ',' << c.Y()
                  << ',' << c.Z() << ']';
            }
            s << "],\"history\":[";
            first = true;
            for (const auto &h : base->history[i]) {
                if (!first)
                    s << ',';
                first = false;
                auto members = [&](const OpusShape::Members &list) {
                    s << '[';
                    for (size_t j = 0; j < list.size(); ++j) {
                        if (j)
                            s << ',';
                        s << '[' << list[j][0] << ',' << list[j][1] << ']';
                    }
                    s << ']';
                };
                s << "{\"deleted\":" << (h.deleted ? "true" : "false")
                  << ",\"retained\":" << (h.retained ? "true" : "false");
                s << ",\"modified\":";
                members(h.modified);
                s << ",\"generated\":";
                members(h.generated);
                s << '}';
            }
            s << "]}";
        }
        s << "}";
        auto data = s.str();
        bytes(data.data(), data.size(), out);
        return 0;
    });
}
