// Section-major ruled solid. The input columns already specify the rails.
// Construct the common edges once, without reordering or fitting the profiles.
#include <Geom2d_BSplineCurve.hxx>
#include <Geom_BezierSurface.hxx>
#include <TopoDS_Wire.hxx>

namespace {
struct LoftSection {
    std::vector<TopoDS_Vertex> vertices;
    std::vector<TopoDS_Edge> edges;
    TopoDS_Face face;

    bool read(const double (*points)[3], size_t n) {
        const double tol = Precision::Confusion();
        double twice_area = 0;
        for (size_t i = 0; i < n; ++i) {
            const auto &a = points[i], &b = points[(i + 1) % n];
            if (!path_coordinate(a[0]) || !path_coordinate(a[1]) || !path_coordinate(a[2]) ||
                a[2] != points[0][2] || std::hypot(b[0] - a[0], b[1] - a[1]) <= tol)
                return false;
            twice_area += (a[0] - points[0][0]) * (b[1] - points[0][1]) -
                          (a[1] - points[0][1]) * (b[0] - points[0][0]);
            vertices.push_back(BRepBuilderAPI_MakeVertex(gp_Pnt(a[0], a[1], a[2])).Vertex());
        }
        if (!(twice_area > tol * tol))
            return false;
        BRep_Builder builder;
        TopoDS_Wire wire;
        builder.MakeWire(wire);
        for (size_t i = 0; i < n; ++i) {
            edges.push_back(BRepBuilderAPI_MakeEdge(vertices[i], vertices[(i + 1) % n]).Edge());
            builder.Add(wire, edges.back());
        }
        wire.Closed(true);
        const gp_Pln plane(gp_Pnt(0, 0, points[0][2]), gp_Dir(0, 0, 1));
        face = BRepBuilderAPI_MakeFace(plane, wire).Face();
        return BRepCheck_Analyzer(face).IsValid();
    }

    gp_Pnt point(size_t i) const { return BRep_Tool::Pnt(vertices[i]); }
};

// An edge shared with another face has its own 3D parameter range. Map that
// range to one side of the unit UV square, with exactly the same parameter.
void loft_boundary(const TopoDS_Face &face, const TopoDS_Edge &edge, gp_Pnt2d a, gp_Pnt2d b) {
    NCollection_Array1<gp_Pnt2d> points(1, 2);
    points(1) = a;
    points(2) = b;
    NCollection_Array1<int> mult(1, 2);
    mult(1) = mult(2) = 2;
    NCollection_Array1<double> knots(1, 2);
    BRep_Tool::Range(edge, knots(1), knots(2));
    BRep_Builder builder;
    builder.UpdateEdge(edge, new Geom2d_BSplineCurve(points, knots, mult, 1), face,
                       Precision::Confusion());
    builder.Range(edge, face, knots(1), knots(2));
}

bool loft_span(const LoftSection &first, const LoftSection &low, const LoftSection &high,
               SectionHistory &record) {
    const size_t n = first.edges.size();
    std::vector<TopoDS_Edge> rails;
    for (size_t i = 0; i < n; ++i) {
        rails.push_back(BRepBuilderAPI_MakeEdge(low.vertices[i], high.vertices[i]).Edge());
        const auto origin = record.source.FindIndex(first.vertices[i]) - 1;
        record.generated.at(origin).Append(rails.back());
        record.last.at(origin) = high.vertices[i];
    }
    for (size_t i = 0; i < n; ++i) {
        const auto j = (i + 1) % n;
        const auto a = low.point(i), b = low.point(j), c = high.point(i), d = high.point(j);
        const gp_Vec bottom(a, b), top(c, d), delta = top - bottom;
        // The intermediate edge is bottom + t * delta. Check its shortest
        // length on the whole interval: opposite ends can collapse between caps.
        if (delta.SquareMagnitude() > 0) {
            const double t = std::clamp(-bottom.Dot(delta) / delta.SquareMagnitude(), 0., 1.);
            if ((bottom + delta * t).Magnitude() <= Precision::Confusion())
                return false;
        }
        TopoDS_Wire wire;
        auto &builder = record.builder;
        builder.MakeWire(wire);
        builder.Add(wire, low.edges[i]);
        builder.Add(wire, rails[j]);
        builder.Add(wire, high.edges[i].Reversed());
        builder.Add(wire, rails[i].Reversed());
        wire.Closed(true);
        TopoDS_Face face;
        if (bottom.Crossed(top).SquareMagnitude() == 0) {
            const gp_Pln plane(a, gp_Dir(bottom.Crossed(gp_Vec(a, c))));
            face = BRepBuilderAPI_MakeFace(plane, wire).Face();
        } else {
            // A bilinear patch gives exact straight generators for skew edges.
            NCollection_Array2<gp_Pnt> corners(1, 2, 1, 2);
            corners(1, 1) = a;
            corners(2, 1) = b;
            corners(1, 2) = c;
            corners(2, 2) = d;
            builder.MakeFace(face, new Geom_BezierSurface(corners), Precision::Confusion());
            loft_boundary(face, low.edges[i], {0, 0}, {1, 0});
            loft_boundary(face, high.edges[i], {0, 1}, {1, 1});
            loft_boundary(face, rails[i], {0, 0}, {0, 1});
            loft_boundary(face, rails[j], {1, 0}, {1, 1});
            builder.Add(face, wire);
        }
        builder.Add(record.shell, face);
        const auto origin = record.source.FindIndex(first.edges[i]) - 1;
        record.generated.at(origin).Append(face);
        record.last.at(origin) = high.edges[i];
    }
    return true;
}
} // namespace

int opus_loft(const double (*xyz)[3], size_t count, size_t n, OpusShape **out) {
    if (!out)
        return 1;
    *out = nullptr;
    if (!xyz || count < 2 || count > 32 || n < 3 || n > 256)
        return 1;
    return guarded([&] {
        std::vector<LoftSection> sections(count);
        for (size_t i = 0; i < count; ++i) {
            if (cancel.poll && cancel.poll(cancel.context))
                return 2;
            if ((i && xyz[i * n][2] - xyz[(i - 1) * n][2] <= Precision::Confusion()) ||
                !sections[i].read(xyz + i * n, n))
                return 1;
        }
        const auto &first = sections.front();
        SectionHistory record(first.face);
        record.builder.Add(record.shell, first.face.Reversed());
        for (size_t i = 1; i < count; ++i) {
            if (cancel.poll && cancel.poll(cancel.context))
                return 2;
            if (!loft_span(first, sections[i - 1], sections[i], record))
                return 1;
        }
        record.last.front() = sections.back().face;
        record.builder.Add(record.shell, sections.back().face);
        auto body = std::make_unique<OpusShape>();
        if (!record.finish(*body, first.edges) || !BRepCheck_Analyzer(body->shape).IsValid())
            return 1;
        // Distinct ruled faces can intersect although the sections and the
        // shared-edge shell are valid. Check the completed solid before transfer.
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
        GProp_GProps volume;
        BRepGProp::VolumeProperties(body->shape, volume);
        if (!std::isfinite(volume.Mass()) || volume.Mass() <= 0)
            return 1;
        *out = body.release();
        return 0;
    });
}
