"""Analytical half-space intersection for sharp offsets and spherical dilation of boxes. No CAD imports."""

import argparse
import json
from math import dist, fsum, hypot, pi
from pathlib import Path


FOLDER = Path(__file__).resolve().parent
PORTS = {"distance": "length", "round": "scalar"}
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


def move(point, normals, step):
    return [x + step*fsum(v[i] for v in normals) for i, x in enumerate(point)]


def dilation(d, planes, loops, edges, points, stock):
    # Minkowski sum with a ball. A rectangular box gives six slabs, twelve
    # quarter cylinders, and eight spherical octants, with disjoint interiors.
    require(len(planes) == 6 and d > 0)

    def normals_at(*vertices):
        normals = [planes[key][0] for key, loop in loops.items() if set(vertices) <= set(loop)]
        require(len(normals) == 4-len(vertices))
        require(all(abs(dot(v, w)) < 1e-12 for j, v in enumerate(normals) for w in normals[:j]))
        return normals

    faces = {k: [area, move(p, [n], d), n] for k, (area, p, n) in stock["faces"].items()}
    borders, curved = {}, {}
    for key, (i, j) in edges.items():
        normals = normals_at(i, j)
        length, mid = stock["edges"][key]
        axis = unit(diff(points[j], points[i]))
        # Mean radial displacement in each normal direction for a quarter arc.
        center = move(mid, normals, 2*d/pi)
        curved["round:"+key] = [pi*d*length/2, center, d, axis]
        for side, n in enumerate(normals):
            borders[f"{key}-line{side}"] = [length, move(mid, [n], d)]
        for end in (i, j):
            borders[f"{key}-arc{end}"] = [pi*d/2, move(points[end], normals, 2*d/pi)]
    for i, p in enumerate(points):
        # The surface centroid of an octant is d/2 along each outward normal.
        curved[f"corner:{i}"] = [pi*d*d/2, move(p, normals_at(i), d/2), d, [0, 0, 0]]
    slabs = d * fsum(area for area, _, _ in faces.values())
    rolls = pi*d*d/4 * fsum(length for length, _ in stock["edges"].values())
    volume = stock["measure"]["volume"] + slabs + rolls + 4*pi*d**3/3
    return dict(measure=dict(volume=volume, valid=True, solids=1, faces=len(faces)+len(curved),
                             edges=len(borders)), faces=faces, edges=borders, curved=curved)


def offset(op, planes, loops, edges, points, stock):
    require(op["owner"] == "opus.occt" and op["kind"] == "opus.offset")
    require(op["version"] == 1 and op.get("ports", PORTS) == PORTS)
    args = op["parameters"]
    require(set(args) == set(PORTS))
    require(all(type(args[k]) in (int, float) for k in PORTS))
    d, rounded = args["distance"], args["round"]
    require(abs(d) > 1e-7 and rounded in (0, 1))
    displaced = {key: (n, c+d) for key, (n, c) in planes.items()}
    if d > 0 and rounded:
        body = dilation(d, planes, loops, edges, points, stock)
    else:
        # The erosion of a convex prism has no exposed cylindrical bands.
        _, body = solid(displaced, loops, edges)
    # Opposite supporting planes measure spans in the local frame of the box.
    spans = {}
    if len(planes) == 6:
        for a, b in [("side1", "side3"), ("side2", "side0"), ("top", "bottom")]:
            n, c = displaced[a]
            m, e = displaced[b]
            require(abs(dot(n, m)+1) < 1e-12)
            spans[a+"/"+b] = c+e
    return dict(body=body, distance_mm=d, spans_mm=spans)


def oracle(case):
    doc, op = case["source"], case["operation"]
    planes, loops, edges = outline(doc["profile"], doc["height"])
    points, stock = solid(planes, loops, edges)
    stock['points'] = points
    answer = dict(source=stock, absolute_tolerance=TOLERANCE)
    try:
        require(op["parent"] == doc["id"])
        result = offset(op, planes, loops, edges, points, stock)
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
