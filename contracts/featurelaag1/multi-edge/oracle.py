"""Section moments of simultaneous edge treatments. No CAD or product imports."""

import json
import math
from pathlib import Path


CASES = Path(__file__).with_name("cases.json")
FRONT, BACK, LEFT = "top:A→B", "top:C→D", "top:D→A"
TERMS = 20


def moments(rounding):
    """For x=u/a and y=v/b return moments of 1, y and y dx in section parameter."""
    if not rounding:
        def line(n):
            return 1 / (n + 1)

        def height(n):
            return 1 / ((n + 1) * (n + 2))

        return line, height, height
    # x=1-cos(t), y=1-sin(t), dx=sin(t)dt. Integrate d(x^n sin(t))
    # from 0 to pi/2. The large-n moments are used only with weights <=4^-n/2.
    arc = [math.pi / 2]
    for n in range(2 * TERMS + 2):
        arc.append(((2 * n + 1) * arc[n] - 1) / (n + 1))

    def height(n):
        return arc[n] - 1 / (n + 1)

    def strip(n):
        return 1 / (n + 1) - 2 * arc[n + 1] + arc[n + 2]

    return arc.__getitem__, height, strip


def cylinder_moment(moment, q, power):
    """Integral of x^power sqrt(1-q x²), with the requested moment weight."""
    if not 0 < q <= 0.25:
        raise ValueError("outside the certified binomial-series range")
    values = [moment(power)]
    coefficient = 1
    for k in range(1, TERMS + 1):
        coefficient *= q * (k - 1.5) / k
        values.append(coefficient * moment(2 * k + power))
    return math.fsum(values)


def fragment(block, edge, a, b, rounding, corner, hole, right):
    """s runs along the edge, u into the cap, v into the side (all in mm)."""
    length, depth, height = block
    cap, side = edge.split(":")
    extent = depth if edge == LEFT else length

    def point(s, u, v):
        if right:
            s = extent - s
        z = height - v if cap == "top" else v
        if edge == LEFT:
            return [u, s, z]
        if side not in ("A→B", "C→D"):
            raise ValueError(edge)
        return [s, u if side == "A→B" else depth - u, z]

    def contact(u, v):
        lo = u if corner else 0
        hi = extent / 2 - math.sqrt(hole * hole - u * u) if hole else extent
        return dict(length_mm=hi - lo, centre_mm=point((lo + hi) / 2, u, v))

    arc, level, volume = moments(rounding)
    if hole:
        # From either end to the cylindrical cut, s in [0, L/2 - sqrt(R²-u²)].
        half = extent / 2
        q = (a / hole) ** 2

        def span(moment, n=0):
            return half * moment(n) - hole * cylinder_moment(moment, q, n)

        s_moment = ((half * half + hole * hole) * arc(0) - a * a * arc(2)
                    - 2 * half * hole * cylinder_moment(arc, q, 0)) / 2
    else:
        # At a square corner the nearer edge owns the strip, s in [u, L].
        start = a if corner else 0

        def span(moment, n=0):
            return extent * moment(n) - start * moment(n + 1)

        s_moment = (extent * extent * arc(0) - start * start * arc(2)) / 2
    weight = span(arc)
    centre = point(s_moment / weight, a * span(arc, 1) / weight, b * span(level) / weight)
    area = (a if rounding else math.sqrt(a * a + b * b)) * weight
    face = dict(lines=[contact(a, 0), contact(0, b)], centre_mm=centre, area_mm2=area,
                radius_mm=a if rounding else None)
    return face, a * b * span(volume)


def expected(request, case):
    block = request["block_mm"]
    first, second = case["first_mm"], case["second_mm"]
    edges = [item["edge"] for item in case["edges"]]
    kind = case["kind"]
    refused = f"feature.{kind}.refused"

    def reject(code, permitted):
        return dict(status="reject", finishes={}, code=code, diagnostic_edges=permitted)

    if case.get("replaced"):
        return reject("ProvenanceChanged", [None, *edges])
    if first <= 0 or first >= block[2]:
        return reject(refused, [None, *edges])
    for item in case["edges"]:
        cap, side = item["edge"].split(":")
        if item["support"] not in (None, cap, "swept:" + side):
            return reject(refused, [item["edge"]])
    radius = request["notch_diameter_mm"] / 2 if case.get("notch") else 0
    stock = math.prod(block) - math.pi * radius * radius * block[2] / 2
    corner = set(edges) == {FRONT, LEFT}
    rounding = kind == "fillet"
    finishes, removed = {}, []
    for item in case["edges"]:
        edge, support = item["edge"], item["support"]
        a, b = first, second if second is not None else first
        if support and support.startswith("swept:"):
            a, b = b, a
        hole = radius if edge == FRONT else 0
        faces = []
        for right in ([False, True] if hole else [False]):
            face, delta = fragment(block, edge, a, b, rounding, corner, hole, right)
            faces.append(face)
            removed.append(delta)
        finishes[edge] = dict(origin=[request["command"], edge, "transition"],
                              support=support, fragments=faces)
    return dict(status="publish", finishes=finishes, final_mm3=stock - math.fsum(removed))


def calculate(request):
    results = {name: expected(request, case) for name, case in request["cases"].items()}
    # Check the corner overlap by a second, depth-wise partition of the solid.
    width, depth, _ = request["block_mm"]
    for kind in ("fillet", "chamfer"):
        name = kind + "-corner"
        size = request["cases"][name]["first_mm"]
        rounding = kind == "fillet"
        area = size ** 2 * (1 - math.pi / 4 if rounding else 1 / 2)
        overlap = size ** 3 * (5 / 3 - math.pi / 2 if rounding else 1 / 3)
        volume = math.prod(request["block_mm"]) - (width + depth) * area + overlap
        if abs(volume - results[name]["final_mm3"]) > 1e-10:
            raise ValueError("inconsistent corner integral")
    return results


if __name__ == "__main__":
    print(json.dumps(calculate(json.loads(CASES.read_bytes())), indent=2, allow_nan=False))
