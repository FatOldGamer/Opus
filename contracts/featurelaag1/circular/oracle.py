"""Analytical fixture construction. No imports from Opus or a CAD kernel."""
import argparse
import json
import math
from pathlib import Path


FOLDER = Path(__file__).resolve().parent
TOLERANCE = {"length_mm": 1e-7, "area_mm2": 1e-7, "volume_mm3": 1e-7,
             "normal_component": 1e-10, "default": 0}


def plate(source):
    a, b, h = source["size_mm"]
    points = source["bore_xy_mm"]
    r = source["diameter_mm"]/2
    circle = math.pi*r*r
    area = a*b - len(points)*circle
    cx, cy = [(a*b*dim/2 - circle*sum(p[i] for p in points))/area for i, dim in enumerate((a,b))]
    faces = [
        [area, [cx, cy, 0], [0, 0, -1]], [area, [cx, cy, h], [0, 0, 1]],
        [a*h, [a/2, 0, h/2], [0, -1, 0]], [a*h, [a/2, b, h/2], [0, 1, 0]],
        [b*h, [0, b/2, h/2], [-1, 0, 0]], [b*h, [a, b/2, h/2], [1, 0, 0]],
        *[[2*math.pi*r*h, [x, y, h/2], None] for x,y in points],
    ]
    props = dict(faces=len(faces), edges=12+3*len(points), solids=1, valid=True,
                 volume=area*h, holes=sorted([x,y,r] for x,y in points))
    return dict(measure=props, faces=faces)


def rotate(slot, vector, direction=False):
    """Rigid right-handed rotation. Directions are invariant under translation."""
    cx, cy, cz = (0, 0, 0) if direction else slot["axis_point_mm"]
    x, y, z = vector[0]-cx, vector[1]-cy, vector[2]-cz
    return [a*x + b*y + c*z + shift
            for (a, b, c), shift in zip(slot["rotation"], (cx, cy, cz), strict=True)]


def rotation(params, axis, index):
    # Rodrigues' formula. Rounding trig constants well below the tolerance
    # stabilises JSON across libm variants at exact multiples of 30 and 45°.
    angle = math.radians((params["angle"] * index) % 360)
    c, s = round(math.cos(angle), 14), round(math.sin(angle), 14)
    x, y, z = axis
    t = 1 - c
    matrix = [
        [c+x*x*t, x*y*t-z*s, x*z*t+y*s],
        [y*x*t+z*s, c+y*y*t, y*z*t-x*s],
        [z*x*t-y*s, z*y*t+x*s, c+z*z*t],
    ]
    return dict(axis_point_mm=[params[k] for k in ("x", "y", "z")], rotation=matrix)


def same_points(a, b):
    # All corners in these fixtures are distinct, as are all bore centres.
    return len(a) == len(b) and all(any(math.dist(p, q) <= TOLERANCE["length_mm"] for q in b)
                                    for p in a)


def coincident(a, b):
    # A rotated rectangular prism is specified by its eight corners. Its actual
    # material also depends on the unordered pairs of end circles of its bores.
    return (same_points(a["corners"], b["corners"])
            and all(any(same_points(pair, other) for other in b["bores"]) for pair in a["bores"]))


def plan(src, op, props, bodies):
    params = op["parameters"]
    count = params["count"]
    direction = [params[k] for k in ("dx", "dy", "dz")]
    norm = math.hypot(*direction)
    if (op["parent"] != src["id"] or op["version"] != 1 or norm == 0
            or not 2 <= count <= 1024 or int(count) != count):
        return dict(status="Invalid", inaccessible="Invalid"), []

    axis = [v/norm for v in direction]
    slots, output = [], []
    for index in range(int(count)):
        slot = rotation(params, axis, index)
        for old in bodies:
            moved = dict(corners=[rotate(slot, p) for p in old["corners"]],
                         bores=[[rotate(slot, p) for p in pair] for pair in old["bores"]])
            if any(coincident(moved, before) for before in output):
                return dict(status={"CopyFailed": index}, inaccessible="Invalid"), []
            output.append(moved)
        slots.append(slot)

    totals = {key:props[key]*len(output) for key in ("faces","edges","solids","volume")}
    # OPW2 only lists vertical bores in the XY measurement. The 3D circle
    # centres and wall positions are checked for every orientation below.
    holes = []
    for body in output:
        for first, last in body["bores"]:
            if abs(first[2] - last[2]) >= (1 - 1e-12)*src["size_mm"][2]:
                holes.append([*first[:2], src["diameter_mm"]/2])
    history = dict(deleted=False, retained=1, modified=0, generated=len(slots)-1)
    return dict(status="Shape", measure=dict(**totals, valid=True, holes=sorted(holes)),
                slots=slots, bore_ends_mm=[b["bores"] for b in output], each_member=history), output


def oracle(case):
    src = case["source"]
    reference = plate(src)
    a, b, h = src["size_mm"]
    bodies = [dict(corners=[[x,y,z] for x in (0,a) for y in (0,b) for z in (0,h)],
                   bores=[[[x,y,0], [x,y,h]] for x,y in src["bore_xy_mm"]])]
    steps = []
    for op in case["operations"]:
        outcome, bodies = plan(src, op, reference["measure"], bodies)
        steps.append(outcome)
        if outcome["status"] != "Shape":
            break
    if len(steps) != len(case["operations"]):
        raise ValueError("A failed command must terminate the history")
    return dict(source=reference, steps=steps, absolute_tolerance=TOLERANCE)


def fixtures(write=False):
    cases = sorted((FOLDER/"cases").glob("*.json"))
    if not cases:
        raise ValueError("No cases")
    if write:
        (FOLDER/"expected").mkdir(exist_ok=True)
    for path in cases:
        expected = FOLDER/"expected"/path.name
        values = oracle(json.loads(path.read_bytes()))
        if write:
            with expected.open("x", encoding="utf-8", newline="\n") as out:
                out.write(json.dumps(values, indent=2, allow_nan=False)+"\n")
        if json.loads(expected.read_bytes()) != values:
            raise ValueError(f"{path.name}: expectation differs from independent analytic oracle")
    if {p.name for p in cases} != {p.name for p in (FOLDER/"expected").glob("*.json")}:
        raise ValueError("Case and expectation sets differ")
    return cases


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--write",action="store_true",help="Only create missing expectations in a fresh directory")
    print("Validated",len(fixtures(cli.parse_args().write)),"analytic fixtures")
