"""Analytical half-space intersection for drafted convex prisms. No CAD imports."""

import argparse
import json
from math import dist, fsum, hypot, radians, tan
from pathlib import Path


FOLDER = Path(__file__).resolve().parent
PORTS = {"dx": "scalar", "dy": "scalar", "dz": "scalar", "angle": "angle"}
TOLERANCE = {"length_mm": 1e-7, "area_mm2": 1e-7, "volume_mm3": 1e-7,
             "normal_component": 1e-10, "default": 0}


class Refusal(Exception):
    """The input fails a schema or geometric condition."""


def require(condition):
    if not condition:
        raise Refusal


def dot(a, b):
    return fsum(x*y for x, y in zip(a, b, strict=True))


def cross(a, b):
    return [a[1]*b[2]-a[2]*b[1], a[2]*b[0]-a[0]*b[2], a[0]*b[1]-a[1]*b[0]]


def diff(q, p):
    return [x-y for x, y in zip(q, p, strict=True)]


def unit(vector):
    length = hypot(*vector)
    require(length > 0)
    return [v/length for v in vector]


def intersection(p, q, r):
    # Solve the three incident plane equations n.x = c by Cramer's rule.
    (a, x), (b, y), (c, z) = p, q, r
    det = dot(a, cross(b, c))
    require(abs(det) > 1e-12)
    return [(x*u+y*v+z*w)/det for u, v, w in
            zip(cross(b, c), cross(c, a), cross(a, b), strict=True)]


def outline(profile, height):
    # Support planes of the source prism, face boundaries and edge identities.
    k = len(profile)
    cycle = list(range(k))
    planes = {"bottom": ([0, 0, -1], 0), "top": ([0, 0, 1], height)}
    loops = {"bottom": cycle[::-1], "top": [i+k for i in cycle]}
    edges = {}
    for i, p in enumerate(profile):
        j = (i+1) % k
        q = profile[j]
        n = unit([q[1]-p[1], p[0]-q[0], 0])
        planes[f"side{i}"] = (n, dot(n, [*p, 0]))
        loops[f"side{i}"] = [i, j, j+k, i+k]
        edges[f"bottom-edge{i}"] = [i, j]
        edges[f"top-edge{i}"] = [i+k, j+k]
        edges[f"rise{i}"] = [i, i+k]
    return planes, loops, edges


def polygon(poly, normal):
    # Fan triangles give signed area and the first moments of each planar face.
    p = poly[0]
    areas, centers = [], []
    for q, r in zip(poly[1:-1], poly[2:], strict=True):
        areas.append(dot(normal, cross(diff(q, p), diff(r, p))) / 2)
        centers.append([(x+y+z)/3 for x, y, z in zip(p, q, r, strict=True)])
    require(min(areas) > 1e-12)
    area = fsum(areas)
    center = [fsum(a*c[i] for a, c in zip(areas, centers, strict=True))/area for i in range(3)]
    return [area, center, normal]


def solid(planes, loops, edges):
    k = len(planes)-2
    pts = [intersection(planes[cap], planes[f"side{(i-1)%k}"], planes[f"side{i}"])
           for cap in ("bottom", "top") for i in range(k)]
    # Only topology-preserving solutions are in scope.
    for p in pts:
        require(all(dot(n, p) <= c+1e-10 for n, c in planes.values()))
    faces = {name: polygon([pts[i] for i in loop], planes[name][0]) for name, loop in loops.items()}
    segments = {}
    for key, (i, j) in edges.items():
        p, q = pts[i], pts[j]
        length = dist(p, q)
        require(length > 1e-7)
        segments[key] = [length, [(x+y)/2 for x, y in zip(p, q, strict=True)]]
    # Signed pyramid volumes about the origin are translation independent in sum.
    volume = fsum(area*dot(center, normal) for area, center, normal in faces.values())/3
    require(volume > 0)
    return pts, dict(measure=dict(volume=volume, valid=True, solids=1, faces=len(faces),
                                  edges=len(edges)), faces=faces, edges=segments)


