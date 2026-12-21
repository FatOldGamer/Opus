// Included by part.cpp. Emit raw operation data while the OCCT operator is alive.
// Every identifier is local to one shape. TopExp includes all descendants and
// the root, and ignores orientation when determining an index.
#include <bit>
#include <stdexcept>
#include <type_traits>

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

// The output already owns a first-occurrence vector. Use it as the key store
// instead of building a second, node-allocated map and copying every shape.
// The hash is only a probe hint. IsSame (TShape AND location) decides equality.
struct MemberIndex {
    std::vector<TopoDS_Shape> &members;
    std::vector<size_t> slots;
    size_t locate(const TopoDS_Shape &s) const {
        const auto mask = slots.size() - 1;
        size_t pos = TopTools_ShapeMapHasher{}(s)&mask;
        while (slots[pos] && !s.IsSame(members[slots[pos] - 1]))
            pos = (pos + 1) & mask;
        return pos;
    }
    size_t find(const TopoDS_Shape &s) const { return slots[locate(s)]; }
    void visit(const TopoDS_Shape &s) {
        if (members.size() * 2 >= slots.size()) {
            slots.assign(slots.size() * 2, 0);
            for (size_t i = 0; i < members.size(); ++i)
                slots[locate(members[i])] = i + 1;
        }
        auto &slot = slots[locate(s)];
        // Same positioned subtree, possibly a different orientation. All of
        // its descendants already have indices, and the first orientation wins.
        if (slot)
            return;
        members.push_back(s);
        slot = members.size();
        if (s.NbChildren())
            for (TopoDS_Iterator it(s); it.More(); it.Next())
                visit(it.Value());
    }
    MemberIndex(OpusShape &dest, size_t hint)
        : members(dest.members), slots(std::bit_ceil(2 * hint), 0) {
        members.reserve(hint);
        visit(dest.shape);
    }
};

#ifdef OPUS_CHECK_DELTA
// Verification builds run the original map and every original history query.
// A difference must leave the guarded operation with an error, even in release.
struct OriginalIndex {
    ShapeIndex index;
    OriginalIndex(OpusShape &dest, size_t) {
        TopExp::MapShapes(dest.shape, index);
        dest.members = in_order(index);
    }
    size_t find(const TopoDS_Shape &s) const { return size_t(index.FindIndex(s)); }
};
#endif

// Native-word layout consumed by occt-sys: kinds, pairs of sweep endpoints,
// generated surfaces per input segment and per-input operation history.
// OCCT may reuse its list storage between Modified and Generated calls.
template <class Index> struct Topology {
    Index index;
    std::vector<size_t> &words;
    explicit Topology(OpusShape &dest, size_t prior)
        : index(dest, prior + 32), words(dest.topology) {
        words.reserve(dest.members.size() + 5 * prior + 32);
        words.push_back(dest.members.size());
        for (const auto &part : dest.members)
            words.push_back(size_t(part.ShapeType()));
    }
    Member id(const TopoDS_Shape &part) const {
        if (part.IsNull())
            return {};
        const size_t i = index.find(part);
        return i ? Member{i, size_t(part.Orientation())} : Member{};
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
        words.push_back(inputs.size());
        for (const auto &source : inputs) {
            if constexpr (std::is_same_v<Index, MemberIndex> &&
                          requires { op.no_history(source); }) {
                if (!copy && op.no_history(source)) {
                    words.push_back(0);
                    append(id(source));
                    words.push_back(0);
                    words.push_back(0);
                    continue;
                }
            }
            const auto prior = copy ? copy->ModifiedShape(source) : source;
            words.push_back(size_t(op.IsDeleted(prior)));
            append(id(prior));
            list(op.Modified(prior));
            list(op.Generated(prior));
        }
    }
};

template <class Emit> void write_topology(OpusShape &dest, size_t prior, Emit emit) {
    Topology<MemberIndex> output(dest, prior);
    emit(output);
#ifdef OPUS_CHECK_DELTA
    OpusShape old;
    old.shape = dest.shape;
    Topology<OriginalIndex> reference(old, prior);
    emit(reference);
    if (dest.topology != old.topology || dest.members != old.members)
        throw std::logic_error("inconsistent operation history or member order");
#endif
}

template <class Op>
void sweep_data(OpusShape &dest, Op &op, const TopoDS_Shape &profile,
                const std::vector<TopoDS_Edge> &edges) {
    dest.shape = op.Shape();
    ShapeIndex src;
    TopExp::MapShapes(profile, src);
    write_topology(dest, src.Size(), [&](auto &output) {
        output.words.push_back(1 + edges.size());
        output.append(output.id(op.FirstShape()));
        output.append(output.id(op.LastShape()));
        for (const auto &e : edges) {
            output.append(output.id(op.FirstShape(e)));
            output.append(output.id(op.LastShape(e)));
        }
        for (const auto &e : edges)
            output.list(op.Generated(e));
        output.history(in_order(src), op);
    });
}
template <class Op>
void history_data(OpusShape &dest, const OpusShape &src, Op &op,
                  BRepBuilderAPI_Copy *copy = nullptr) {
    write_topology(dest, src.members.size(), [&](auto &output) {
        output.words.push_back(0);
        output.history(src.members, op, copy);
    });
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

int opus_edge_vertices(const OpusShape *body, const size_t (*edges)[2], size_t count,
                       size_t (*out)[2]) {
    if (!body || !edges || !count || !out ||
        count > std::numeric_limits<size_t>::max() / sizeof(*edges))
        return 1;
    return guarded([&] {
        // Rebuild the inverse map only for this batch, in the body's own TopExp order.
        // IsSame distinguishes coincident vertices and includes each occurrence's location.
        if (cancel.poll && cancel.poll(cancel.context))
            return 2;
        ShapeIndex index(body->members.size());
        for (const auto &member : body->members)
            index.Add(member);
        if (index.Size() != body->members.size())
            return 2;
        for (size_t i = 0; i < count; ++i) {
            if (cancel.poll && cancel.poll(cancel.context))
                return 2;
            const auto [id, orientation] = edges[i];
            if (!id || id > index.Size() || orientation > TopAbs_REVERSED ||
                index(id).ShapeType() != TopAbs_EDGE)
                return 1;
            const auto edge = index(id).Oriented(TopAbs_Orientation(orientation));
            TopoDS_Vertex first, last;
            TopExp::Vertices(TopoDS::Edge(edge), first, last, true);
            if (first.IsNull() || last.IsNull())
                return 2;
            out[i][0] = index.FindIndex(first);
            out[i][1] = index.FindIndex(last);
            if (!out[i][0] || !out[i][1])
                return 2;
        }
        return 0;
    });
}

int opus_witness(const OpusShape *body, size_t index, size_t orientation, double out[5]) {
    if (!body || !index || index > body->members.size() || orientation > TopAbs_EXTERNAL || !out)
        return 1;
    return guarded([&] {
        const auto shape = body->members[index - 1].Oriented(TopAbs_Orientation(orientation));
        if (shape.ShapeType() == TopAbs_VERTEX) {
            out[0] = double(TopAbs_VERTEX);
            out[1] = 0;
            BRep_Tool::Pnt(TopoDS::Vertex(shape)).Coord(out[2], out[3], out[4]);
            return 0;
        }
        GProp_GProps properties;
        if (shape.ShapeType() == TopAbs_FACE && !body->bores.empty())
            BRepGProp::SurfaceProperties(shape, properties, 1e-11);
        else if (shape.ShapeType() == TopAbs_FACE)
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
