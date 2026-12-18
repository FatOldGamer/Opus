"""Analytical sweep fixtures using polygon moments and exact path integrals.

No imports from Opus or a CAD kernel. Only the geometries in the test corpus
are classified here, not general solid intersections.
"""
import argparse
import json
import math
from pathlib import Path


FOLDER = Path(__file__).resolve().parent
TOLERANCE = {"length_mm": 1e-7, "area_mm2": 1e-7, "volume_mm3": 1e-7,
             "normal_component": 1e-10, "default": 0}


def dot(a, b):
    return sum(x*y for x, y in zip(a, b, strict=True))


def cross(a, b):
    x, y, z = a
    u, v, w = b
    return [y*w-z*v, z*u-x*w, x*v-y*u]


def add(*args):
    return [sum(c) for c in zip(*args, strict=True)]


def scale(k, p):
    return [k*x for x in p]


def sub(a, b):
    return add(a, scale(-1, b))


class Refusal(Exception):
    """The input fails a geometric or schema condition."""


def require(condition):
    if not condition:
        raise Refusal


def unit(a):
    norm = math.hypot(*a)
    require(norm > 0)
    return scale(1/norm, a)


def pairs(points):
    return list(zip(points, points[1:]+points[:1], strict=True))


def determinant(a, b):
    return a[0]*b[1] - a[1]*b[0]


def crosses(first, second):
    # Proper crossing of two segments in the same plane.
    def opposite(edge, segment):
        a,b = edge
        sides = [determinant(sub(b,a), sub(p,a)) for p in segment]
        return sides[0]*sides[1] < 0
    return opposite(first,second) and opposite(second,first)


def profile_moments(profile):
    require(3 <= len(profile) <= 256)
    require(len({tuple(p) for p in profile}) == len(profile))
    edges = pairs(profile)
    require(not any(crosses(e,f) for i,e in enumerate(edges) for f in edges[i+1:]))
    twice = sum(determinant(a,b) for a,b in edges)
    require(twice > 0)
    first = add(*(scale(determinant(a,b),add(a,b)) for a,b in edges))
    return twice/2, scale(1/(3*twice), first)


class Span:
    def __init__(self, points):
        require(len(points) in (2,3))
        self.points = points
        self.start, self.end = points[0], points[-1]
        chord = sub(self.end,self.start)
        self.arc = len(points)==3
        if not self.arc:
            self.tangent = self.final = unit(chord)
            self.length = math.hypot(*chord)
            return
        a, b = sub(points[1], self.start), chord
        c = cross(a,b)
        self.axis = unit(c)
        # In a local chord basis the circle centre has abscissa |b|/2.
        # Equidistance to the via point determines its signed height.
        perp = cross(self.axis,unit(b))
        height = (dot(a,a)-dot(a,b))/(2*dot(perp,a))
        center = add(scale(0.5,b),scale(height,perp))
        self.center = add(self.start,center)
        self.radius = math.hypot(*center)
        self.radial = unit(scale(-1,center))
        self.tangent = cross(self.axis,self.radial)
        last = unit(sub(self.end,self.center))
        self.final = cross(self.axis,last)
        self.angle = math.atan2(dot(self.tangent,last), dot(self.radial,last)) % math.tau
        self.length = self.radius*self.angle
        mid = self.direction(0.5)
        self.mean = scale(2*math.sin(self.angle/2)/self.angle,mid)

    def direction(self, f):
        t = self.angle*f
        return add(scale(math.cos(t),self.radial),scale(math.sin(t),self.tangent))

    def point(self, f):
        if self.arc:
            return add(self.center,scale(self.radius,self.direction(f)))
        return add(self.start,scale(f,sub(self.end,self.start)))

    def transport(self, direction):
        if not self.arc:
            return direction
        # The binormal stays fixed. The radial vector follows the path.
        return add(scale(dot(self.axis,direction),self.axis),
                   scale(dot(self.radial,direction),self.direction(1)))

    def radial_height(self, p):
        v = sub(p,self.center)
        r = dot(self.radial,v)
        require(r > TOLERANCE["length_mm"])  # no fold or contact with the axis
        return r, dot(self.axis,v)

    def mean_point(self, r, h):
        return add(self.center,scale(r,self.mean),scale(h,self.axis))

    def travel(self, p):
        if not self.arc:
            return [self.length,add(p,scale(0.5,sub(self.end,self.start)))]
        r,h = self.radial_height(p)
        return [r*self.angle,self.mean_point(r,h)]

    def wall(self, a, b):
        length = math.dist(a,b)
        if not self.arc:
            return [length*self.length,self.travel(scale(0.5,add(a,b)))[1]]
        # For a profile line, both radius and axial height vary linearly.
        # Integrate the area element r ds dθ, then r² and r*h for its centroid.
        r,h = self.radial_height(a)
        q,k = self.radial_height(b)
        avg = (r+q)/2
        radial = (r*r+r*q+q*q)/(3*avg)
        height = (2*r*h+r*k+q*h+2*q*k)/(6*avg)
        return [length*self.angle*avg,self.mean_point(radial,height)]


