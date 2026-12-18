// Included from part.cpp. Draft changes existing supports but cannot introduce
// new topology or select tangential neighbours on the designer's behalf.
#include <BRepAdaptor_Curve.hxx>
#include <BRepOffsetAPI_DraftAngle.hxx>

namespace {
constexpr double draft_angular = 1e-10;

bool draft_cancelled() { return cancel.poll && cancel.poll(cancel.context); }

// The same surface can bound a solid from either side. Use the actual face
// occurrence, including the handedness of the plane's parametrisation.
bool draft_plane(const TopoDS_Shape &s, gp_Pln &plane) {
    if (s.ShapeType() != TopAbs_FACE || s.Orientation() > TopAbs_REVERSED)
        return false;
    const BRepAdaptor_Surface support(TopoDS::Face(s));
    if (support.GetType() != GeomAbs_Plane)
        return false;
    const auto p = support.Plane();
    auto normal = p.XAxis().Direction().Crossed(p.YAxis().Direction());
    if (s.Orientation() == TopAbs_REVERSED)
        normal.Reverse();
    plane = gp_Pln(p.Location(), normal);
    return true;
}

bool draft_anchor(const TopoDS_Shape &reference, const gp_Dir &d, gp_Pln &anchor,
                  ShapeIndex &edges) {
    if (reference.ShapeType() == TopAbs_EDGE) {
        const BRepAdaptor_Curve line(TopoDS::Edge(reference));
        if (line.GetType() != GeomAbs_Line ||
            std::abs(line.Line().Direction().Dot(d)) > draft_angular)
            return false;
        anchor = gp_Pln(line.Line().Location(), d);
        edges.Add(reference);
        return true;
    }
    gp_Pln face;
    if (!draft_plane(reference, face) ||
        gp_Vec(face.Axis().Direction()).Crossed(gp_Vec(d)).Magnitude() > draft_angular)
        return false;
    anchor = gp_Pln(face.Location(), d);
    TopExp::MapShapes(reference, TopAbs_EDGE, edges);
    return true;
}

// The API's Generated() calls a tilted face a generation, and Modified() omits
// edge images. Only ModifiedShape() exposes the authoritative one-to-one
// mapping. Report the tilted wall itself as a modification of its named source.
bool draft_history(OpusShape &dest, const OpusShape &src, BRepBuilderAPI_Copy &copy,
                   BRepOffsetAPI_DraftAngle &op, const std::vector<bool> &chosen,
                   const gp_Pln &anchor, const TopoDS_Shape &reference, double theta) {
    ShapeIndex fixed_vertices;
    TopExp::MapShapes(reference, TopAbs_VERTEX, fixed_vertices);
    bool ok = true;
    write_topology(dest, src.members.size(), [&](auto &output) {
        std::vector<bool> seen(dest.members.size(), false);
        output.words.push_back(0);
        output.words.push_back(src.members.size());
        for (size_t i = 0; i < src.members.size(); ++i) {
            const auto &s = src.members[i];
            const auto old = copy.ModifiedShape(s);
            const auto image = op.ModifiedShape(old);
            const auto j = output.index.find(image);
            if (!j || seen[j - 1] || dest.members[j - 1].ShapeType() != s.ShapeType()) {
                ok = false;
                return;
            }
            seen[j - 1] = true;
            const auto &mapped = dest.members[j - 1];
            if (fixed_vertices.Contains(s) &&
                BRep_Tool::Pnt(TopoDS::Vertex(s)).Distance(BRep_Tool::Pnt(TopoDS::Vertex(mapped))) >
                    Precision::Confusion()) {
                ok = false;
                return;
            }
            if (s.ShapeType() == TopAbs_FACE) {
                gp_Pln plane, final;
                const bool flat = draft_plane(s, plane);
                if (flat != draft_plane(mapped, final) || (chosen[i] && !flat)) {
                    ok = false;
                    return;
                }
                if (flat) {
                    const auto n = gp_Vec(plane.Axis().Direction());
                    const auto d = gp_Vec(anchor.Axis().Direction());
                    const auto delta = gp_Vec(plane.Location(), anchor.Location()).Dot(d);
                    const auto fixed = plane.Location().Translated(d * delta);
                    const auto expected = chosen[i] ? n * std::cos(theta) + d * std::sin(theta) : n;
                    if ((expected - gp_Vec(final.Axis().Direction())).Magnitude() > draft_angular ||
                        final.Distance(chosen[i] ? fixed : plane.Location()) >
                            Precision::Confusion()) {
                        ok = false;
                        return;
                    }
                }
            }
            const Member id{j, size_t(mapped.Orientation())};
            const bool retained = old.IsSame(mapped);
            output.words.push_back(0);
            output.append(retained ? id : Member{});
            output.words.push_back(retained ? 0 : 1);
            if (!retained)
                output.append(id);
            output.words.push_back(0);
        }
        ok = ok && seen.size() == src.members.size();
    });
    return ok;
}
} // namespace

