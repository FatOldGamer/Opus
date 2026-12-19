// Included from part.cpp. The offset operator never touches the published input.
#include <BRepOffsetAPI_MakeOffsetShape.hxx>
#include <BRep_CurveOn2Surfaces.hxx>
#include <BRep_TEdge.hxx>
#include <gp_Cylinder.hxx>
#include <gp_Sphere.hxx>
#include <map>

namespace {
bool offset_cancelled() { return cancel.poll && cancel.poll(cancel.context); }

bool analytic_radius(const TopoDS_Shape &face, double out[4]) {
    if (face.ShapeType() != TopAbs_FACE || face.Orientation() > TopAbs_REVERSED)
        return false;
    const BRepAdaptor_Surface surface(TopoDS::Face(face));
    bool direct;
    if (surface.GetType() == GeomAbs_Cylinder) {
        const auto cylinder = surface.Cylinder();
        direct = cylinder.Position().Direct();
        out[0] = cylinder.Radius();
        cylinder.Axis().Direction().Coord(out[1], out[2], out[3]);
    } else if (surface.GetType() == GeomAbs_Sphere) {
        const auto sphere = surface.Sphere();
        direct = sphere.Position().Direct();
        out[0] = sphere.Radius();
        out[1] = out[2] = out[3] = 0;
    } else {
        return false;
    }
    if (!std::isfinite(out[0]) || out[0] <= 0)
        return false;
    if (direct != (face.Orientation() == TopAbs_FORWARD))
        out[0] = -out[0];
    return true;
}

// A crossed pair of walls can still bound a valid solid. Check the oriented
// displacement of each plane, and reject radii that collapse or reverse.
bool offset_support(const TopoDS_Shape &source, const TopoDS_Shape &dest, double distance) {
    gp_Pln before, after;
    if (draft_plane(source, before)) {
        if (!draft_plane(dest, after))
            return false;
        const gp_Vec n(before.Axis().Direction());
        return (n - gp_Vec(after.Axis().Direction())).Magnitude() <= Precision::Angular() &&
               after.Distance(before.Location().Translated(n * distance)) <= Precision::Confusion();
    }
    double old[4], current[4];
    if (!analytic_radius(source, old))
        return true;
    return analytic_radius(dest, current) && std::signbit(old[0]) == std::signbit(current[0]) &&
           std::abs(old[0] + distance - current[0]) <= Precision::Confusion();
}

// Check the actual rolling radius and centre for a corner or a straight edge.
// A curved edge can instead generate a torus or a general pipe surface.
bool offset_transition(const TopoDS_Shape &source, const TopoDS_Shape &dest, double distance) {
    const BRepAdaptor_Surface surface(TopoDS::Face(dest));
    double values[4];
    if (source.ShapeType() == TopAbs_VERTEX) {
        if (surface.GetType() != GeomAbs_Sphere ||
            surface.Sphere().Location().Distance(BRep_Tool::Pnt(TopoDS::Vertex(source))) >
                Precision::Confusion())
            return false;
    } else {
        const BRepAdaptor_Curve curve(TopoDS::Edge(source));
        if (curve.GetType() != GeomAbs_Line)
            return true;
        if (surface.GetType() != GeomAbs_Cylinder)
            return false;
        const auto axis = surface.Cylinder().Axis();
        if (!curve.Line().Direction().IsParallel(axis.Direction(), Precision::Angular()) ||
            curve.Line().Distance(axis.Location()) > Precision::Confusion())
            return false;
    }
    return analytic_radius(dest, values) &&
           std::abs(values[0] - distance) <= Precision::Confusion();
}

// Shell traversal in the offset builder can depend on pointer hashes. Freeze
// the face order before indexing, measurement, serialization or worker replay.
// Keep every original face (including its trims, orientation and location).
bool order_offset(TopoDS_Shape &solid, const OpusShape &base, BRepBuilderAPI_Copy &copy,
                  BRepOffsetAPI_MakeOffsetShape &op) {
    if (solid.IsNull())
        return false;
    ShapeIndex rank;
    for (const auto &s : base.members) {
        const auto kind = s.ShapeType();
        if (kind != TopAbs_FACE && kind != TopAbs_EDGE && kind != TopAbs_VERTEX)
            continue;
        for (const auto &part : op.Generated(copy.ModifiedShape(s)))
            if (part.ShapeType() == TopAbs_FACE)
                rank.Add(part);
    }
    // The regularity of two surfaces is symmetric, but BRepTools writes
    // both handles in insertion order. Use the same source ranks for the
    // surface/location pairs. Only touch the new result on the private copy.
    std::map<const Geom_Surface *, size_t> supports;
    for (size_t i = 1; i <= rank.Size(); ++i) {
        TopLoc_Location loc;
        supports.emplace(BRep_Tool::Surface(TopoDS::Face(rank(i)), loc).get(), i);
    }
    ShapeIndex edges;
    TopExp::MapShapes(solid, TopAbs_EDGE, edges);
    for (const auto &edge : edges) {
        const auto data = occ::down_cast<BRep_TEdge>(edge.TShape());
        if (data.IsNull())
            return false;
        for (auto &curve : data->ChangeCurves()) {
            const auto pair = occ::down_cast<BRep_CurveOn2Surfaces>(curve);
            if (pair.IsNull())
                continue;
            const auto first = supports.find(pair->Surface().get());
            const auto second = supports.find(pair->Surface2().get());
            if (first == supports.end() || second == supports.end())
                return false;
            if (first->second > second->second)
                curve =
                    new BRep_CurveOn2Surfaces(pair->Surface2(), pair->Surface(), pair->Location2(),
                                              pair->Location(), pair->Continuity());
        }
    }
    BRep_Builder builder;
    std::map<size_t, TopoDS_Shape> shells;
    for (TopoDS_Iterator it(solid); it.More(); it.Next()) {
        const auto &skin = it.Value();
        if (skin.ShapeType() != TopAbs_SHELL)
            return false;
        std::map<size_t, TopoDS_Shape> faces;
        for (TopoDS_Iterator face(skin); face.More(); face.Next()) {
            const auto key = rank.FindIndex(face.Value());
            if (!key || !faces.emplace(key, face.Value()).second)
                return false;
        }
        if (faces.empty())
            return false;
        auto ordered = skin.EmptyCopied();
        for (const auto &entry : faces)
            builder.Add(ordered, entry.second);
        ordered.Closed(skin.Closed());
        if (!shells.emplace(faces.begin()->first, ordered).second)
            return false;
    }
    auto result = solid.EmptyCopied();
    for (const auto &entry : shells)
        builder.Add(result, entry.second);
    result.Closed(solid.Closed());
    solid = result;
    return true;
}

using Neighbours = std::array<size_t, 2>;

// Use the two incident faces as an unordered key. A seam uses the same face
// twice. Never break ties by enumeration order or nearest point.
template <class Find> std::vector<Neighbours> offset_incidence(const OpusShape &body, Find index) {
    std::vector<Neighbours> adjacent(body.members.size() + 1);
    for (size_t i = 0; i < body.members.size(); ++i) {
        const auto &face = body.members[i];
        if (face.ShapeType() != TopAbs_FACE)
            continue;
        for (TopExp_Explorer it(face, TopAbs_EDGE); it.More(); it.Next()) {
            auto &pair = adjacent.at(index(it.Current()));
            if (pair[1])
                return {};
            pair[pair[0] ? 1 : 0] = i + 1;
        }
    }
    return adjacent;
}

bool offset_history(OpusShape &dest, const OpusShape &src, BRepBuilderAPI_Copy &copy,
                    BRepOffsetAPI_MakeOffsetShape &op, double distance, bool rounded) {
    ShapeIndex prior;
    for (const auto &s : src.members)
        prior.Add(s);
    const auto source = offset_incidence(src, [&](const auto &s) { return prior.FindIndex(s); });
    if (source.empty())
        return false;
    bool ok = false;
    write_topology(dest, src.members.size(), [&](auto &output) {
        ok = false;
        const auto result =
            offset_incidence(dest, [&](const auto &s) { return output.index.find(s); });
        if (result.empty())
            return;
        std::map<Neighbours, std::vector<size_t>> edges;
        for (size_t i = 1; i < result.size(); ++i)
            if (result[i][1])
                edges[result[i]].push_back(i);
        std::vector<size_t> images(src.members.size() + 1);
        std::vector<bool> used(dest.members.size() + 1, false);
        // OCCT calls both a displaced wall and a transition Generated. Only
        // the former is a continuation of its named source.
        for (size_t i = 1; i < images.size(); ++i) {
            const auto &s = src.members[i - 1];
            const auto kind = s.ShapeType();
            if (kind != TopAbs_FACE && kind != TopAbs_EDGE && kind != TopAbs_VERTEX)
                continue;
            for (const auto &part : op.Generated(copy.ModifiedShape(s))) {
                if (part.ShapeType() != TopAbs_FACE)
                    continue;
                const auto j = output.index.find(part);
                if (!j || images[i] || used[j])
                    return;
                if (kind == TopAbs_FACE) {
                    if (!offset_support(s, dest.members[j - 1], distance))
                        return;
                } else if (!rounded || !offset_transition(s, dest.members[j - 1], distance)) {
                    return;
                }
                images[i] = j;
                used[j] = true;
            }
            if (kind == TopAbs_FACE && !images[i])
                return;
        }
        for (size_t i = 1; i < used.size(); ++i)
            if (!used[i] && dest.members[i - 1].ShapeType() == TopAbs_FACE)
                return;
        for (size_t i = 1; i < images.size(); ++i) {
            const auto &s = src.members[i - 1];
            if (s.ShapeType() != TopAbs_EDGE || BRep_Tool::Degenerated(TopoDS::Edge(s)))
                continue;
            const auto [a, b] = source[i];
            if (!a || !b)
                return;
            auto pair = [&](size_t left, size_t right) {
                return Neighbours{std::min(left, right), std::max(left, right)};
            };
            if (images[i]) {
                // Both tangent edges are new. Neither inherits this edge.
                if (!edges.contains(pair(images[a], images[i])) ||
                    !edges.contains(pair(images[b], images[i])))
                    return;
                continue;
            }
            const auto it = edges.find(pair(images[a], images[b]));
            if (it == edges.end() || it->second.size() != 1 || used[it->second.front()])
                return;
            images[i] = it->second.front();
            used[images[i]] = true;
        }
        output.words.push_back(0);
        output.words.push_back(src.members.size());
        for (size_t i = 1; i < images.size(); ++i) {
            const auto j = images[i];
            const auto &s = src.members[i - 1];
            const bool modified = j && s.ShapeType() == dest.members[j - 1].ShapeType();
            const auto id = j ? Member{j, size_t(dest.members[j - 1].Orientation())} : Member{};
            output.words.push_back(!modified);
            output.append(Member{});
            output.words.push_back(modified);
            if (modified)
                output.append(id);
            output.words.push_back(j && !modified);
            if (j && !modified)
                output.append(id);
        }
        ok = true;
    });
    return ok;
}
} // namespace