def spans(path):
    require(1 <= len(path) <= 32)
    route = [Span(span) for span in path]
    for first, second in zip(route, route[1:]):
        require(math.dist(first.end, second.start) <= TOLERANCE["length_mm"])
        require(math.dist(first.final, second.tangent) <= TOLERANCE["normal_component"])
    require(math.dist(route[0].start,route[-1].end) > TOLERANCE["length_mm"])
    axes = [s.axis for s in route if s.arc]
    if axes:
        normal = axes[0]
        require(all(abs(dot(v,normal)) > 1-1e-10 for v in axes))
        require(all(abs(dot(s.tangent,normal)) <= 1e-10 for s in route))
        # The explicit crossing case has intersecting straight portions.
        u,v = route[0].tangent,cross(normal,route[0].tangent)
        lines = [[[dot(p,u),dot(p,v)] for p in s.points] for s in route if not s.arc]
        require(not any(crosses(e,f) for i,e in enumerate(lines) for f in lines[i+1:]))
    return route


def half_path(route):
    remaining = sum(s.length for s in route)/2
    path = []
    for span in route:
        if remaining + 1e-9 >= span.length:
            path.append(span.points)
            remaining -= span.length
            if remaining <= 1e-9:
                break
        else:
            f = remaining/span.length
            fractions = (f/2,f) if span.arc else (f,)
            path.append([span.start,*(span.point(t) for t in fractions)])
            break
    return path


def section(profile, center, origin, xdir, tangent):
    ydir = cross(tangent,xdir)

    def point(uv):
        return add(origin,scale(uv[0],xdir),scale(uv[1],ydir))

    corners = [point(p) for p in profile]
    edges = [[math.dist(a,b),scale(0.5,add(a,b))] for a,b in pairs(corners)]
    return dict(center=point(center),normal=tangent,edges=edges),corners


def geometry(profile, x_axis, route):
    area, center = profile_moments(profile)
    n,m = len(profile),len(route)
    xdir = unit(x_axis)
    require(abs(dot(xdir, route[0].tangent)) <= TOLERANCE["normal_component"])
    first,previous = section(profile,center,route[0].start,xdir,route[0].tangent)
    first["normal"] = scale(-1,first["normal"])
    sections = [first]
    walls = [[] for _ in profile]
    trajectories = [[] for _ in profile]
    volume = 0
    for span in route:
        # Pappus' theorem. The profile origin need not be its centroid.
        distance, _ = span.travel(sections[-1]["center"])
        volume += area*distance
        for i,(a,b) in enumerate(pairs(previous)):
            trajectories[i].append(span.travel(a))
            walls[i].append(span.wall(a,b))
        xdir = span.transport(xdir)
        last,previous = section(profile,center,span.end,xdir,span.final)
        sections.append(last)
    return dict(measure=dict(volume=volume,valid=True,solids=1,faces=2+n*m,
                             edges=n*(2*m+1),vertices=n*(m+1)),
                area=area,sections=sections,walls=walls,trajectories=trajectories)


def rounded(x):
    # Keep fixture text and replay requests stable across libm variants.
    if isinstance(x,float):
        return round(x,11) or 0.0
    if isinstance(x,list):
        return [rounded(v) for v in x]
    if isinstance(x,dict):
        return {k:rounded(v) for k,v in x.items()}
    return x


def oracle(case):
    op = case["operation"]
    try:
        require(op["owner"] == "opus.occt" and op["kind"] == "opus.sweep")
        require(op["version"] == 1 and op["parent"] is None and op.get("x_unit","scalar")=="scalar")
        args = op["parameters"]
        route = spans(args["path"])
        x_axis = [args[k] for k in ("xx","xy","xz")]
        full = geometry(args["profile"],x_axis,route)
    except Refusal:
        return dict(status="Invalid", inaccessible="Invalid", absolute_tolerance=TOLERANCE)
    prefix = half_path(route)
    half = geometry(args["profile"],x_axis,spans(prefix))
    return rounded(dict(status="Shape",full=full,half=half,half_path=prefix,absolute_tolerance=TOLERANCE))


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
