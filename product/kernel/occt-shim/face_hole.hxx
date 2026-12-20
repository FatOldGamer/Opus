// Included from part.cpp. One isolated cut for all centres. Only the history
// of the corresponding tool can name its bore. Never match by radius or position.
#include <BRepAlgoAPI_Common.hxx>
#include <GeomAPI_ProjectPointOnSurf.hxx>
#include <IntCurvesFace_ShapeIntersector.hxx>
#include <gp_Lin.hxx>

namespace {
namespace bore {
using Record = std::array<double, 10>;

bool stopped() { return cancel.poll && cancel.poll(cancel.context); }

// The default quadrature can under-integrate spline trims at a curved entry.
double volume(const TopoDS_Shape &s) {
    GProp_GProps properties;
    BRepGProp::VolumeProperties(s, properties, 1e-11);
    return properties.Mass();
}

struct Tool {
    TopoDS_Shape wall, cap, exit;
    Record info{};
};

// Evaluate derivatives in world coordinates. The face occurrence in the solid
// determines the sign, including on a reflected or reversed parametrisation.
bool cutter(const TopoDS_Face &face, IntCurvesFace_ShapeIntersector &ray, const gp_Pnt &requested,
            double radius, double depth, bool through, double span,
            NCollection_List<TopoDS_Shape> &tools, Tool &tool) {
    const auto tol = Precision::Confusion();
    if (face.Orientation() > TopAbs_REVERSED)
        return false;
    const auto surface = BRep_Tool::Surface(face);
    if (surface.IsNull() || !surface->IsCNu(1) || !surface->IsCNv(1))
        return false;
    GeomAPI_ProjectPointOnSurf projection(requested, surface);
    if (!projection.IsDone() || !projection.NbPoints() || projection.LowerDistance() > tol)
        return false;
    double u, v;
    projection.LowerDistanceParameters(u, v);
    gp_Pnt p;
    gp_Vec du, dv;
    surface->D1(u, v, p, du, dv);
    if (p.Distance(requested) > tol ||
        du.Crossed(dv).Magnitude() <= Precision::Angular() * du.Magnitude() * dv.Magnitude())
        return false;
    gp_Dir inward(du.Crossed(dv));
    // At a periodic seam several parameter pairs may refer to this point.
    // Accept them only if they imply the same local drilling direction.
    for (int i = 1; i <= projection.NbPoints(); ++i) {
        if (projection.Distance(i) > tol)
            continue;
        gp_Pnt other;
        projection.Parameters(i, u, v);
        surface->D1(u, v, other, du, dv);
        if (!gp_Dir(du.Crossed(dv)).IsEqual(inward, Precision::Angular()))
            return false;
    }
    if (face.Orientation() == TopAbs_FORWARD)
        inward.Reverse();

    // Require a single interval of material along this ray. An entry on the
    // infinite carrier, a different trim, an edge or a second skin is unsafe.
    ray.Perform(gp_Lin(p, inward), -span, span);
    if (!ray.IsDone() || ray.NbPnt() != 2 || !ray.Face(1).IsSame(face) ||
        std::abs(ray.WParameter(1)) > tol || ray.WParameter(2) <= tol ||
        ray.Transition(1) != IntCurveSurface_In || ray.Transition(2) != IntCurveSurface_Out ||
        (!through && depth >= ray.WParameter(2) - tol))
        return false;

    const gp_Vec axis(inward);
    const gp_Pnt end = through ? ray.Pnt(2) : p.Translated(axis * depth);
    const gp_Ax2 frame(p.Translated(-axis * span), inward);
    BRepPrimAPI_MakeCylinder make(frame, radius, through ? 2 * span : span + depth);
    tools.Append(make.Shape());
    tool.wall = make.Cylinder().LateralFace();
    tool.cap = make.Cylinder().TopFace();
    tool.exit = ray.Face(2);
    auto &r = tool.info;
    p.Coord(r[0], r[1], r[2]);
    inward.Coord(r[3], r[4], r[5]);
    end.Coord(r[6], r[7], r[8]);
    return true;
}

// OCC's modified faces can carry a tool's orientation, so take the final
// orientation from the actual result. Reject split or missing images.
TopoDS_Shape image(BRepAlgoAPI_BooleanOperation &op, const ShapeIndex &faces,
                   const TopoDS_Shape &source) {
    auto index = faces.FindIndex(source);
    for (const auto &changed : op.Modified(source)) {
        const auto i = faces.FindIndex(changed);
        if (i && index && index != i)
            return {};
        if (i)
            index = i;
    }
    return index ? faces(index) : TopoDS_Shape();
}

// Every non-seam boundary of the cylindrical wall must join an intended
// support or the complete bottom. This excludes broken rims, cross holes
// and bores intersecting another existing cavity.
bool boundaries(const TopoDS_Shape &wall, const TopoDS_Shape &entry,
                const TopoDS_Shape &end) {
    const BRepAdaptor_Surface cylinder(TopoDS::Face(wall));
    if (cylinder.GetType() != GeomAbs_Cylinder ||
        cylinder.LastUParameter() - cylinder.FirstUParameter() <
            2 * std::numbers::pi - Precision::Angular())
        return false;
    ShapeIndex permitted;
    TopExp::MapShapes(entry, TopAbs_EDGE, permitted);
    TopExp::MapShapes(end, TopAbs_EDGE, permitted);
    size_t rims = 0;
    for (TopExp_Explorer it(wall, TopAbs_EDGE); it.More(); it.Next()) {
        const auto &edge = TopoDS::Edge(it.Current());
        if (BRep_Tool::IsClosed(edge, TopoDS::Face(wall)))
            continue;
        if (!permitted.Contains(edge))
            return false;
        ++rims;
    }
    return rims >= 2;
}

struct Pair {
    TopoDS_Shape wall, floor;
};

bool history(OpusShape &dest, const OpusShape &base, BRepBuilderAPI_Copy &copy,
             const TopoDS_Shape &support, const std::vector<Tool> &tools,
             BRepAlgoAPI_Cut &op, bool through) {
    ShapeIndex faces, named;
    TopExp::MapShapes(dest.shape, TopAbs_FACE, faces);
    const auto entry = image(op, faces, support);
    if (entry.IsNull())
        return false;
    std::vector<Pair> pairs;
    for (const auto &tool : tools) {
        const auto wall = image(op, faces, tool.wall);
        const auto end = image(op, faces, through ? tool.exit : tool.cap);
        if (wall.IsNull() || end.IsNull() || named.Contains(wall) ||
            (!through && (named.Contains(end) || !end.IsSame(tool.cap))) ||
            !boundaries(wall, entry, end))
            return false;
        named.Add(wall);
        if (!through)
            named.Add(end);
        pairs.push_back({wall, through ? TopoDS_Shape() : end});
    }

    std::vector<TopoDS_Shape> sources;
    sources.reserve(base.members.size());
    for (const auto &s : base.members)
        sources.push_back(copy.ModifiedShape(s).Oriented(s.Orientation()));
    write_topology(dest, base.members.size(), [&](auto &output) {
        output.words.push_back(1 + pairs.size());
        output.append({});
        output.append({});
        for (const auto &pair : pairs) {
            output.append(output.id(pair.wall));
            output.append(output.id(pair.floor));
        }
        for (const auto &pair : pairs) {
            output.words.push_back(1);
            output.append(output.id(pair.wall));
        }
        output.history(sources, op);
    });
    return true;
}

// Reuse the same intersections for a second selection: just the material
// inside the cutters. One solid and one tool history per connected chip.
// This also excludes intersecting tools and disconnected cuts.
bool chips(OpusShape &dest, const NCollection_List<TopoDS_Shape> &args,
           const NCollection_List<TopoDS_Shape> &tools, std::vector<Tool> &jobs,
           BRepAlgoAPI_Cut &cut, const occ::handle<Progress> &progress) {
    if (!cut.DSFiller())
        return false;
    BRepAlgoAPI_Common common(*cut.DSFiller());
    common.SetArguments(args);
    common.SetTools(tools);
    common.SetNonDestructive(true);
    common.SetRunParallel(false);
    common.Build(progress->Start());
    if (!common.IsDone() || common.HasErrors() || stopped())
        return false;
    ShapeIndex pieces, faces, used;
    TopExp::MapShapes(common.Shape(), TopAbs_SOLID, pieces);
    TopExp::MapShapes(common.Shape(), TopAbs_FACE, faces);
    if (size_t(pieces.Size()) != jobs.size())
        return false;
    std::vector<size_t> owner(faces.Size() + 1);
    for (size_t i = 1; i <= pieces.Size(); ++i)
        for (TopExp_Explorer it(pieces(i), TopAbs_FACE); it.More(); it.Next())
            owner.at(faces.FindIndex(it.Current())) = i;
    for (auto &job : jobs) {
        const auto wall = image(common, faces, job.wall);
        if (stopped() || wall.IsNull())
            return false;
        const auto i = owner.at(faces.FindIndex(wall));
        if (!i || used.Contains(pieces(i)))
            return false;
        used.Add(pieces(i));
        const double removed = volume(pieces(i));
        if (!std::isfinite(removed) || removed <= 0)
            return false;
        job.info[9] = removed;
        dest.bores.push_back(job.info);
    }
    return true;
}
} // namespace bore
} // namespace

