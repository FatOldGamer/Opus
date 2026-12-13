// Private geometry helpers for part.cpp. No cached TopoDS object is edited.
namespace {
// TopTools_ShapeSet serializes vertices without their locations, with precision 15.
// A different token proves inequality. Matching tokens do NOT prove equivalence.
bool different_geometry(const TopoDS_Shape &a, const TopoDS_Shape &b) {
    if (a.IsPartner(b))
        return false;
    if (a.ShapeType() != b.ShapeType() || a.NbChildren() != b.NbChildren())
        return true;
    if (a.ShapeType() == TopAbs_VERTEX) {
        auto point = [](const TopoDS_Shape &s) {
            return BRep_Tool::Pnt(TopoDS::Vertex(s.Located(TopLoc_Location())));
        };
        auto token = [](double x) {
            std::ostringstream stream;
            stream.imbue(std::locale::classic());
            stream << std::setprecision(15) << x;
            if (!stream)
                throw std::bad_alloc();
            return stream.str();
        };
        const auto p = point(a), q = point(b);
        for (int i = 1; i <= 3; ++i)
            if (p.Coord(i) != q.Coord(i) && token(p.Coord(i)) != token(q.Coord(i)))
                return true;
        return false;
    }
    TopoDS_Iterator x(a, false, false), y(b, false, false);
    for (; x.More(); x.Next(), y.Next())
        if (different_geometry(x.Value(), y.Value()))
            return true;
    return false;
}

// Only the intersection of the interior half planes is certified. This is
// deliberately conservative for concave profiles. Near a boundary use full BOP.
constexpr double margin = 1.e-4;
bool interior(const OpusShape &base, OpusPoint c, double radius) {
    if (!(radius > margin && base.stock_height > margin))
        return false;
    const auto &p = base.support->profile;
    for (size_t i = 0; i < p.size(); ++i) {
        auto a = p[i], b = p[(i + 1) % p.size()];
        double dx = b.x - a.x, dy = b.y - a.y;
        double d = (dx * (c.y - a.y) - dy * (c.x - a.x)) / std::hypot(dx, dy);
        if (!std::isfinite(d) || !(d > radius + margin))
            return false;
    }
    return true;
}

using Shapes = std::vector<TopoDS_Shape>;
Shapes children(const TopoDS_Shape &s) {
    Shapes list;
    list.reserve(s.NbChildren());
    for (TopoDS_Iterator it(s.Oriented(TopAbs_FORWARD)); it.More(); it.Next())
        list.push_back(it.Value());
    return list;
}
TopoDS_Shape replace_children(const TopoDS_Shape &src, const Shapes &parts) {
    auto dst = src.EmptyCopied().Oriented(TopAbs_FORWARD);
    BRep_Builder builder;
    for (const auto &member : parts)
        builder.Add(dst, member);
    dst.Closed(src.Closed());
    dst.Convex(src.Convex());
    dst.Infinite(src.Infinite());
    dst.Orientable(src.Orientable());
    dst.Modified(src.Modified());
    dst.Checked(src.Checked());
    return dst.Oriented(src.Orientation());
}
struct Boundary {
    TopoDS_Shape compound, solid, shell;
    Shapes faces;
    bool read(const TopoDS_Shape &s) {
        compound = s;
        if (s.ShapeType() != TopAbs_COMPOUND || s.NbChildren() != 1)
            return false;
        solid = children(s).front();
        if (solid.ShapeType() != TopAbs_SOLID || solid.NbChildren() != 1)
            return false;
        shell = children(solid).front();
        if (shell.ShapeType() != TopAbs_SHELL)
            return false;
        faces = children(shell);
        return true;
    }
    TopoDS_Shape rebuild() const {
        return replace_children(compound,
                                {replace_children(solid, {replace_children(shell, faces)})});
    }
};

// Join by shared edges, never by order alone. Each cap's inner wire must
// actually bound the wall we are about to carry over from the old result.
bool bounds_wall(const TopoDS_Shape &loop, const TopoDS_Shape &wall) {
    if (loop.ShapeType() != TopAbs_WIRE || loop.NbChildren() != 1 ||
        wall.ShapeType() != TopAbs_FACE || wall.NbChildren() != 1)
        return false;
    TopoDS_Iterator edge(loop), wire(wall);
    for (TopoDS_Iterator it(wire.Value()); it.More(); it.Next())
        if (edge.Value().IsSame(it.Value()))
            return true;
    return false;
}

// Reuse OCCT's own 2D BVH ordering (BOPAlgo_BuilderFace::PerformAreas).
// Reject even bounding-box contact. Use surface-local UV, not a world-space sort.
bool merge_trims(const TopoDS_Shape &prior, TopoDS_Shape &fresh, std::vector<int> &order,
                 const Shapes &faces, size_t fixed, const TopoDS_Shape &wall) {
    const auto &a = TopoDS::Face(prior);
    const auto &b = TopoDS::Face(fresh);
    TopLoc_Location la, lb;
    if (BRep_Tool::Surface(a, la) != BRep_Tool::Surface(b, lb) || la != lb ||
        BRep_Tool::Tolerance(a) > margin / 10 || BRep_Tool::Tolerance(b) > margin / 10)
        return false;
    auto wires = children(a);
    auto added = children(b);
    if (added.size() != 2 || wires.size() < 2)
        return false;
    wires.push_back(added[1]);
    BOPTools_Box2dTree tree;
    int count = int(wires.size()) - 1;
    tree.SetSize(count);
    Bnd_Box2d query;
    for (int i = 1; i <= count; ++i) {
        if (!bounds_wall(wires[i], i == count ? wall : faces.at(fixed + i - 1)))
            return false;
        Bnd_Box2d box;
        BRepTools::AddUVBounds(b, TopoDS::Wire(wires[i]), box);
        if (box.IsVoid() || box.IsOpenXmin() || box.IsOpenXmax() || box.IsOpenYmin() ||
            box.IsOpenYmax())
            return false;
        tree.Add(i, Bnd_Tools::Bnd2BVH(box));
        if (i == count)
            query = box;
    }
    tree.Build();
    BOPTools_Box2dTreeSelector selector;
    selector.SetBVHSet(&tree);
    query.Enlarge(margin);
    selector.SetBox(Bnd_Tools::Bnd2BVH(query));
    selector.Select();
    if (selector.Indices().Extent() != 1 || selector.Indices().First() != count)
        return false;
    selector.Clear();
    Bnd_Box2d bounds;
    BRepTools::AddUVBounds(b, TopoDS::Wire(added.front()), bounds);
    selector.SetBox(Bnd_Tools::Bnd2BVH(bounds));
    selector.Select();
    if (selector.Indices().Extent() != count)
        return false;
    Shapes result = {added.front()};
    for (int i : selector.Indices()) {
        result.push_back(wires[i]);
        order.push_back(i - 1);
    }
    fresh = replace_children(fresh, result);
    return true;
}

// Remap the actual OCCT history of the local boolean onto the evolving support.
// The named edges must retain their identities. The sole named cap must have
// exactly one successor, and no generated/deleted members are inferred.
struct Remap {
    BRepAlgoAPI_Cut &op;
    TopoDS_Shape parent, source, trimmed, merged;
    NCollection_List<TopoDS_Shape> mapped;
    const TopoDS_Shape &input(const TopoDS_Shape &s) const { return s.IsSame(parent) ? source : s; }
    const NCollection_List<TopoDS_Shape> &Modified(const TopoDS_Shape &s) {
        if (!s.IsSame(parent))
            return op.Modified(s);
        mapped.Clear();
        for (const auto &mod : op.Modified(source)) {
            if (!mod.IsSame(trimmed))
                throw Standard_Failure("unexpected local modification");
            mapped.Append(merged.Oriented(mod.Orientation()));
        }
        return mapped;
    }
    const NCollection_List<TopoDS_Shape> &Generated(const TopoDS_Shape &s) {
        return op.Generated(input(s));
    }
    bool IsDeleted(const TopoDS_Shape &s) { return op.IsDeleted(input(s)); }
};

std::unique_ptr<OpusShape> isolated_cut(const OpusShape &base,
                                        const NCollection_List<TopoDS_Shape> &tools) try {
    if (base.refs[0].size() != 1)
        return {};
    auto &stock = *base.support;
    NCollection_List<TopoDS_Shape> args;
    args.Append(replace_children(stock.solid, children(stock.solid)));
    BRepAlgoAPI_Cut cut;
    cut.SetArguments(args);
    cut.SetTools(tools);
    occ::handle<Progress> progress = new Progress();
    cut.SetNonDestructive(true);
    cut.SetRunParallel(false);
    cut.Build(progress->Start());
    if (!cut.IsDone() || cut.HasErrors())
        return {};
    Boundary prior, fresh;
    if (!prior.read(base.shape) || !fresh.read(cut.Shape()))
        return {};
    const size_t sides = stock.profile.size(), fixed = sides + 2;
    if (fresh.faces.size() != fixed + 1 || prior.faces.size() <= fixed)
        return {};
    const auto &top = base.refs[0][0];
    const auto &mods = cut.Modified(stock.top);
    if (mods.Extent() != 1)
        return {};
    auto trimmed = mods.First();
    if (cut.IsDeleted(stock.top))
        return {};
    TopoDS_Shape merged;
    std::vector<int> order;
    int caps = 0;
    for (size_t i = 0; i < fixed; ++i) {
        const auto &a = prior.faces[i];
        auto &b = fresh.faces[i];
        if (a.IsEqual(b))
            continue;
        if (a.Orientation() != b.Orientation() ||
            a.NbChildren() != prior.faces.size() - fixed + 1 || a.IsSame(top) != b.IsSame(trimmed))
            return {};
        std::vector<int> indices;
        if (!merge_trims(a, b, indices, prior.faces, fixed, fresh.faces.back()))
            return {};
        if (a.IsSame(top))
            merged = b;
        if (caps == 0)
            order = std::move(indices);
        else if (order != indices)
            return {};
        ++caps;
    }
    if (caps != 2 || merged.IsNull())
        return {};
    for (size_t i = 1; i < base.refs.size(); ++i)
        for (const auto &s : base.refs[i])
            if (cut.IsDeleted(s) || !cut.Modified(s).IsEmpty() || !cut.Generated(s).IsEmpty())
                return {};
    auto wall = fresh.faces.back();
    fresh.faces.resize(fixed);
    for (int idx : order)
        fresh.faces.push_back(fixed + idx == prior.faces.size() ? wall
                                                                : prior.faces.at(fixed + idx));
    auto out = std::make_unique<OpusShape>();
    out->shape = fresh.rebuild();
    out->stock_height = base.stock_height;
    out->support = base.support;
    out->localized = true;
    Remap history{cut, top, stock.top, trimmed, merged, {}};
    forward(*out, base, history);
    for (const auto &change : out->history[0])
        for (const auto &member : change.generated)
            if (!member[0])
                return {};
    retain_edges(*out);
    return out;
} catch (const Standard_Failure &) {
    // An unsupported topology is not an edit failure. Retry on the actual parent.
    return {};
}
} // namespace

int opus_distinct(const OpusShape *a, const OpusShape *b) {
    try {
        return a && b && different_geometry(a->shape, b->shape);
    } catch (...) {
        return 0;
    }
}
int opus_localized_cut(const OpusShape *s) { return s && s->localized; }
