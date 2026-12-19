// Included from part.cpp. The p-curves on a spherical corner approximate its
// true circular trims. Even adaptive quadrature in UV integrates that error.
#include <BRepGProp_Domain.hxx>
#include <BRepGProp_Face.hxx>
#include <BRepGProp_Vinert.hxx>
#include <gp_Circ.hxx>
#include <gp_Sphere.hxx>

namespace {
// Signed volume from the divergence theorem, V = integral (x - O).n dA / 3.
// For a spherical triangle the area follows from the solid angle of its
// three unit rays. Its vector area is half the boundary integral of x cross
// dx. A directed great-circle arc contributes R^2 * angle * axis to that
// integral. This uses only 3D geometry, including the actual trim orientation.
bool spherical_triangle(const TopoDS_Face &face, const gp_Pnt &origin, double &value) {
    const BRepAdaptor_Surface surface(face);
    if (surface.GetType() != GeomAbs_Sphere || face.NbChildren() != 1)
        return false;
    const auto sphere = surface.Sphere();
    const auto center = sphere.Location();
    const double r = sphere.Radius();
    const double tolerance = 64 * std::numeric_limits<double>::epsilon() * std::max(1., r);
    std::array<gp_Vec, 3> rays;
    gp_Vec flux(0, 0, 0);
    size_t count = 0;
    for (TopExp_Explorer it(face, TopAbs_EDGE); it.More(); it.Next()) {
        const auto &edge = TopoDS::Edge(it.Current());
        if (count == rays.size() || BRep_Tool::Degenerated(edge) ||
            edge.Orientation() > TopAbs_REVERSED)
            return false;
        const BRepAdaptor_Curve curve(edge);
        if (curve.GetType() != GeomAbs_Circle)
            return false;
        const auto circle = curve.Circle();
        const double first = curve.FirstParameter(), last = curve.LastParameter();
        if (circle.Location().Distance(center) > tolerance ||
            std::abs(circle.Radius() - r) > tolerance ||
            !(last > first && last - first < std::numbers::pi))
            return false;
        const bool reversed = edge.Orientation() == TopAbs_REVERSED;
        rays[count++] = gp_Vec(center, curve.Value(reversed ? last : first)).Normalized();
        flux += gp_Vec(circle.Axis().Direction()) * (reversed ? first - last : last - first);
    }
    if (count != rays.size())
        return false;
    const auto &[a, b, c] = rays;
    const double sign =
        sphere.Position().Direct() == (face.Orientation() == TopAbs_FORWARD) ? 1. : -1.;
    // Exclude the complement of the small triangle and degenerate trims.
    if (sign * flux.Dot(a + b + c) <= 0)
        return false;
    const double solid_angle =
        2 * std::atan2(std::abs(a.Dot(b.Crossed(c))), 1 + a.Dot(b) + b.Dot(c) + c.Dot(a));
    value = r * r * (sign * r * solid_angle + 0.5 * gp_Vec(origin, center).Dot(flux)) / 3;
    return true;
}

// Keep one reference point for the whole shell, including all OCCT integrals.
double spherical_volume(const TopoDS_Shape &body) {
    TopExp_Explorer vertices(body, TopAbs_VERTEX);
    const auto origin =
        vertices.More() ? BRep_Tool::Pnt(TopoDS::Vertex(vertices.Current())) : gp_Pnt();
    double total = 0;
    for (TopExp_Explorer it(body, TopAbs_FACE); it.More(); it.Next()) {
        const auto &face = TopoDS::Face(it.Current());
        if (face.Orientation() > TopAbs_REVERSED)
            continue;
        double value;
        if (!spherical_triangle(face, origin, value)) {
            BRepGProp_Face geometry(face);
            BRepGProp_Domain domain(face);
            value = BRepGProp_Vinert(geometry, domain, origin, 1e-12).Mass();
        }
        total += value;
    }
    return total;
}
} // namespace