int opus_bore_info(const OpusShape *body, size_t count, double (*out)[10]) {
    if (!body || !count || body->bores.size() != count || !out)
        return 1;
    for (size_t i = 0; i < count; ++i)
        std::copy_n(body->bores[i].data(), 10, out[i]);
    return 0;
}

int opus_face_hole(const OpusShape *base, const size_t support[2], const double (*centres)[3],
                   size_t count, double diameter, double depth, int through, OpusShape **out) {
    if (!out)
        return 1;
    *out = nullptr;
    if (!base || !support || !support[0] || support[0] > base->members.size() ||
        support[1] > TopAbs_REVERSED || !centres || !count || count > 256 ||
        !std::isfinite(diameter) || diameter <= 2 * Precision::Confusion() ||
        (through != 0 && through != 1) || !std::isfinite(depth) ||
        (through ? depth != 0 : depth <= Precision::Confusion()))
        return 1;
    return guarded([&] {
        if (bore::stopped())
            return 2;
        const auto &selected = base->members[support[0] - 1];
        if (selected.ShapeType() != TopAbs_FACE || only_solid(base->shape).IsNull())
            return 1;
        BRepBuilderAPI_Copy copy(base->shape);
        // Copy maps TShapes, not their occurrence in the assembled solid.
        const auto face =
            TopoDS::Face(copy.ModifiedShape(selected).Oriented(selected.Orientation()));
        Bnd_Box bounds;
        BRepBndLib::Add(copy.Shape(), bounds, false);
        if (bounds.IsVoid() || bounds.IsOpen())
            return 1;
        const double span = std::sqrt(bounds.SquareExtent()) + 1;
        if (!std::isfinite(span))
            return 1;
        IntCurvesFace_ShapeIntersector ray;
        ray.Load(copy.Shape(), Precision::Confusion());

        std::vector<bore::Tool> jobs(count);
        NCollection_List<TopoDS_Shape> args, tools;
        args.Append(copy.Shape());
        occ::handle<Progress> progress = new Progress();
        auto body = std::make_unique<OpusShape>();
        try {
            for (size_t i = 0; i < count; ++i) {
                if (bore::stopped())
                    return 2;
                const auto p = centres[i];
                if (!std::isfinite(p[0]) || !std::isfinite(p[1]) || !std::isfinite(p[2]) ||
                    !bore::cutter(face, ray, gp_Pnt(p[0], p[1], p[2]), diameter / 2, depth,
                                  through != 0, span, tools, jobs[i]))
                    return 1;
            }
            BRepAlgoAPI_Cut cut;
            cut.SetArguments(args);
            cut.SetTools(tools);
            cut.SetNonDestructive(true);
            cut.SetRunParallel(false);
            cut.Build(progress->Start());
            if (bore::stopped())
                return 2;
            if (!cut.IsDone() || cut.HasErrors())
                return 1;
            body->shape = cut.Shape();
            if (only_solid(body->shape).IsNull() || !BRepCheck_Analyzer(body->shape).IsValid() ||
                !bore::history(*body, *base, copy, face, jobs, cut, through != 0) ||
                !bore::chips(*body, args, tools, jobs, cut, progress))
                return bore::stopped() ? 2 : 1;
        } catch (const Standard_Failure &) {
            return bore::stopped() ? 2 : 1;
        }
        if (bore::stopped())
            return 2;
        *out = body.release();
        return 0;
    });
}
