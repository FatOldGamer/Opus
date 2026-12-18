"""Analytical fixture construction. No imports from Opus or a CAD kernel."""
import argparse
import json
import math
from pathlib import Path


FOLDER = Path(__file__).resolve().parent
TOLERANCE = {"length_mm": 1e-7, "area_mm2": 1e-7, "volume_mm3": 1e-7,
             "normal_component": 1e-10, "default": 0}


def reflect(params, vector, direction=False):
    origin = [0, 0, 0] if direction else [params[k] for k in ("x", "y", "z")]
    n = [params[k] for k in ("nx", "ny", "nz")]
    scale = 2 * sum((x-p)*u for x, p, u in zip(vector, origin, n, strict=True)) / sum(u*u for u in n)
    return [x-scale*u for x, u in zip(vector, n, strict=True)]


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


def oracle(case):
    src = case["source"]
    op = case["operation"]
    params = op["parameters"]
    source = plate(src)
    keep = params["keep"]
    result = {"source":source, "absolute_tolerance":TOLERANCE}
    if (op["parent"] != src["id"] or keep not in (0, 1)
            or not any(params[k] for k in ("nx", "ny", "nz"))):
        return dict(**result, status="Invalid", inaccessible="Invalid")
    faces = [[area, reflect(params,center), reflect(params,normal,True) if normal else None]
             for area,center,normal in source["faces"]]
    props = source["measure"]
    holes = props["holes"].copy() if keep else []
    # Only vertical full-circle cylinders occur in OPW2's auxiliary XY list.
    axis = reflect(params,[0,0,1],True)
    if abs(axis[2]) >= 1 - 1e-12:
        for x,y,r in props["holes"]:
            holes.append([*reflect(params,[x,y,0])[:2],r])
    measure = {key:props[key]*(1+keep) for key in ("faces","edges","solids","volume")}
    measure.update(valid=True, holes=sorted(holes))
    history = dict(deleted=False, retained=keep, modified=1-keep, generated=keep)
    return dict(**result, status="Shape", measure=measure, image_faces=faces, each_member=history)


def fixtures(write=False):
    cases = sorted((FOLDER/"cases").glob("*.json"))
    if not cases:
        raise ValueError("No cases")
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
