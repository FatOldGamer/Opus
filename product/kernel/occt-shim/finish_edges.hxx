// Included from part.cpp. The builder works on one private copy, with all
// selected fragments present at the same time (including shared corners).
#include <NCollection_IndexedDataMap.hxx>

namespace {
namespace finish_edges {
using Ancestors = NCollection_IndexedDataMap<TopoDS_Shape, NCollection_List<TopoDS_Shape>,
                                             TopTools_ShapeMapHasher>;
constexpr uint32_t no_edge = std::numeric_limits<uint32_t>::max();
bool stopped() { return cancel.poll && cancel.poll(cancel.context); }

struct Job {
    uint32_t slot;
    size_t source;
    std::array<size_t, 2> sides;
};

struct Section {
    gp_Lin line;
    std::array<gp_Pln, 2> planes;
    std::array<double, 2> offsets;

    bool planar(const ShapeIndex &prior, const Job &job, double first, double second) {
        const BRepAdaptor_Curve curve(TopoDS::Edge(prior(job.source)));
        if (curve.GetType() != GeomAbs_Line || !draft_plane(prior(job.sides[0]), planes[0]) ||
            !draft_plane(prior(job.sides[1]), planes[1]))
            return false;
        line = curve.Line();
        offsets = {first, second};
        if (!second) {
            // Radius times tan(half the angle between the two outward normals).
            const gp_Vec a(planes[0].Axis().Direction()), b(planes[1].Axis().Direction());
            const auto denominator = (a + b).Magnitude();
            offsets.fill(denominator <= Precision::Angular()
                             ? std::numeric_limits<double>::infinity()
                             : first * (a - b).Magnitude() / denominator);
        }
        return true;
    }

    // Conservative upper bound on the width of each support. This identifies
    // an impossible edge even if Build would only report a collective failure.
    bool fits(const ShapeIndex &prior, const Job &job) const {
        for (size_t i = 0; i < 2; ++i) {
            Bnd_Box box;
            BRepBndLib::Add(prior(job.sides[i]), box, false);
            if (box.IsVoid() || box.IsOpen())
                return false;
            const auto across = line.Direction().Crossed(planes[i].Axis().Direction());
            const gp_Vec span(box.CornerMin(), box.CornerMax());
            const double bound = std::abs(span.X() * across.X()) + std::abs(span.Y() * across.Y()) +
                                 std::abs(span.Z() * across.Z());
            if (!std::isfinite(offsets[i]) || offsets[i] > bound + Precision::Confusion())
                return false;
        }
        return true;
    }