int opus_draft(const OpusShape *base, const size_t (*faces)[2], size_t count,
               const size_t neutral[2], const double pull[3], double degrees, OpusShape **out) {
    if (!out)
        return 1;
    *out = nullptr;
    // OCCT 8.0.1 DraftAngle::Add silently ignores angles up to 1e-4 radians.
    const double theta = degrees * std::numbers::pi / 180;
    if (!base || !faces || !count || count > 256 || !neutral || !neutral[0] ||
        neutral[0] > base->members.size() || neutral[1] > TopAbs_REVERSED || !pull ||
        !std::isfinite(pull[0]) || !std::isfinite(pull[1]) || !std::isfinite(pull[2]) ||
        !std::isfinite(degrees) || std::abs(degrees) >= 90 || std::abs(theta) <= 1e-4)
        return 1;
    const auto scale = std::max({std::abs(pull[0]), std::abs(pull[1]), std::abs(pull[2])});
    if (scale == 0)
        return 1;
    return guarded([&] {
        if (draft_cancelled())
            return 2;
        const gp_Dir d(pull[0] / scale, pull[1] / scale, pull[2] / scale);
        gp_Pln anchor;
        ShapeIndex edges;
        const auto &reference = base->members[neutral[0] - 1];
        if (only_solid(base->shape).IsNull() || !draft_anchor(reference, d, anchor, edges))
            return 1;

        std::vector<bool> chosen(base->members.size(), false);
        for (size_t k = 0; k < count; ++k) {
            const auto j = faces[k][0];
            if (!j || j > chosen.size() || j == neutral[0] || chosen[j - 1] ||
                faces[k][1] > TopAbs_REVERSED)
                return 1;
            const auto &face = base->members[j - 1];
            gp_Pln wall;
            if (!draft_plane(face, wall) ||
                std::abs(wall.Axis().Direction().Dot(d)) > draft_angular)
                return 1;
            TopExp_Explorer it(face, TopAbs_EDGE);
            for (; it.More(); it.Next())
                if (edges.Contains(it.Current()) &&
                    BRepAdaptor_Curve(TopoDS::Edge(it.Current())).GetType() == GeomAbs_Line)
                    break;
            if (!it.More())
                return 1;
            chosen[j - 1] = true;
        }

        BRepBuilderAPI_Copy copy(base->shape);
        if (!BRepCheck_Analyzer(copy.Shape()).IsValid())
            return 1;
        BRepOffsetAPI_DraftAngle op(copy.Shape());
        occ::handle<Progress> progress = new Progress();
        try {
            // Deterministic order, independent of click order.
            ShapeIndex requested;
            for (size_t i = 0; i < chosen.size(); ++i) {
                if (!chosen[i])
                    continue;
                if (draft_cancelled())
                    return 2;
                const auto wall = TopoDS::Face(copy.ModifiedShape(base->members[i]));
                requested.Add(wall);
                op.Add(wall, d, theta, anchor);
                if (!op.AddDone())
                    return 1;
            }
            // OCCT may propagate to tangent faces, even on a single Add().
            const auto &affected = op.ModifiedFaces();
            if (size_t(affected.Extent()) != count)
                return 1;
            for (const auto &wall : affected)
                if (!requested.Contains(wall))
                    return 1;
            op.Build(progress->Start());
        } catch (const Standard_Failure &) {
            return draft_cancelled() ? 2 : 1;
        }
        if (draft_cancelled())
            return 2;
        if (!op.IsDone())
            return 1;
        auto body = std::make_unique<OpusShape>();
        body->shape = op.Shape();
        if (only_solid(body->shape).IsNull() || !BRepCheck_Analyzer(body->shape).IsValid() ||
            !draft_history(*body, *base, copy, op, chosen, anchor, reference, theta))
            return 1;
        for (TopExp_Explorer it(body->shape, TopAbs_SHELL); it.More(); it.Next())
            if (!BRep_Tool::IsClosed(it.Current()))
                return 1;
        GProp_GProps volume;
        BRepGProp::VolumeProperties(body->shape, volume);
        if (!std::isfinite(volume.Mass()) || volume.Mass() <= 0)
            return 1;
        BOPAlgo_ArgumentAnalyzer check;
        check.SetShape1(body->shape);
        check.SetRunParallel(false);
        check.SelfInterMode() = true;
        check.StopOnFirstFaulty() = true;
        check.Perform(progress->Start());
        if (draft_cancelled())
            return 2;
        if (check.HasErrors() || check.HasFaulty())
            return 1;
        *out = body.release();
        return 0;
    });
}
