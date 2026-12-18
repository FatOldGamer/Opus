"""Section moments, prismoidal volume and ruled patch integrals. No CAD imports."""

import argparse
import json
import math
from pathlib import Path


FOLDER = Path(__file__).resolve().parent
TOLERANCE = {"length_mm": 1e-7, "area_mm2": 1e-7, "volume_mm3": 1e-7,
             "normal_component": 1e-10, "default": 0}


class Refusal(Exception):
    """The input fails a geometric or schema condition."""


def require(condition):
    if not condition:
        raise Refusal


def pairs(points):
    return list(zip(points, points[1:] + points[:1], strict=True))


def blend(a, b, t=0.5):
    return [(1-t)*x + t*y for x, y in zip(a, b, strict=True)]


def sub(a, b):
    return [x-y for x, y in zip(a, b, strict=True)]


def det(a, b):
    return a[0]*b[1] - a[1]*b[0]


def crosses(first, second):
    def opposite(edge, segment):
        a, b = edge
        x, y = [det(sub(b, a), sub(p, a)) for p in segment]
        return x*y < 0
    return opposite(first, second) and opposite(second, first)


def section(points):
    require(3 <= len(points) <= 256)
    require(all(len(p) == 3 and all(type(x) in (float, int) and math.isfinite(x) for x in p)
                for p in points))
    require(len({tuple(p) for p in points}) == len(points))
    z = points[0][2]
    require(all(p[2] == z for p in points))
    edges = pairs(points)
    require(not any(crosses(e, f) for i, e in enumerate(edges) for f in edges[i+1:]))
    twice = math.fsum(det(a, b) for a, b in edges)
    require(twice > 0)
    center = [math.fsum(det(a, b)*(a[k]+b[k]) for a, b in edges)/(3*twice) for k in (0, 1)]
    return dict(area=twice/2, center=[*center, z],
                edges=[[math.dist(a, b), blend(a, b)] for a, b in edges])


# Gauss-Legendre on [0,1]. For a planar trapezoid the integrands are polynomials
# of degree at most two per parameter. For the one slightly skewed patch case,
# check convergence by integration with both orders.
def nodes(order):
    roots = {
        4: [(0.3399810435848563, 0.6521451548625461), (0.8611363115940526, 0.3478548451374539)],
        8: [(0.1834346424956498, 0.3626837833783620), (0.5255324099163290, 0.3137066458778873),
            (0.7966664774136267, 0.2223810344533745), (0.9602898564975363, 0.1012285362903763)],
    }
    return [((1+sign*x)/2, w/2) for x, w in roots[order] for sign in (-1, 1)]


def wall(bottom, top):
    a, b = bottom
    c, d = top

    def integrate(rule):
        masses, moments = [], [[], [], []]
        for u, wu in rule:
            p, q = blend(a, b, u), blend(c, d, u)
            i, j, k = sub(q, p)
            for v, wv in rule:
                # Norm of the cross product of the two patch derivatives.
                x, y, z = blend(sub(b, a), sub(d, c), v)
                mass = wu*wv*math.hypot(j*z-k*y, k*x-i*z, i*y-j*x)
                masses.append(mass)
                for axis, value in enumerate(blend(p, q, v)):
                    moments[axis].append(mass*value)
        area = math.fsum(masses)
        return [area, *(math.fsum(row)/area for row in moments)]

    low, high = integrate(nodes(4)), integrate(nodes(8))
    if math.dist(low, high) > 1e-10:
        raise ValueError("Insufficient quadrature accuracy for this fixture")
    return [high[0], high[1:]]


def geometry(rows):
    require(2 <= len(rows) <= 32)
    n, m = len(rows[0]), len(rows)-1
    require(all(len(row) == n for row in rows))
    sections = [section(row) for row in rows]
    sections[0]["normal"] = [0, 0, -1]
    sections[-1]["normal"] = [0, 0, 1]
    walls = [[] for _ in range(n)]
    trajectories = [[] for _ in range(n)]
    midpoints, volumes = [], []
    for j, (lower, upper) in enumerate(zip(rows, rows[1:])):
        h = upper[0][2] - lower[0][2]
        require(h > 0)
        rails = list(zip(lower, upper, strict=True))
        mid = section([blend(a, b) for a, b in rails])
        midpoints.append(mid)
        # Area is quadratic in the local height fraction, even for skewed rails.
        volumes.append(h*(sections[j]["area"] + 4*mid["area"] + sections[j+1]["area"])/6)
        for i, (a, b) in enumerate(rails):
            trajectories[i].append([math.dist(a, b), blend(a, b)])
        for i, (bottom, top) in enumerate(zip(pairs(lower), pairs(upper), strict=True)):
            # Opposite parallel sides force zero width at some height, not
            # necessarily at the middle station.
            f, g = sub(*bottom), sub(*top)
            require(det(f, g) != 0 or f[0]*g[0]+f[1]*g[1] > 0)
            walls[i].append(wall(bottom, top))
    return dict(measure=dict(volume=math.fsum(volumes), valid=True, solids=1, faces=2+n*m,
                             edges=n*(2*m+1), vertices=n*(m+1)),
                sections=sections, midpoints=midpoints, walls=walls, trajectories=trajectories)


def rounded(x):
    if isinstance(x, float):
        return round(x, 10) or 0.0
    if isinstance(x, list):
        return [rounded(v) for v in x]
    if isinstance(x, dict):
        return {k:rounded(v) for k, v in x.items()}
    return x


def oracle(case):
    op = case["operation"]
    try:
        require(op["owner"] == "opus.occt" and op["kind"] == "opus.loft")
        require(op["version"] == 1 and op["parent"] is None and op.get("ports", {}) == {})
        require(set(op["parameters"]) == {"sections"})
        full = geometry(op["parameters"]["sections"])
    except Refusal:
        return dict(status="Invalid", inaccessible="Invalid", absolute_tolerance=TOLERANCE)
    return rounded(dict(status="Shape", full=full, absolute_tolerance=TOLERANCE))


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
    cli.add_argument("--write", action="store_true", help="Only create expectations in a fresh directory")
    print("Validated", len(fixtures(cli.parse_args().write)), "analytic fixtures")