def tilted(op, planes, loops, edges, points, stock):
    require(op["owner"] == "opus.occt" and op["kind"] == "opus.draft")
    require(op["version"] == 1 and op.get("ports", PORTS) == PORTS)
    args = op["parameters"]
    require(set(args) == set(PORTS) | {"faces", "neutral"})
    require(all(type(args[k]) in (int, float) for k in PORTS))
    faces, neutral = args["faces"], args["neutral"]
    require(all(isinstance(f, str) and f in planes for f in faces))
    require(1 <= len(faces) <= 256 and len(faces) == len(set(faces)))
    require(isinstance(neutral, str))
    axis = unit([args[k] for k in ("dx", "dy", "dz")])
    angle = radians(args["angle"])
    # The first version explicitly refuses an angle at or below 0.0001 radians.
    require(abs(angle) > 1e-4 and abs(args["angle"]) < 90)
    if neutral in planes:
        normal, c = planes[neutral]
        require(abs(abs(dot(axis, normal))-1) < 1e-12)
        t = c*dot(axis, normal)
    else:
        require(neutral in edges and all(set(edges[neutral]) <= set(loops[f]) for f in faces))
        p, q = [points[i] for i in edges[neutral]]
        t = dot(axis, p)
        require(abs(t-dot(axis, q)) < 1e-12)
    level = [dot(axis, p)-t for p in points]
    fixed = [key for key, (i, j) in edges.items() if max(abs(level[i]), abs(level[j])) < 1e-12]
    result = planes.copy()
    probes = []
    for wall in faces:
        n, c = planes[wall]
        require(abs(dot(axis, n)) < 1e-12)
        # Positive signed displacement at height h is toward the interior.
        # n.x <= c becomes n.x + tan(a)*(axis.x - t) <= c.
        slope = tan(angle)
        tilted_normal = [u+slope*v for u, v in zip(n, axis, strict=True)]
        result[wall] = (unit(tilted_normal), (c+slope*t)/hypot(*tilted_normal))
        parallels = {key: level[i] for key, (i, j) in edges.items()
                     if i in loops[wall] and j in loops[wall] and abs(level[i]-level[j]) < 1e-12}
        hinge = [key for key in fixed if key in parallels]
        require(len(hinge) == 1)
        far = max(parallels, key=lambda key: abs(parallels[key]))
        require(abs(parallels[far]) > 1e-7)
        probes.append(dict(face=wall, hinge=hinge[0], far=far, shift_mm=parallels[far]*tan(angle)))
    vertices, body = solid(result, loops, edges)
    for key in fixed:
        require(all(dist(points[i], vertices[i]) < 1e-10 for i in edges[key]))
        require(abs(stock["edges"][key][0]-body["edges"][key][0]) < 1e-10)
    return dict(body=body, neutral_edges=fixed, probes=probes)


def oracle(case):
    doc, op = case["source"], case["operation"]
    planes, loops, edges = outline(doc["profile"], doc["height"])
    points, stock = solid(planes, loops, edges)
    answer = dict(source=stock, absolute_tolerance=TOLERANCE)
    try:
        require(op["parent"] == doc["id"])
        result = tilted(op, planes, loops, edges, points, stock)
    except Refusal:
        answer.update(status="Invalid", inaccessible="Invalid")
    else:
        answer.update(status="Shape", **result)
    return answer


def same(a, b):
    # libm can differ in the last bits between Windows and Linux. Compare
    # regenerated numbers with a tighter bound than the contract itself.
    if type(a) is not type(b):
        return False
    if isinstance(a, float):
        return abs(a-b) <= 5e-14 * max(1, abs(a))
    if isinstance(a, list):
        return len(a) == len(b) and all(same(x, y) for x, y in zip(a, b, strict=True))
    if isinstance(a, dict):
        return a.keys() == b.keys() and all(same(a[k], b[k]) for k in a)
    return a == b


def fixtures(write=False):
    paths = sorted((FOLDER/"cases").glob("*.json"))
    if not paths:
        raise ValueError("No cases")
    if write:
        (FOLDER/"expected").mkdir(exist_ok=True)
    for path in paths:
        expected = FOLDER/"expected"/path.name
        values = oracle(json.loads(path.read_bytes()))
        if write:
            with expected.open("x", encoding="utf-8", newline="\n") as out:
                out.write(json.dumps(values, indent=2, allow_nan=False)+"\n")
        saved = json.loads(expected.read_bytes())
        if saved["absolute_tolerance"] != TOLERANCE or not same(saved, values):
            raise ValueError(f"{path.name}: expectation differs from independent analytic oracle")
    if {p.name for p in paths} != {p.name for p in (FOLDER/"expected").glob("*.json")}:
        raise ValueError("Case and expectation sets differ")
    return paths


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--write", action="store_true", help="Only create expectations in a fresh directory")
    print("Validated", len(fixtures(cli.parse_args().write)), "analytic fixtures")