int opus_curvature(const OpusShape *body, size_t index, size_t orientation, double out[4]) {
    if (!body || !index || index > body->members.size() || orientation > TopAbs_REVERSED || !out)
        return 1;
    // The occurrence in the body, not the query orientation, defines the sign.
    return guarded([&] { return analytic_radius(body->members[index - 1], out) ? 0 : 1; });
}

int opus_offset(const OpusShape *base, double distance, int rounded, OpusShape **out) {
    if (!out)
        return 1;
    *out = nullptr;
    if (!base || !std::isfinite(distance) || std::abs(distance) <= Precision::Confusion() ||
        (rounded != 0 && rounded != 1))
        return 1;
    return guarded([&] {
        if (offset_cancelled())
            return 2;
        if (only_solid(base->shape).IsNull())
            return 1;
        BRepBuilderAPI_Copy copy(base->shape);
        const auto solid = only_solid(copy.Shape());
        if (solid.IsNull() || !BRepCheck_Analyzer(solid).IsValid())
            return 1;
        GProp_GProps before;
        BRepGProp::VolumeProperties(solid, before);
        if (!std::isfinite(before.Mass()) || before.Mass() <= 0)
            return 1;
        occ::handle<Progress> progress = new Progress();
        BRepOffsetAPI_MakeOffsetShape op;
        try {
            op.PerformByJoin(solid, distance, Precision::Confusion(), BRepOffset_Skin, false, false,
                             rounded ? GeomAbs_Arc : GeomAbs_Intersection, false,
                             progress->Start());
        } catch (const Standard_Failure &) {
            return offset_cancelled() ? 2 : 1;
        }
        if (offset_cancelled())
            return 2;
        if (!op.IsDone())
            return 1;
        auto body = std::make_unique<OpusShape>();
        body->shape = only_solid(op.Shape());
        if (!order_offset(body->shape, *base, copy, op) || !body->shape.NbChildren() ||
            !BRepCheck_Analyzer(body->shape).IsValid())
            return 1;
        for (TopExp_Explorer it(body->shape, TopAbs_SHELL); it.More(); it.Next())
            if (!BRep_Tool::IsClosed(it.Current()))
                return 1;
        GProp_GProps after;
        BRepGProp::VolumeProperties(body->shape, after);
        if (!std::isfinite(after.Mass()) || after.Mass() <= 0 ||
            (distance > 0 ? after.Mass() <= before.Mass() : after.Mass() >= before.Mass()))
            return 1;
        if (offset_cancelled())
            return 2;
        BOPAlgo_ArgumentAnalyzer check;
        check.SetShape1(body->shape);
        check.SetRunParallel(false);
        check.SelfInterMode() = true;
        check.StopOnFirstFaulty() = true;
        check.Perform(progress->Start());
        if (offset_cancelled())
            return 2;
        if (check.HasErrors() || check.HasFaulty() ||
            !offset_history(*body, *base, copy, op, distance, rounded != 0))
            return 1;
        if (offset_cancelled())
            return 2;
        *out = body.release();
        return 0;
    });
}
