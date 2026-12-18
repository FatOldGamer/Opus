// Exact transport along a planar G1 chain. Each line is a prism and each
// circular span a revolution. The preceding section itself starts the next
// span, so both walls share real edges, not matched tessellation vertices.
#include <BOPAlgo_ArgumentAnalyzer.hxx>
#include <TopoDS_Shell.hxx>
#include <TopoDS_Solid.hxx>

namespace {
constexpr double path_angle_tol = 1e-10;
bool path_coordinate(double x) {
    return std::isfinite(x) &&
           std::abs(x) * std::numeric_limits<double>::epsilon() <= Precision::Confusion();
}

struct Span {
    gp_Pnt a, b, center;
    gp_Vec before, after, normal;
    double angle = 0;

    bool read(const OpusPathSpan &raw) {
        const double tol = Precision::Confusion();
        if (raw.count != 2 && raw.count != 3)
            return false;
        for (size_t i = 0; i < raw.count; ++i)
            for (double c : raw.xyz[i])
                if (!path_coordinate(c))
                    return false;
        const auto point = [&](size_t i) {
            return gp_Pnt(raw.xyz[i][0], raw.xyz[i][1], raw.xyz[i][2]);
        };
        a = point(0);
        b = point(raw.count - 1);
        const gp_Vec end(a, b);
        if (end.Magnitude() <= tol)
            return false;
        if (raw.count == 2) {
            after = before = end.Normalized();
            return true;
        }
        const gp_Vec via(a, point(1));
        if (via.Magnitude() <= tol || point(1).Distance(b) <= tol)
            return false;
        // The ordered chord pair fixes which arc passes through point(1),
        // including the long arc. Solve for its centre in the chord plane.
        const auto cross = via.Crossed(end);
        if (cross.Magnitude() <= tol * std::max(via.Magnitude(), end.Magnitude()))
            return false;
        normal = cross.Normalized();
        const auto delta = (end.Crossed(cross) * via.SquareMagnitude() +
                            cross.Crossed(via) * end.SquareMagnitude()) /
                           (2 * cross.SquareMagnitude());
        if (!path_coordinate(delta.Magnitude()) || delta.Magnitude() <= tol)
            return false;
        center = a.Translated(delta);
        const gp_Vec u(center, a), v(center, b);
        angle = std::atan2(normal.Dot(u.Crossed(v)), u.Dot(v));
        if (angle < 0)
            angle += 2 * std::numbers::pi;
        if (angle <= path_angle_tol || angle >= 2 * std::numbers::pi - path_angle_tol)
            return false;
        before = normal.Crossed(u).Normalized();
        after = normal.Crossed(v).Normalized();
        return true;
    }
};

// Retain the operation-local indices of the initial polygon. Its carried
// edges and vertices can generate several elements on a multi-span path.
struct SectionHistory {
    ShapeIndex source;
    std::vector<TopoDS_Shape> last;
    std::vector<NCollection_List<TopoDS_Shape>> generated;
    NCollection_List<TopoDS_Shape> empty;
    BRep_Builder builder;
    TopoDS_Shell shell;
    explicit SectionHistory(const TopoDS_Face &face) {
        TopExp::MapShapes(face, source);
        last = in_order(source);
        generated.resize(last.size());
        builder.MakeShell(shell);
    }
    template <class Op> bool append(Op &op, bool first, bool final) {
        if (!op.IsDone() || op.Shape().IsNull() || !op.FirstShape().IsSame(last.front()))
            return false;
        const auto in = op.FirstShape(), out = op.LastShape();
        for (TopExp_Explorer it(op.Shape(), TopAbs_FACE); it.More(); it.Next()) {
            const auto &face = it.Current();
            if ((!first && face.IsSame(in)) || (!final && face.IsSame(out)))
                continue;
            builder.Add(shell, face);
        }
        last.front() = out;
        for (size_t j = 1; j < last.size(); ++j) {
            auto &s = last[j];
            if (s.ShapeType() != TopAbs_EDGE && s.ShapeType() != TopAbs_VERTEX)
                continue;
            const auto &made = op.Generated(s);
            if (made.Extent() != 1)
                return false;
            generated[j].Append(made.First());
            const auto next = op.LastShape(s);
            if (next.IsNull())
                return false;
            s = next;
        }
        return true;
    }
    bool IsDeleted(const TopoDS_Shape &) const { return false; }
    const auto &Modified(const TopoDS_Shape &) const { return empty; }
    const auto &Generated(const TopoDS_Shape &s) const {
        return generated.at(source.FindIndex(s) - 1);
    }
    bool finish(OpusShape &dest, const std::vector<TopoDS_Edge> &edges) {
        if (!BRep_Tool::IsClosed(shell))
            return false;
        shell.Closed(true);
        TopoDS_Solid solid;
        builder.MakeSolid(solid);
        builder.Add(solid, shell);
        dest.shape = solid;
        generated.front().Append(solid);
        // A generator can report the generating wire's orientation rather
        // than the occurrence's orientation on the outside of the solid.
        ShapeIndex faces;
        TopExp::MapShapes(solid, TopAbs_FACE, faces);
        auto orient = [&](TopoDS_Shape &face) {
            const auto idx = faces.FindIndex(face);
            if (!idx)
                return false;
            face = faces(idx);
            return true;
        };
        auto inputs = in_order(source);
        if (!orient(inputs.front()) || !orient(last.front()))
            return false;
        for (auto &row : generated)
            for (auto &s : row)
                if (s.ShapeType() == TopAbs_FACE && !orient(s))
                    return false;
        write_topology(dest, source.Size(), [&](auto &output) {
            output.words.push_back(1 + edges.size());
            output.append(output.id(inputs.front()));
            output.append(output.id(last.front()));
            for (const auto &e : edges) {
                output.append(output.id(e));
                output.append(output.id(last.at(source.FindIndex(e) - 1)));
            }
            for (const auto &e : edges)
                output.list(Generated(e));
            output.history(inputs, *this);
        });
        return true;
    }
};
} // namespace

