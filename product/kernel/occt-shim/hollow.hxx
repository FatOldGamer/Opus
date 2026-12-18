// Included from part.cpp. Hollowing is always performed on a deep copy.
#include <BRepOffsetAPI_MakeThickSolid.hxx>

namespace {
bool shell_cancelled() { return cancel.poll && cancel.poll(cancel.context); }

// A boolean may wrap one solid in a compound. Never discard other children.
TopoDS_Shape only_solid(TopoDS_Shape s) {
    while (!s.IsNull() && s.ShapeType() == TopAbs_COMPOUND && s.NbChildren() == 1) {
        TopoDS_Iterator it(s);
        s = it.Value();
    }
    return !s.IsNull() && s.ShapeType() == TopAbs_SOLID ? s : TopoDS_Shape();
}

// OCCT reports an opening's new rim as Modified. It cannot inherit the old
// face name. Generated faces belong to a separate namespace, not to the skin.
// In outward builds OCCT reverses the shell, so both faces must get their
// orientation from the final solid, not from the unassembled history lists.
bool shell_history(OpusShape &dest, const OpusShape &base, const std::vector<bool> &opened,
                   BRepBuilderAPI_Copy &copy, BRepOffsetAPI_MakeThickSolid &op) {
    bool ok = true;
    write_topology(dest, base.members.size(), [&](auto &output) {
        auto actual = [&](const TopoDS_Shape &s) -> Member {
            const size_t index = output.index.find(s);
            return index ? Member{index, size_t(dest.members.at(index - 1).Orientation())}
                         : Member{};
        };
        output.words.push_back(0);
        output.words.push_back(base.members.size());
        for (size_t i = 0; i < base.members.size(); ++i) {
            const auto &source = base.members[i];
            const auto old = copy.ModifiedShape(source);
            const auto retained = actual(old);
            std::vector<Member> images;
            if (source.ShapeType() == TopAbs_FACE) {
                if (opened[i]) {
                    if (retained[0]) {
                        ok = false;
                        return;
                    }
                } else {
                    for (const auto &image : op.Generated(old)) {
                        if (image.ShapeType() != TopAbs_FACE)
                            continue;
                        const auto m = actual(image);
                        if (m[0] && m[0] != retained[0])
                            images.push_back(m);
                    }
                    // A vanished or collapsed wall must not publish as a
                    // successful shell, even if OCCT returned a valid solid.
                    if (!retained[0] || images.empty()) {
                        ok = false;
                        return;
                    }
                    std::sort(images.begin(), images.end());
                    images.erase(std::unique(images.begin(), images.end()), images.end());
                }
            }
            output.words.push_back(retained[0] == 0);
            output.append(retained);
            output.words.push_back(0);
            output.words.push_back(images.size());
            for (const auto &member : images)
                output.append(member);
        }
    });
    return ok;
}
} // namespace

int opus_shell(const OpusShape *base, const size_t (*openings)[2], size_t count, double thickness,
               int outward, OpusShape **out) {
    if (!out)
        return 1;
    *out = nullptr;
    if (!base || !openings || !count || count > 256 || !std::isfinite(thickness) ||
        thickness <= Precision::Confusion() || (outward != 0 && outward != 1))
        return 1;
    return guarded([&] {
        if (shell_cancelled())
            return 2;
        std::vector<bool> opened(base->members.size(), false);
        for (size_t i = 0; i < count; ++i) {
            const size_t index = openings[i][0];
            if (!index || index > base->members.size() || openings[i][1] > TopAbs_REVERSED ||
                base->members[index - 1].ShapeType() != TopAbs_FACE || opened[index - 1])
                return 1;
            opened[index - 1] = true;
        }
        const auto faces =
            std::count_if(base->members.begin(), base->members.end(),
                          [](const auto &s) { return s.ShapeType() == TopAbs_FACE; });
        if (count >= size_t(faces) || only_solid(base->shape).IsNull())
            return 1;
        BRepBuilderAPI_Copy copy(base->shape);
        const auto solid = only_solid(copy.Shape());
        if (solid.IsNull() || !BRepCheck_Analyzer(solid).IsValid())
            return 1;
        NCollection_List<TopoDS_Shape> closing;
        // The face set is unordered, so always traverse it in source order.
        for (size_t i = 0; i < opened.size(); ++i)
            if (opened[i])
                closing.Append(copy.ModifiedShape(base->members[i]));
        GProp_GProps before;
        BRepGProp::VolumeProperties(solid, before);
        if (!std::isfinite(before.Mass()) || before.Mass() <= 0)
            return 1;

        occ::handle<Progress> progress = new Progress();
        BRepOffsetAPI_MakeThickSolid op;
        try {
            op.MakeThickSolidByJoin(solid, closing, outward ? thickness : -thickness,
                                    Precision::Confusion(), BRepOffset_Skin, false, false,
                                    GeomAbs_Intersection, false, progress->Start());
        } catch (const Standard_Failure &) {
            return shell_cancelled() ? 2 : 1;
        }
        if (shell_cancelled())
            return 2;
        if (!op.IsDone())
            return 1;
        auto body = std::make_unique<OpusShape>();
        body->shape = only_solid(op.Shape());
        if (body->shape.IsNull() || !body->shape.NbChildren() ||
            !BRepCheck_Analyzer(body->shape).IsValid())
            return 1;
        for (TopExp_Explorer it(body->shape, TopAbs_SHELL); it.More(); it.Next())
            if (!BRep_Tool::IsClosed(it.Current()))
                return 1;
        GProp_GProps volume;
        BRepGProp::VolumeProperties(body->shape, volume);
        if (!std::isfinite(volume.Mass()) || volume.Mass() <= 0 ||
            (!outward && volume.Mass() >= before.Mass()))
            return 1;
        if (shell_cancelled())
            return 2;
        BOPAlgo_ArgumentAnalyzer check;
        check.SetShape1(body->shape);
        check.SetRunParallel(false);
        check.SelfInterMode() = true;
        check.StopOnFirstFaulty() = true;
        check.Perform(progress->Start());
        if (shell_cancelled())
            return 2;
        if (check.HasErrors() || check.HasFaulty() ||
            !shell_history(*body, *base, opened, copy, op))
            return 1;
        *out = body.release();
        return 0;
    });
}
