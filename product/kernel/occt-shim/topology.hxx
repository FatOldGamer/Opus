// Included by part.cpp. Emit raw operation data while the OCCT operator is alive.
// Every identifier is local to one shape. TopExp includes all descendants and
// the root, and ignores orientation when determining an index.
namespace {
using ShapeIndex = NCollection_IndexedMap<TopoDS_Shape, TopTools_ShapeMapHasher>;
using Member = std::array<size_t, 2>;

std::vector<TopoDS_Shape> in_order(const ShapeIndex &index) {
    std::vector<TopoDS_Shape> members;
    members.reserve(index.Size());
    for (size_t i = 1; i <= index.Size(); ++i)
        members.push_back(index(i));
    return members;
}

// Native-word layout consumed by occt-sys: kinds, pairs of sweep endpoints,
// generated surfaces per input segment and per-input operation history.
// OCCT may reuse its list storage between Modified and Generated calls.
struct Topology {
    ShapeIndex index;
    std::vector<size_t> &words;
    explicit Topology(OpusShape &dest) : words(dest.topology) {
        TopExp::MapShapes(dest.shape, index);
        dest.members = in_order(index);
        words.push_back(dest.members.size());
        for (const auto &part : dest.members)
            words.push_back(size_t(part.ShapeType()));
    }
    Member id(const TopoDS_Shape &part) const {
        if (part.IsNull())
            return {};
        const int i = index.FindIndex(part);
        return i ? Member{size_t(i), size_t(part.Orientation())} : Member{};
    }
    void append(Member m) {
        words.push_back(m[0]);
        words.push_back(m[1]);
    }
    void list(const NCollection_List<TopoDS_Shape> &parts) {
        std::vector<Member> items;
        items.reserve(parts.Extent());
        for (const auto &part : parts) {
            const auto m = id(part);
            if (m[0])
                items.push_back(m);
        }
        std::sort(items.begin(), items.end());
        words.push_back(items.size());
        for (auto m : items)
            append(m);
    }
    template <class Op>
    void history(const std::vector<TopoDS_Shape> &inputs, Op &op,
                 BRepBuilderAPI_Copy *copy = nullptr) {
        words.reserve(words.size() + 1 + inputs.size() * 5);
        words.push_back(inputs.size());
        for (const auto &source : inputs) {
            const auto prior = copy ? copy->ModifiedShape(source) : source;
            words.push_back(size_t(op.IsDeleted(prior)));
            append(id(prior));
            list(op.Modified(prior));
            list(op.Generated(prior));
        }
    }
};

template <class Op>
void sweep_data(OpusShape &dest, Op &op, const TopoDS_Shape &profile,
                const std::vector<TopoDS_Edge> &edges) {
    dest.shape = op.Shape();
    Topology output(dest);
    output.words.push_back(1 + edges.size());
    output.append(output.id(op.FirstShape()));
    output.append(output.id(op.LastShape()));
    for (const auto &e : edges) {
        output.append(output.id(op.FirstShape(e)));
        output.append(output.id(op.LastShape(e)));
    }
    for (const auto &e : edges)
        output.list(op.Generated(e));
    ShapeIndex src;
    TopExp::MapShapes(profile, src);
    output.history(in_order(src), op);
}
template <class Op>
void history_data(OpusShape &dest, const OpusShape &src, Op &op,
                  BRepBuilderAPI_Copy *copy = nullptr) {
    Topology output(dest);
    output.words.push_back(0);
    output.history(src.members, op, copy);
}
} // namespace

int opus_topology(const OpusShape *body, OpusBytes *out) {
    if (!out)
        return 1;
    *out = {};
    if (!body || body->topology.empty())
        return 1;
    return guarded([&] {
        bytes(body->topology.data(), body->topology.size() * sizeof(size_t), out);
        return 0;
    });
}

int opus_witness(const OpusShape *body, size_t index, size_t orientation, double out[5]) {
    if (!body || !index || index > body->members.size() || orientation > TopAbs_EXTERNAL || !out)
        return 1;
    return guarded([&] {
        const auto shape = body->members[index - 1].Oriented(TopAbs_Orientation(orientation));
        GProp_GProps properties;
        if (shape.ShapeType() == TopAbs_FACE)
            BRepGProp::SurfaceProperties(shape, properties);
        else if (shape.ShapeType() == TopAbs_EDGE)
            BRepGProp::LinearProperties(shape, properties);
        else
            return 1;
        const auto center = properties.CentreOfMass();
        out[0] = double(shape.ShapeType());
        out[1] = properties.Mass();
        out[2] = center.X();
        out[3] = center.Y();
        out[4] = center.Z();
        return 0;
    });
}