    bool matches(const TopoDS_Shape &face, const std::array<TopoDS_Edge, 2> &contacts,
                 double radius) const {
        const BRepAdaptor_Surface patch(TopoDS::Face(face));
        const double tol = Precision::Confusion();
        for (size_t i = 0; i < 2; ++i) {
            const BRepAdaptor_Curve contact(contacts[i]);
            if (contact.GetType() != GeomAbs_Line ||
                !line.Direction().IsParallel(contact.Line().Direction(), Precision::Angular()) ||
                std::abs(line.Distance(contact.Line().Location()) - offsets[i]) > tol)
                return false;
        }
        if (!radius)
            return patch.GetType() == GeomAbs_Plane;
        if (patch.GetType() != GeomAbs_Cylinder)
            return false;
        const auto cylinder = patch.Cylinder();
        const auto axis = cylinder.Axis();
        return line.Direction().IsParallel(axis.Direction(), Precision::Angular()) &&
               std::abs(cylinder.Radius() - radius) <= tol &&
               std::abs(planes[0].Distance(axis.Location()) - radius) <= tol &&
               std::abs(planes[1].Distance(axis.Location()) - radius) <= tol;
    }
};

int prepare(const ShapeIndex &prior, const TopoDS_Shape &shape, const size_t (*edges)[2],
            size_t count, const size_t (*supports)[2], const size_t *groups, double first,
            double second, std::vector<Job> &jobs, uint32_t &failed) {
    Ancestors solids, faces;
    TopExp::MapShapesAndUniqueAncestors(shape, TopAbs_EDGE, TopAbs_SOLID, solids);
    TopExp::MapShapesAndUniqueAncestors(shape, TopAbs_EDGE, TopAbs_FACE, faces);
    std::vector<TopoDS_Shape> owners(count);
    std::vector<bool> used(prior.Size() + 1);
    for (uint32_t i = 0; i < count; ++i) {
        failed = i;
        const auto id = edges[i][0];
        if (!id || id > prior.Size() || edges[i][1] > TopAbs_REVERSED || used[id] ||
            groups[i] >= count || prior(id).ShapeType() != TopAbs_EDGE)
            return 4;
        used[id] = true;
        const auto &edge = TopoDS::Edge(prior(id));
        const auto &parents = solids.FindFromKey(edge);
        if (parents.IsEmpty())
            return 4;
        auto &owner = owners[groups[i]];
        if (parents.Extent() != 1 || (!owner.IsNull() && !owner.IsSame(parents.First())))
            return 5;
        owner = parents.First();
        jobs.push_back(Job{i, id, {}});
    }
    // Resolve fragment ambiguity before reporting a conflict between two
    // individually valid selections. Unselected solids may remain in the part.
    for (auto &job : jobs) {
        if (stopped())
            return 2;
        const auto i = job.slot;
        failed = i;
        if (!owners[groups[i]].IsSame(owners[groups[0]]))
            return 4;
        const auto &edge = TopoDS::Edge(prior(job.source));
        const auto &neighbours = faces.FindFromKey(edge);
        if (neighbours.Extent() != 2 || BRep_Tool::Degenerated(edge))
            return 4;
        job.sides = {size_t(prior.FindIndex(neighbours.First())),
                     size_t(prior.FindIndex(neighbours.Last()))};
        if (!job.sides[0] || !job.sides[1])
            return 4;
        const size_t side = supports[i][0];
        if (side) {
            if (!second || supports[i][1] > TopAbs_REVERSED ||
                (side != job.sides[0] && side != job.sides[1]))
                return 4;
            if (side == job.sides[1])
                std::swap(job.sides[0], job.sides[1]);
        } else {
            if (supports[i][1] || (second && first != second))
                return 4;
            std::sort(job.sides.begin(), job.sides.end());
        }
        Section section;
        if (section.planar(prior, job, first, second) && !section.fits(prior, job))
            return 4;
    }
    // Keep the result independent of click order. Metadata still follows the
    // original request, so every fragment has its own contacts and patch.
    std::sort(jobs.begin(), jobs.end(),
              [](const Job &a, const Job &b) { return a.source < b.source; });
    failed = no_edge;
    return 0;
}

struct History {
    Member retained{};
    std::vector<Member> modified, generated;
};

// Each contact is the actual common boundary of the generated patch and an
// image of one source face. Never choose by proximity, length or face number.
TopoDS_Edge contact(const OpusShape &dest, const TopoDS_Shape &patch, const History &side) {
    ShapeIndex edges;
    if (side.retained[0])
        TopExp::MapShapes(dest.members[side.retained[0] - 1], TopAbs_EDGE, edges);
    for (const auto &image : side.modified)
        TopExp::MapShapes(dest.members[image[0] - 1], TopAbs_EDGE, edges);
    TopoDS_Edge found;
    for (TopExp_Explorer it(patch, TopAbs_EDGE); it.More(); it.Next()) {
        if (!edges.Contains(it.Current()))
            continue;
        const auto &edge = TopoDS::Edge(it.Current());
        if (!found.IsNull() || BRep_Tool::Degenerated(edge))
            return {};
        found = edge;
    }
    return found;
}

bool history(OpusShape &dest, const ShapeIndex &prior, BRepFilletAPI_LocalOperation &op,
             const std::vector<Job> &jobs, double first, double second, uint32_t &failed) {
    bool ok = false;
    write_topology(dest, prior.Size(), [&](auto &output) {
        ok = false;
        auto actual = [&](const TopoDS_Shape &part) -> Member {
            const auto id = output.index.find(part);
            return id ? Member{id, size_t(dest.members[id - 1].Orientation())} : Member{};
        };
        auto images = [&](const auto &list, Member retained, std::vector<Member> &result) {
            for (const auto &part : list) {
                const auto m = actual(part);
                if (m[0] && m != retained)
                    result.push_back(m);
            }
            std::sort(result.begin(), result.end());
            result.erase(std::unique(result.begin(), result.end()), result.end());
        };
        std::vector<History> rows(prior.Size() + 1);
        std::vector<bool> claimed(dest.members.size() + 1);
        for (size_t i = 1; i < rows.size(); ++i) {
            auto &row = rows[i];
            const auto &s = prior(i);
            row.retained = actual(s);
            images(op.Modified(s), row.retained, row.modified);
            images(op.Generated(s), {}, row.generated);
            if (row.retained[0])
                claimed[row.retained[0]] = true;
            for (const auto &m : row.modified)
                claimed[m[0]] = true;
        }

        std::vector<std::array<Member, 2>> ends(jobs.size());
        std::vector<Member> patches(jobs.size());
        for (const auto &job : jobs) {
            failed = job.slot;
            const auto &row = rows[job.source];
            if (row.retained[0] || !row.modified.empty() || row.generated.size() != 1)
                return;
            const auto patch = row.generated.front();
            const auto &face = dest.members[patch[0] - 1];
            if (face.ShapeType() != TopAbs_FACE)
                return;
            const std::array lines = {contact(dest, face, rows[job.sides[0]]),
                                      contact(dest, face, rows[job.sides[1]])};
            if (lines[0].IsNull() || lines[1].IsNull() || lines[0].IsSame(lines[1]))
                return;
            Section section;
            if (section.planar(prior, job, first, second) &&
                !section.matches(face, lines, second ? 0 : first))
                return;
            ends[job.slot] = {actual(lines[0]), actual(lines[1])};
            patches[job.slot] = patch;
            // A collapsed wall could reuse an old boundary. Neither a patch
            // nor a contact may borrow an existing name or another job's edge.
            for (auto m : {patch, ends[job.slot][0], ends[job.slot][1]}) {
                if (!m[0] || m[1] > TopAbs_REVERSED || claimed[m[0]])
                    return;
                claimed[m[0]] = true;
            }
        }
        failed = no_edge;
        output.words.push_back(1 + jobs.size());
        output.append({});
        output.append({});
        for (const auto &pair : ends) {
            output.append(pair[0]);
            output.append(pair[1]);
        }
        for (const auto &patch : patches) {
            output.words.push_back(1);
            output.append(patch);
        }
        // IsDeleted() is defined in terms of OCCT's face map. For edges use
        // actual retained and modified members, including all surviving trims.
        output.words.push_back(prior.Size());
        for (size_t i = 1; i < rows.size(); ++i) {
            const auto &row = rows[i];
            output.words.push_back(!row.retained[0] && row.modified.empty());
            output.append(row.retained);
            for (const auto *list : {&row.modified, &row.generated}) {
                output.words.push_back(list->size());
                for (auto m : *list)
                    output.append(m);
            }
        }
        ok = true;
    });
    return ok;
}

bool valid(const TopoDS_Shape &result, const TopoDS_Shape &source,
           const occ::handle<Progress> &progress) {
    if (result.IsNull() || !BRepCheck_Analyzer(result).IsValid())
        return false;
    ShapeIndex before, after;
    TopExp::MapShapes(source, TopAbs_SOLID, before);
    TopExp::MapShapes(result, TopAbs_SOLID, after);
    if (!before.Size() || before.Size() != after.Size())
        return false;
    for (TopExp_Explorer shell(result, TopAbs_SHELL); shell.More(); shell.Next())
        if (!BRep_Tool::IsClosed(shell.Current()))
            return false;
    for (const auto &solid : after) {
        GProp_GProps props;
        BRepGProp::VolumeProperties(solid, props);
        if (!std::isfinite(props.Mass()) || props.Mass() <= 0)
            return false;
        BOPAlgo_ArgumentAnalyzer check;
        check.SetShape1(solid);
        check.SetRunParallel(false);
        check.SelfInterMode() = true;
        check.StopOnFirstFaulty() = true;
        check.Perform(progress->Start());
        if (stopped() || check.HasErrors() || check.HasFaulty())
            return false;
    }
    return true;
}

template <class Op>
int build(const TopoDS_Shape &shape, const ShapeIndex &prior, const std::vector<Job> &jobs,
          double first, double second, uint32_t &failed, OpusShape &body) {
    Op op(shape);
    ShapeIndex selected;
    for (const auto &job : jobs)
        selected.Add(prior(job.source));
    for (const auto &job : jobs) {
        if (stopped())
            return 2;
        failed = job.slot;
        const auto &edge = TopoDS::Edge(prior(job.source));
        if (!op.Contour(edge)) {
            if constexpr (std::is_same_v<Op, BRepFilletAPI_MakeChamfer>) {
                if (first != second)
                    op.Add(first, second, edge, TopoDS::Face(prior(job.sides[0])));
                else
                    op.Add(first, edge);
            } else {
                op.Add(first, edge);
            }
        }
        const int contour = op.Contour(edge);
        if (!contour)
            return 4;
        // Add may silently include tangent neighbours. An asymmetric contour
        // may only propagate along the same explicitly selected first face.
        const int count = op.NbEdges(contour);
        if (count < 1)
            return 4;
        for (int j = 1; j <= count; ++j) {
            const auto index = selected.FindIndex(op.Edge(contour, j));
            if (!index || (second && first != second && jobs[index - 1].sides[0] != job.sides[0]))
                return 4;
        }
    }
    failed = jobs.size() == 1 ? 0 : no_edge;
    occ::handle<Progress> progress = new Progress();
    op.Build(progress->Start());
    if (stopped())
        return 2;
    if (!op.IsDone()) {
        if constexpr (std::is_same_v<Op, BRepFilletAPI_MakeFillet>) {
            if (op.NbFaultyContours()) {
                const int fault = op.FaultyContour(1);
                for (const auto &job : jobs)
                    if (fault && op.Contour(TopoDS::Edge(prior(job.source))) == fault) {
                        failed = job.slot;
                        break;
                    }
            }
        }
        return failed == no_edge ? 1 : 4;
    }
    body.shape = op.Shape();
    if (!valid(body.shape, shape, progress) ||
        !history(body, prior, op, jobs, first, second, failed))
        return stopped() ? 2 : (failed == no_edge ? 1 : 4);
    return stopped() ? 2 : 0;
}
} // namespace finish_edges
} // namespace

