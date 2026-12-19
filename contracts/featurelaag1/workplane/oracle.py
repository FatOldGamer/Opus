"""Generate or check the work-plane design examples without a CAD library.

The six faces are coordinate planes. Their signed tangent coordinates give
an independent two-dimensional construction for the axes. All input lengths
and direction cosines in this corpus are rational.
"""

import argparse
import json
from fractions import Fraction
from math import isqrt, prod
from pathlib import Path


ROOT = Path(__file__).resolve().parent
TOLERANCE = {
    "origin_mm": 1e-7, "vertices_mm": 1e-7, "local_mm": 1e-7, "cap_mm": 1e-7,
    "normal": 1e-10, "x_axis": 1e-10, "y_axis": 1e-10,
    "stock_mm3": 1e-7, "probe_mm3": 1e-7, "default": 0,
}
# (normal component, outward sign, first and second tangent components).
# The cyclic coordinate pairs XY, YZ and ZX are right-handed on +Z, +X and +Y.
SIDES = {
    "top": (2, +1, 0, 1),
    "bottom": (2, -1, 0, 1),
    "swept:A→B": (1, -1, 2, 0),
    "swept:B→C": (0, +1, 1, 2),
    "swept:C→D": (1, +1, 2, 0),
    "swept:D→A": (0, -1, 1, 2),
}


def example(face="top", x=(1, 0, 0), distance="-D/2", reverse=False,
            d="6 mm", edits=()):
    return {
        "source": {"id": "block", "size_mm": [40, 24, 20]},
        "parameters": [["D", d]],
        "plane": {
            "id": "wp", "kind": "opus.work-plane", "version": 1, "face": face,
            "datum_mm": [2, 3, 7], "x_direction": list(x),
            "distance": distance, "reverse": reverse,
        },
        "profile": {
            "entities": ["p", "q", "r", "s"],
            "points_mm": [[0, 0], [6, 0], [6, 4], [0, 4]],
            "height_mm": 2,
        },
        "edits": list(edits),
    }


def designs():
    def chain(**args):
        edits = ({"size_mm": [46, 28, 26]}, {"D": "4 mm"})
        return example(edits=edits, **args)

    return {
        "top-minus": chain(),
        "top-reverse": chain(distance="D/2", reverse=True, x=(3, 4, 12)),
        "top-zero": chain(distance="D", d="0 mm", x=(0, 2, 3)),
        "bottom": chain(face="bottom", distance="D", d="0.5 cm"),
        "front": chain(face="swept:A→B", x=(4, 2, 3), distance="D/2"),
        "right": chain(face="swept:B→C", x=(7, 1, 0), distance="D/2"),
        "back": chain(face="swept:C→D", x=(0, 5, 2), reverse=True),
        "left": chain(face="swept:D→A", x=(-2, 0, 1)),
        "axis-parallel": example(x=(0, 0, 3)),
        "axis-zero": example(x=(0, 0, 0)),
        "wrong-unit": example(d="6 deg"),
        "removed": example(edits=[{"remove": True}]),
        "replaced": example(edits=[{"id": "replacement"}]),
    }


def stage(case, source, d):
    p = case["plane"]
    if source.get("remove"):
        return {"status": "Missing"}
    if source["id"] != case["source"]["id"]:
        return {"status": "ProvenanceChanged"}
    value, unit = d.split()
    if unit == "deg":
        return {"status": "InvalidDimension"}
    # Explicit closed forms for the expressions in these design examples.
    length = Fraction(value) * {"mm": 1, "cm": 10}[unit]
    distance = {"D": length, "D/2": length / 2, "-D/2": -length / 2}[p["distance"]]
    n, side, i, j = SIDES[p["face"]]
    sign = -side if p["reverse"] else side
    size = source["size_mm"]
    origin = list(p["datum_mm"])
    origin[n] = (size[n] if side > 0 else 0) + sign * distance
    normal = [0, 0, 0]
    normal[n] = sign
    # Discard the normal component, then turn the remaining pair by a
    # signed quarter circle. No implementation vectors or fitted planes.
    a, b = p["x_direction"][i], p["x_direction"][j]
    square = a*a + b*b
    if not square:
        return {"status": "InvalidFrame"}
    radius = isqrt(square)
    if radius * radius != square:
        raise ValueError("These cases require an integral tangent length")
    u, v = [0, 0, 0], [0, 0, 0]
    u[i], u[j] = Fraction(a, radius), Fraction(b, radius)
    v[i], v[j] = -sign * u[j], sign * u[i]

    def world(x, y, z=0):
        return [float(origin[k] + x*u[k] + y*v[k] + z*normal[k]) for k in range(3)]

    profile = case["profile"]
    xy = profile["points_mm"]
    if xy != [[0, 0], [6, 0], [6, 4], [0, 4]]:
        raise ValueError("The rectangular probe and its exact centroid must agree")
    height = profile["height_mm"]
    return {
        "status": "ok",
        "origin_mm": world(0, 0),
        "normal": normal,
        "x_axis": list(map(float, u)),
        "y_axis": list(map(float, v)),
        "vertices_mm": [world(x, y) for x, y in xy],
        "local_mm": xy,
        "stock_mm3": prod(size),
        "probe_mm3": 6 * 4 * height,
        "cap_mm": world(3, 2, height),
    }


def oracle(case):
    source = case["source"].copy()
    d = dict(case["parameters"])["D"]
    stages = [stage(case, source, d)]
    for edit in case["edits"]:
        if set(edit) == {"D"}:
            d = edit["D"]
        elif set(edit) in ({"size_mm"}, {"remove"}, {"id"}):
            source.update(edit)
        else:
            raise ValueError(f"Unknown change {edit}")
        stages.append(stage(case, source, d))
    return {"tolerance": TOLERANCE, "stages": stages}


def fixtures(write=False):
    cases = designs()
    paths = sorted(ROOT / "cases" / f"{name}.json" for name in cases)
    for folder in ("cases", "expected"):
        dest = ROOT / folder
        if write:
            dest.mkdir(exist_ok=True)
            if any(dest.glob("*.json")):
                raise FileExistsError(f"Use an empty {dest}")
    for path in paths:
        case = cases[path.stem]
        for file, value in ((path, case), (ROOT / "expected" / path.name, oracle(case))):
            data = json.dumps(value, ensure_ascii=False, allow_nan=False, indent=2) + "\n"
            if write:
                with file.open("x", encoding="utf-8", newline="\n") as out:
                    out.write(data)
            if file.read_text(encoding="utf-8") != data:
                raise ValueError(f"{file.name} differs from the analytic design in {file.parent}")
    for folder in ("cases", "expected"):
        if {p.stem for p in (ROOT / folder).glob("*.json")} != set(cases):
            raise ValueError(f"Unexpected files in {folder}")
    return paths


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--write", action="store_true", help="Create fixtures in empty directories")
    print("Validated", len(fixtures(cli.parse_args().write)), "analytic fixtures")
