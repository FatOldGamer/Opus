"""M5.2 qualification. Recompute C06 from input coordinates, independently of Rust and OCCT."""

from collections import Counter
import copy
import json
import math

from qualify_m41 import main, require
from qualify_m44 import fixture
from qualify_m51 import qualify as previous


def vertices(doc):
    xy = {p["id"]: (p["x"], p["y"]) for p in doc["sketch"]["points"]}
    return {key: xy[key] for key in doc["profile"]}


def front(xy):
    y = min(p[1] for p in xy.values())
    (left, a), (right, b) = sorted((x, key) for key, (x, py) in xy.items() if y == py)
    return (a, b), left, right, y


def edge(before, edited, cut):
    ids, left, right, y = front(edited)
    spans = [(left, right)]
    status = "resolved" if ids == front(before)[0] else "provenance changed"
    if cut is not None:
        x, cy, diameter = cut
        require(cy == y and left < x - diameter/2 < x + diameter/2 < right, "Unsupported edge cut")
        spans = [(left, x - diameter/2), (x + diameter/2, right)]
        status = "ambiguous"
    return status, [[6, b - a, (a+b)/2, y, 0] for a, b in spans]


def revolution(doc, ref):
    """The C06 revolution sweeps one rectangular profile around the positive Y axis."""
    xy = vertices(doc)
    a, b, c, d = xy.values()
    require(a[0] == d[0] and b[0] == c[0] and a[1] == b[1] and c[1] == d[1], "Non-rectangle")
    angle = dict(doc["features"][0]["values"])["angle_degrees"]
    theta, height, mid_y = math.radians(angle), c[1] - b[1], (b[1] + c[1])/2
    if ref == "end":
        if angle == 360:
            return "missing", []
        radius = (a[0] + b[0])/2
        return "resolved", [[4, (b[0]-a[0])*height, radius*math.cos(theta), mid_y,
                             -radius*math.sin(theta)]]
    require(ref == "swept:B→C", f"Unsupported swept face: {ref}")
    # The centroid of the arc projects along the angular bisector.
    half = theta/2
    distance = b[0] * math.sin(half)/half
    return "resolved", [[4, b[0]*theta*height, distance*math.cos(half), mid_y,
                         -distance*math.sin(half)]]


def expected_rows(case):
    if "stock" in case:
        def label(points):
            return {chr(ord('A') + i): tuple(p) for i, p in enumerate(points)}
        cut = case["hole"] if case["operation"] == "hole" else None
        yield 0, case["anchor"], True, *edge(label(case["stock"]), label(case["edited"]), cut)
        return
    for i, op in enumerate(case["mutations"]):
        before = case["documents"][op["document_index"]]
        after = op["edited_document"]
        for key in op["references"]:
            if after["features"][0]["kind"] == "revolve":
                expected = revolution(after, key)
            else:
                cut = op.get("cut")
                cutter = (cut["x"], cut["y"], cut["diameter"]) if cut else None
                expected = edge(vertices(before), vertices(after), cutter)
            yield i, key, key == op["primary_reference"], *expected


def same_geometry(observed, expected):
    return len(observed) == len(expected) and all(
        len(a) == len(b) and all(abs(x-y) <= 1e-8 for x, y in zip(a, b, strict=True))
        for a, b in zip(sorted(observed), sorted(expected), strict=True))


def inspect(case, checks):
    violations = []
    statuses = Counter()
    for actual, expected in zip(checks, expected_rows(case), strict=True):
        i, key, primary, status, geometry = expected
        require((actual["mutation"], actual["reference"], actual["primary"]) == (i, key, primary),
                f"Incomplete C06 trace at {i} {key}")
        indices = [p[0] for p in actual["indices"]]
        require(len(indices) == len(set(indices)) and all(n > 0 for n in indices), "Invalid shape index")
        require(status == actual["expected_status"] and same_geometry(actual["expected_witness"], geometry),
                f"Adapter's input-derived oracle deviates at {i} {key}")
        if primary:
            statuses[actual["status"]] += 1
        if (actual["status"] != status or len(indices) != len(geometry)
                or not same_geometry(actual["witness"], geometry)):
            violations.append({"mutation": i, "reference": key, "status": actual["status"]})
    return {"statuses": dict(statuses), "reference_checks": len(checks),
            "silent_wrong_bindings": sum(v["status"] == "resolved" for v in violations),
            "oracle_mismatches": len(violations), "violations": violations}


def qualify(executable, out, commit):
    extra = previous(executable, out, commit, expected_passed=55)
    data = {"git_commit": commit, "dirty": False, "cases": {}}
    for adapter in ("legacy", "rust"):
        source = json.loads((out / f"{adapter}.json").read_bytes())["contracts"]["C06"]["cases"]
        require(len(source) == 4 and all(row["passed"] for row in source), f"{adapter} C06")
        if adapter == "legacy":
            continue
        for row in source:
            name = row["id"].split("/")[1]
            case = fixture("C06", name)
            observed = row["observed"]
            checks = observed["checks"]
            result = inspect(case, checks)
            require(not result["violations"], f"Wrong C06 geometry in {name}")
            data["cases"][name] = result
            if "mutations" in case:
                require(all(observed[k] == v for k, v in result.items()), "Incorrect C06 counts")
                # Keep status, type and length, but move the midpoint to a different edge.
                injected = copy.deepcopy(checks)
                victim = next(r for r in injected if r["status"] == "resolved" and r["witness"][0][0] == 6)
                victim["witness"][0][3] += 1
                bad = inspect(case, injected)
                require(bad["silent_wrong_bindings"] == bad["oracle_mismatches"] == 1,
                        "Silent reference swap escaped independent replay")
                data["witness_control"] = {"injected": victim, "result": bad}
            else:
                require(observed["status"] == checks[0]["status"]
                        and observed["lengths"] == sorted(g[1] for g in checks[0]["witness"]),
                        "Inconsistent single-reference projection")
    require("witness_control" in data, "C06 injection absent")
    path = "references.json"
    (out / path).write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n",
                            encoding="utf8", newline="\n")
    print(f"C06 {len(data['cases'])} cases, "
          f"{sum(x['reference_checks'] for x in data['cases'].values())} analytical checks, "
          f"{data['witness_control']['result']['silent_wrong_bindings']} injected error detected")
    return {**extra, "references": path}


if __name__ == "__main__":
    main(supported=("C01", "C02", "C03", "C04", "C05", "C06", "C07", "C08"), extra_check=qualify)