int opus_finish_edges(const OpusShape *base, const size_t (*edges)[2], size_t count,
                      const size_t (*supports)[2], const size_t *groups, double first,
                      double second, int chamfer, uint32_t *failed, OpusShape **out) {
    if (!out)
        return 1;
    *out = nullptr;
    if (!base || !edges || !count || count > 256 || !supports || !groups || !failed ||
        !std::isfinite(first) || first <= Precision::Confusion() || !std::isfinite(second) ||
        (chamfer != 0 && chamfer != 1) ||
        (chamfer ? second <= Precision::Confusion() : second != 0))
        return 1;
    *failed = finish_edges::no_edge;
    return guarded([&] {
        if (finish_edges::stopped())
            return 2;
        try {
            BRepBuilderAPI_Copy copy(base->shape);
            if (!BRepCheck_Analyzer(copy.Shape()).IsValid())
                return 1;
            ShapeIndex prior;
            for (const auto &s : base->members)
                prior.Add(copy.ModifiedShape(s).Oriented(s.Orientation()));
            if (prior.Size() != base->members.size())
                return 1;
            std::vector<finish_edges::Job> jobs;
            const int error = finish_edges::prepare(prior, copy.Shape(), edges, count, supports,
                                                    groups, first, second, jobs, *failed);
            if (error)
                return error;
            auto body = std::make_unique<OpusShape>();
            const int result = chamfer
                                   ? finish_edges::build<BRepFilletAPI_MakeChamfer>(
                                         copy.Shape(), prior, jobs, first, second, *failed, *body)
                                   : finish_edges::build<BRepFilletAPI_MakeFillet>(
                                         copy.Shape(), prior, jobs, first, second, *failed, *body);
            if (result)
                return result;
            body->stock_height = base->stock_height;
            *out = body.release();
            return 0;
        } catch (const Standard_Failure &) {
            return finish_edges::stopped() ? 2 : (*failed == finish_edges::no_edge ? 1 : 4);
        }
    });
}
