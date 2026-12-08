"""Deterministic analytical fixtures for the phase 1 part workflow."""

from math import isclose, pi

from OCP.BRepAdaptor import BRepAdaptor_Surface
from OCP.GeomAbs import GeomAbs_Cylinder
from OCP.TopAbs import TopAbs_FACE
from OCP.TopExp import TopExp_Explorer
from OCP.TopoDS import TopoDS

from . import features
from .model import Document, Feature, rectangle, update_parameter


PLATE_WIDTH = 1200.0
PLATE_DEPTH = 80.0
PLATE_HEIGHT = 12.0
HOLE_RADIUS = 1.5
EDITED_RADIUS = 1.65


def plate(hole_count=30) -> Document:
    """Build the benchmark plate with one parametric cut feature per hole."""

    if type(hole_count) is not int or hole_count < 1:
        raise ValueError("Hole count must be a positive integer")

    columns = (hole_count + 2) // 3
    operations = [Feature("Extrusie", "extrude", (("height", "hoogte"),))]
    for index in range(hole_count):
        column, row = divmod(index, 3)
        radius = "radius_nominaal"
        if index == 0:
            radius = "radius_eerste"
        elif index == hole_count - 1:
            radius = "radius_laatste"
        operations.append(Feature(f"Gat {index + 1:03d}", "hole", (
            ("x", f"({column}.5 * breedte) / {columns}"),
            ("y", 20.0 * (row + 1)),
            ("diameter", f"2 * {radius}"),
            ("depth", None),
        ), "face"))

    return Document(
        f"Benchmarkplaat met {hole_count} gaten",
        (("breedte", "1200 mm"), ("diepte", "80 mm"), ("hoogte", "12 mm"),
         ("radius_nominaal", "1.50 mm"), ("radius_eerste", "radius_nominaal"),
         ("radius_laatste", "radius_nominaal")),
        rectangle(PLATE_WIDTH, PLATE_DEPTH),
        ("A", "B", "C", "D"),
        tuple(operations),
    )


def plate_cases(hole_count=30) -> dict[str, Document]:
    """Build every edit from the same unmodified baseline."""

    baseline = plate(hole_count)
    last_parameter = "radius_laatste" if hole_count > 1 else "radius_eerste"
    return {
        "baseline": baseline,
        "early_width": update_parameter(baseline, "breedte", "1201 mm"),
        "early_radius": update_parameter(baseline, "radius_eerste", "1.65 mm"),
        "late_radius": update_parameter(baseline, last_parameter, "1.65 mm"),
    }


def plate_oracle(evaluation, hole_count: int, *, width=PLATE_WIDTH, edited_hole=None) -> dict:
    """Check closed B-rep, dimensions, volume, actual cylinder axes and through depth."""

    if edited_hole is not None and not 0 <= edited_hole < hole_count:
        raise ValueError("Edited hole index is outside the fixture")
    columns = (hole_count + 2) // 3
    radii = [EDITED_RADIUS if index == edited_hole else HOLE_RADIUS for index in range(hole_count)]
    expected_volume = PLATE_HEIGHT * (width * PLATE_DEPTH - pi * sum(radius**2 for radius in radii))
    expected_holes = [
        ((index // 3 + 0.5) * width / columns, 20 * (1 + index % 3), radius)
        for index, radius in enumerate(radii)
    ]
    actual_holes = []
    faces = TopExp_Explorer(evaluation.stage.shape, TopAbs_FACE)
    while faces.More():
        face = TopoDS.Face(faces.Current())
        surface = BRepAdaptor_Surface(face)
        if surface.GetType() == GeomAbs_Cylinder:
            cylinder = surface.Cylinder()
            position = cylinder.Location()
            direction = cylinder.Axis().Direction()
            bounds = features._bounds(face)
            if abs(abs(direction.Z()) - 1) > 1e-10 or not _close(bounds[2], 0) or not _close(bounds[5], PLATE_HEIGHT):
                raise AssertionError("A fixture hole is oblique or does not cut through the plate")
            actual_holes.append([position.X(), position.Y(), cylinder.Radius(), bounds[2], bounds[5]])
        faces.Next()

    measured = evaluation.measure
    expected_bounds = (0, 0, 0, width, PLATE_DEPTH, PLATE_HEIGHT)
    if not measured["valid"] or measured["solids"] != 1 or measured["faces"] != hole_count + 6:
        raise AssertionError("Benchmark plate must be one valid solid with the expected number of faces")
    if not _close(measured["volume"], expected_volume, tolerance=1e-6):
        raise AssertionError(f"Plate volume {measured['volume']} differs from {expected_volume}")
    if not all(_close(actual, expected) for actual, expected in zip(measured["bounds"], expected_bounds, strict=True)):
        raise AssertionError("Benchmark plate bounds differ from the analytical specification")
    rounded_holes = sorted(tuple(round(value, 7) for value in hole[:3]) for hole in actual_holes)
    rounded_expected = sorted(tuple(round(value, 7) for value in hole) for hole in expected_holes)
    if rounded_holes != rounded_expected:
        raise AssertionError("Plate hole positions or radii differ from the analytical specification")
    if any(len(measured["references"][name]) != 1 for name in ("face", "front_bottom", "rear_top")):
        raise AssertionError("Benchmark plate lost a named face or edge")
    return {"hole_count": hole_count, "volume": measured["volume"], "expected_volume": expected_volume,
            "holes_mm": sorted(actual_holes)}


def feature_smoke() -> dict:
    """Exercise each core B-rep feature against an independent volume oracle."""

    profile = ((0, 0), (40, 0), (40, 24), (0, 24))
    baseline = features.extrude(profile, 10)
    before = features.measure(baseline)
    with_hole = features.hole(baseline, 10, 8, 4)
    rounded = features.fillet(baseline, 2)
    beveled = features.chamfer(baseline, 2)
    checked = (
        ("extrusion", baseline, 9600),
        ("polygon_extrusion", features.extrude(((0, 0), (12, 0), (6, 8)), 3), 144),
        ("through_hole", with_hole, 9600 - 40 * pi),
        ("blind_hole", features.hole(baseline, 10, 8, 4, 5), 9600 - 20 * pi),
        ("fillet", rounded, 9600 - 40 * (4 - pi)),
        ("chamfer", beveled, 9520),
        ("pattern", features.pattern(baseline, 10, 8, 4, 4, 8, 0), 9600 - 160 * pi),
        ("pattern_from_existing_hole", features.pattern(with_hole, 10, 8, 4, 4, 8, 0, skip_seed=True), 9600 - 160 * pi),
        ("revolve_90", features.revolve(profile, 90), pi * 40**2 * 24 / 4),
        ("revolve_360", features.revolve(profile, 360), pi * 40**2 * 24),
    )
    volumes = {}
    for name, stage, expected in checked:
        result = features.measure(stage)
        if not result["valid"] or result["solids"] != 1 or not _close(result["volume"], expected, tolerance=1e-6):
            raise AssertionError(f"Feature {name} differs from its analytical volume")
        volumes[name] = result["volume"]
    if with_hole.ancestry["references"]["face"][0]["modified"] != 1 or len(with_hole.refs["face"]) != 1:
        raise AssertionError("The through hole must retain its supporting face by modification history")
    if rounded.refs["rear_top"] or beveled.refs["front_bottom"]:
        raise AssertionError("A consumed edge must not silently rebind to generated geometry")
    if features.measure(baseline) != before:
        raise AssertionError("An operation mutated the baseline geometry")
    return volumes


def _close(actual, expected, *, tolerance=1e-7):
    return isclose(actual, expected, rel_tol=0, abs_tol=tolerance)
