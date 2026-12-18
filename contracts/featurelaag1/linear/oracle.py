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


def plus(a, b):
    return [x+y for x, y in zip(a, b, strict=True)]


def plan(src, op, plate, origins):
    """The input is one plate or an array of identical, translated plates."""
    params = op["parameters"]
    count = params["count"]
    step = params["step"]
    direction = [params[k] for k in ("dx", "dy", "dz")]
    norm = math.hypot(*direction)
    if (op["parent"] != src["id"] or op["version"] != 1 or norm == 0
            or not 2 <= count <= 1024 or int(count) != count):
        return dict(status="Invalid", inaccessible="Invalid")

    offsets, positions = [], []
    for i in range(int(count)):
        offset = [i*step*(v/norm) for v in direction]
        moved = [plus(point, offset) for point in origins]
        if i and (step <= 1e-7 or any(math.dist(q, p) <= 1e-7 for q in moved for p in positions)):
            return dict(status={"CopyFailed": i}, inaccessible="Invalid")
        positions.extend(moved)
        offsets.append(offset)

    props = plate["measure"]
    totals = {key:props[key]*len(positions) for key in ("faces","edges","solids","volume")}
    holes = [[x+ox, y+oy, r] for ox,oy,_ in positions for x,y,r in props["holes"]]
    history = dict(deleted=False, retained=1, modified=0, generated=len(offsets)-1)
    return dict(status="Shape", measure=dict(**totals, valid=True, holes=sorted(holes)),
                offsets_mm=offsets, positions_mm=positions, each_member=history)


def oracle(case):
    src = case["source"]
    reference = plate(src)
    positions = [[0, 0, 0]]
    steps = []
    for op in case["operations"]:
        outcome = plan(src, op, reference, positions)
        steps.append(outcome)
        if outcome["status"] != "Shape":
            break
        positions = outcome["positions_mm"]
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