int opus_path_sweep(const OpusPoint *p, size_t n, const OpusPathSpan *path, size_t spans,
                    const double axis[3], OpusShape **out) {
    if (!out)
        return 1;
    *out = nullptr;
    if (!p || n < 3 || n > 256 || !path || spans < 1 || spans > 32 || !axis)
        return 1;
    return guarded([&] {
        const double tol = Precision::Confusion();
        std::vector<Span> parts(spans);
        gp_Vec plane(0, 0, 0);
        for (size_t i = 0; i < spans; ++i) {
            auto &span = parts[i];
            if (!span.read(path[i]))
                return 1;
            if (i && (span.a.Distance(parts[i - 1].b) > 0 ||
                      (span.before - parts[i - 1].after).Magnitude() > path_angle_tol))
                return 1;
            if (span.angle && !plane.SquareMagnitude())
                plane = span.normal;
        }
        const auto &start = parts.front();
        if (start.a.Distance(parts.back().b) <= tol)
            return 1;
        for (const auto &span : parts)
            if ((span.angle && plane.Crossed(span.normal).Magnitude() > path_angle_tol) ||
                std::abs(plane.Dot(gp_Vec(start.a, span.b))) > tol ||
                std::abs(plane.Dot(span.before)) > path_angle_tol)
                return 1;
        double scale = 0;
        for (size_t j = 0; j < 3; ++j) {
            if (!std::isfinite(axis[j]))
                return 1;
            scale = std::max(scale, std::abs(axis[j]));
        }
        if (!scale)
            return 1;
        const gp_Vec raw(axis[0] / scale, axis[1] / scale, axis[2] / scale);
        if (std::abs(raw.Normalized().Dot(start.before)) > path_angle_tol)
            return 1;
        const gp_Vec v = start.before.Crossed(raw).Normalized(), u = v.Crossed(start.before);
        std::vector<TopoDS_Vertex> polygon;
        double area = 0;
        for (size_t i = 0; i < n; ++i) {
            const auto &a = p[i], &b = p[(i + 1) % n];
            if (!path_coordinate(a.x) || !path_coordinate(a.y) ||
                std::hypot(a.x - b.x, a.y - b.y) <= tol)
                return 1;
            area += (a.x - p[0].x) * (b.y - p[0].y) - (a.y - p[0].y) * (b.x - p[0].x);
            const auto point = start.a.Translated(u * a.x + v * a.y);
            if (!path_coordinate(point.X()) || !path_coordinate(point.Y()) ||
                !path_coordinate(point.Z()))
                return 1;
            polygon.push_back(BRepBuilderAPI_MakeVertex(point).Vertex());
        }
        if (!(area > tol * tol))
            return 1;
        BRepBuilderAPI_MakeWire wire;
        std::vector<TopoDS_Edge> edges;
        for (size_t i = 0; i < n; ++i) {
            edges.push_back(BRepBuilderAPI_MakeEdge(polygon[i], polygon[(i + 1) % n]).Edge());
            wire.Add(edges.back());
        }
        const auto face = BRepBuilderAPI_MakeFace(wire.Wire()).Face();
        if (!BRepCheck_Analyzer(face).IsValid())
            return 1;
        SectionHistory record(face);
        for (size_t i = 0; i < spans; ++i) {
            if (cancel.poll && cancel.poll(cancel.context))
                return 2;
            const auto &s = parts[i];
            if (s.angle) {
                // A section that touches or crosses its bend axis would fold.
                const auto radial = gp_Vec(s.center, s.a).Normalized();
                for (const auto &item : record.last)
                    if (item.ShapeType() == TopAbs_VERTEX &&
                        gp_Vec(s.center, BRep_Tool::Pnt(TopoDS::Vertex(item))).Dot(radial) <= tol)
                        return 1;
                BRepPrimAPI_MakeRevol op(record.last.front(), gp_Ax1(s.center, gp_Dir(s.normal)),
                                         s.angle);
                if (!record.append(op, i == 0, i + 1 == spans))
                    return 1;
            } else {
                BRepPrimAPI_MakePrism op(record.last.front(), gp_Vec(s.a, s.b));
                if (!record.append(op, i == 0, i + 1 == spans))
                    return 1;
            }
        }
        auto body = std::make_unique<OpusShape>();
        if (!record.finish(*body, edges) || !BRepCheck_Analyzer(body->shape).IsValid())
            return 1;
        // Local validity cannot exclude intersections with earlier spans.
        if (spans > 1) {
            BOPAlgo_ArgumentAnalyzer check;
            check.SetShape1(body->shape);
            check.SetRunParallel(false);
            check.SelfInterMode() = true;
            check.StopOnFirstFaulty() = true;
            occ::handle<Progress> progress = new Progress();
            check.Perform(progress->Start());
            if (cancel.poll && cancel.poll(cancel.context))
                return 2;
            if (check.HasErrors() || check.HasFaulty())
                return 1;
        }
        *out = body.release();
        return 0;
    });
}
