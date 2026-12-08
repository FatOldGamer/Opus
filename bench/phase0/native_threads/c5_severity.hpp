#pragma once

#ifdef _WIN32
#include <BRepAdaptor_Curve.hxx>
#include <Geom_BSplineCurve.hxx>

namespace opus_c5_severity {

struct Perturbation {
    TopoDS_Shape shape;
    double tolerance;
    double displacement;
};

Perturbation perturb(const TopoDS_Shape& original, double factor) {
    BRepBuilderAPI_Copy copier(original, true, false);
    auto shape = copier.Shape();
    TopoDS_Edge target;
    TopLoc_Location placement;
    occ::handle<Geom_Curve> original_curve;
    double first = 0, last = 0;
    for (TopExp_Explorer edges(shape, TopAbs_EDGE); edges.More(); edges.Next()) {
        auto candidate = TopoDS::Edge(edges.Current());
        if (BRepAdaptor_Curve(candidate).GetType() != GeomAbs_Line) continue;
        original_curve = BRep_Tool::Curve(candidate, placement, first, last);
        if (!original_curve.IsNull() && last > first && original_curve->Value(first).Z() == 0
            && original_curve->Value(last).Z() == 0 && placement.IsIdentity()) {
            target = candidate;
            break;
        }
    }
    if (target.IsNull() || !BRep_Tool::SameParameter(target) || !BRep_Tool::SameRange(target)) {
        throw std::runtime_error("Failed to select an exactly parameterized base edge at z=0");
    }
    BRep_Builder builder;
    auto tolerance = BRep_Tool::Tolerance(target);
    std::size_t stored_curves = 0;
    for (TopExp_Explorer faces(shape, TopAbs_FACE); faces.More(); faces.Next()) {
        auto face = TopoDS::Face(faces.Current());
        if (!contains(face, target)) continue;
        double p_first, p_last;
        auto pcurve = BRep_Tool::CurveOnSurface(target, face, p_first, p_last);
        if (pcurve.IsNull() || p_first != first || p_last != last) throw std::runtime_error("The control edge has no matching pcurve");
        builder.UpdateEdge(target, pcurve, face, tolerance);
        builder.Range(target, face, first, last);
        ++stored_curves;
    }
    if (stored_curves != 2) throw std::runtime_error("Need both unchanged incident pcurves");
    const double middle = std::midpoint(first, last);
    auto original_middle = original_curve->Value(middle);
    auto shifted = original_middle.Translated(gp_Vec(0, 0, 2 * tolerance * factor));
    NCollection_Array1<gp_Pnt> poles(1, 3);
    poles(1) = original_curve->Value(first);
    poles(2) = shifted;
    poles(3) = original_curve->Value(last);
    NCollection_Array1<double> knots(1, 2);
    knots(1) = first;
    knots(2) = last;
    NCollection_Array1<int> multiplicities(1, 2);
    multiplicities(1) = multiplicities(2) = 3;
    occ::handle<Geom_Curve> changed = new Geom_BSplineCurve(poles, knots, multiplicities, 2);
    builder.UpdateEdge(target, changed, placement, tolerance);
    builder.Range(target, first, last);
    builder.SameParameter(target, true);
    builder.SameRange(target, true);
    auto displacement = std::abs(changed->Value(middle).Z() - original_middle.Z());
    if (std::abs(displacement - factor * tolerance) > 1e-12 * tolerance || BRep_Tool::Tolerance(target) != tolerance) {
        throw std::runtime_error("The severity control changed tolerance or failed to represent the requested deviation");
    }
    opus_publication_probe::StageTopology before;
    TopExp::MapShapes(shape, before);
    auto ordinal = before.FindIndex(target);
    std::istringstream wire(brep(shape));
    TopoDS_Shape decoded;
    BRepTools::Read(decoded, wire, builder);
    if (decoded.IsNull()) throw std::runtime_error("The perturbed native body could not round trip");
    opus_publication_probe::StageTopology after;
    TopExp::MapShapes(decoded, after);
    if (ordinal <= 0 || ordinal > after.Size() || after.FindKey(ordinal).ShapeType() != TopAbs_EDGE) {
        throw std::runtime_error("The perturbed edge lost its identity on round trip");
    }
    auto decoded_edge = TopoDS::Edge(after.FindKey(ordinal));
    double read_first, read_last;
    auto decoded_curve = BRep_Tool::Curve(decoded_edge, read_first, read_last);
    if (decoded_curve.IsNull() || read_first != first || read_last != last || BRep_Tool::Tolerance(decoded_edge) != tolerance) {
        throw std::runtime_error("The deserialized severity edge changed range or tolerance");
    }
    const auto realized = std::abs(decoded_curve->Value(middle).Z() - original_middle.Z());
    if (std::abs(realized - displacement) > 1e-12 * tolerance) {
        throw std::runtime_error("The requested deviation did not survive B-rep serialization");
    }
    return {decoded, tolerance, realized};
}

bool per_solid(const TopoDS_Shape& shape) {
    if (!BRepCheck_Analyzer(shape, false).IsValid()) return false;
    TopExp_Explorer solids(shape, TopAbs_SOLID);
    if (!solids.More()) return false;
    for (; solids.More(); solids.Next()) {
        if (!BRepCheck_Analyzer(solids.Current()).IsValid()) return false;
    }
    return true;
}

int run() {
    constexpr std::array ratios{0.0, 1e-7, 1e-6, 1e-5, 1e-4, 1e-3, 1e-2, 1e-1, 1.0, 2.0, 10.0, 100.0};
    std::cout << std::boolalpha << std::setprecision(std::numeric_limits<double>::max_digits10) << '[';
    bool first = true;
    for (std::size_t pieces : {1U, 8U}) {
        auto original = opus_c3_probe::build_drilled(0, pieces).shape;
        auto digest = opus_c4_probe::hash_bytes(brep(original));
        for (auto factor : ratios) {
            auto sample = perturb(original, factor);
            auto full = BRepCheck_Analyzer(sample.shape).IsValid();
            auto topo = BRepCheck_Analyzer(sample.shape, false).IsValid();
            auto solidwise = per_solid(sample.shape);
            auto parallel = BRepCheck_Analyzer(sample.shape, true, true).IsValid();
            if (factor == 0 && !(full && topo && solidwise && parallel)) {
                throw std::runtime_error("The zero-displacement representation control failed");
            }
            std::cout << (first ? "" : ",") << "{\"fixture\":" << std::quoted(std::string(pieces == 1 ? "plate150" : "compound"))
                      << ",\"original_sha256\":" << std::quoted(digest) << ",\"requested_factor\":" << factor
                      << ",\"edge_tolerance\":" << sample.tolerance << ",\"realized_displacement\":" << sample.displacement
                      << ",\"sha256\":" << std::quoted(opus_c4_probe::hash_bytes(brep(sample.shape)))
                      << ",\"valid\":{\"full\":" << full << ",\"topological\":" << topo << ",\"per_solid\":" << solidwise
                      << ",\"parallel\":" << parallel << "}}";
            first = false;
        }
    }
    std::cout << ']' << std::endl;
    return 0;
}

} // namespace opus_c5_severity
#endif
