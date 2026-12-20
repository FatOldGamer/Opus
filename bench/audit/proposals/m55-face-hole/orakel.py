"""Neutral radial and planar hole examples. No product dependencies."""
from __future__ import annotations

import json
import math
import sys
from pathlib import Path


def radial(R: float, r: float, depth: float | None) -> tuple[float, float]:
    """Removal and new wall area. Positive depth from the nominal surface."""
    assert 0 < 2 * r <= R
    if depth is not None:
        assert R - math.sqrt(R * R - r * r) < depth < R
    q = (r / R) ** 2

    def mean(k: int) -> float:
        # Mean sag / R. k = 2 for a disk, k = 0 for its circumference.
        term = q * 0.5 / (2 + k)
        terms = [term]
        for n in range(2, 33):
            term *= q * (2*n - 3) * (2*n - 1) / (2*n * (2*n + k))
            terms.append(term)
        assert term * q / (1 - q) < 1e-18
        sag = R * math.fsum(terms)
        return depth - sag if depth is not None else 2 * (R - sag)

    return math.pi * r**2 * mean(2), 2 * math.pi * r * mean(0)


def integrate(R: float, r: float, depth: float | None, steps: int) -> tuple[float, float]:
    """Independent midpoints over a quadrant of the hole. y = r sin(t)."""
    h = math.pi / (2 * steps)
    angles = [(j + 0.5) * h for j in range(steps)]
    x = [math.sqrt(R*R - (r * math.sin(t))**2) for t in angles]
    lengths = [2*v if depth is None else v - (R - depth) for v in x]
    volume = 4 * h * math.fsum(l * (r * math.cos(t))**2 for l, t in zip(lengths, angles))
    area = 4 * h * r * math.fsum(lengths)
    return volume, area


BASE = Path(__file__).resolve().parent
SIDES = {
    # Dimension normal to the selected plane and inward sense.
    "front": (1, 1),
    "back": (1, -1),
    "right": (0, -1),
    "left": (0, 1),
    "top": (2, -1),
    "bottom": (2, 1),
}


def predict(data, row):
    body = data["bodies"][row["body"]]
    face = row["support"]
    r = row["diameter_mm"] / 2
    depth = row["end"].get("depth_mm")
    assert row["end"]["kind"] == ("through" if depth is None else "blind")
    valid = {}
    centres = row["centres_mm"]
    assert centres and r > 0
    assert len({c["id"] for c in centres}) == len(centres)
    # This oracle applies to disjoint bores only. Do not extrapolate to
    # intersecting tools or partial circular bottoms.
    for i, centre in enumerate(centres):
        p = centre["at"]
        for prior in centres[:i]:
            if face == "mantle":
                # Different normals may cross. Separate the axial intervals.
                assert abs(prior["at"][2] - p[2]) > 2*r
            else:
                # Parallel tools on the same plane. Either in-plane axis counts.
                assert math.dist(prior["at"], p) > 2*r
        if face == "removed":
            return reject()
        if depth is not None and depth <= 0:
            return reject()
        if face == "mantle":
            assert body["operation"] == "revolve" and body["axis"] == "Z"
            R, height = body["radius_mm"], body["height_mm"]
            stock = math.pi * R**2 * height
            x, y, z = p
            if x*x + y*y != R*R or not 0 < z < height:
                return reject()
            assert r < z < height - r
            along = [-x/R, -y/R, 0]
            travel = 2*R if depth is None else depth
            cut, wall = radial(R, r, depth)
            for resolution in (256, 1024):
                v2, a2 = integrate(R, r, depth, resolution)
                assert abs(cut - v2) < 1e-10 and abs(wall - a2) < 1e-10
        else:
            assert body["operation"] == "extrude"
            width, length = body["profile"]["C"]
            assert body["profile"] == {
                "A": [0, 0], "B": [width, 0], "C": [width, length], "D": [0, length]
            }
            size = [width, length, body["height_mm"]]
            stock = math.prod(size)
            j, inward = SIDES[face]
            if p[j] != (0 if inward == 1 else size[j]):
                return reject()
            for a in range(3):
                if a != j:
                    if not 0 < p[a] < size[a]:
                        return reject()
                    assert r < p[a] < size[a] - r
            assert depth is None or depth < size[j]
            along = [0, 0, 0]
            along[j] = inward
            travel = size[j] if depth is None else depth
            cut, wall = math.pi*r*r*travel, 2*math.pi*r*travel
        assert abs(math.hypot(*along) - 1) < 1e-14
        key = centre["id"]
        end = [c + travel*a for c, a in zip(p, along)]
        valid[key] = dict(
            entry_mm=p,
            inward=along,
            end_mm=end,
            removed_mm3=cut,
            wall=dict(identity=[data["command"], key, "wall"], area_mm2=wall),
            floor=None if depth is None else dict(
                identity=[data["command"], key, "floor"], area_mm2=math.pi*r*r, centre_mm=end
            ),
        )
    return dict(status="publish", holes=valid,
                final_mm3=stock - math.fsum(v["removed_mm3"] for v in valid.values()))


def reject():
    return dict(status="reject", previous_revision_unchanged=True, holes={})


def calculate():
    data = json.loads((BASE / "cases.json").read_bytes())
    result = {k: predict(data, row) for k, row in data["cases"].items()}
    assert len(result) == 27 and sum(x["status"] == "reject" for x in result.values()) == 6
    for side in SIDES:
        hole = result[side+"-blind"]["holes"]["p"]
        assert abs(hole["removed_mm3"] - 20*math.pi) < 1e-12
        assert result[side+"-through"]["holes"]["p"]["floor"] is None
    original = result["two-front"]
    moved = result["two-front-moved"]
    assert result["two-front-reordered"] == original
    assert original["holes"]["a"] == moved["holes"]["a"]
    assert original["holes"]["b"]["entry_mm"] != moved["holes"]["b"]["entry_mm"]
    assert original["holes"]["b"]["wall"] == moved["holes"]["b"]["wall"]
    assert result["reject-partial"] == reject()
    assert result["radial-blind"]["holes"]["p"]["removed_mm3"] < 20*math.pi
    return result


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("Assertions required")
    values = calculate()
    path = BASE / "expected.json"
    if sys.argv[1:] == ["--create"]:
        with path.open("x", encoding="utf-8", newline="\n") as out:
            json.dump(values, out, sort_keys=True, indent=2, allow_nan=False)
            out.write("\n")
    elif len(sys.argv) == 1:
        assert json.loads(path.read_bytes()) == values
    else:
        raise SystemExit("usage: orakel.py [--create]")
    print(len(values), "cases", sum(len(x["holes"]) for x in values.values()), "bores")
    for label in ("front-blind", "radial-blind", "radial-through", "radial-wide-blind"):
        print(label, values[label]["holes"]["p"]["removed_mm3"])
