"""Exact cell decomposition for axis-aligned material sets. No CAD or product imports."""

import argparse
from collections import Counter
import itertools
import json
from math import prod
from pathlib import Path


CASES = Path(__file__).with_name("cases.json")
AXES = range(3)


class Refusal(Exception):
    """The specified action cannot produce a complete, unambiguous collection."""


def select(case):
    inputs = {body["id"]: body["box"] for body in case["bodies"]}
    targets, tools = case["targets"], case["tools"]
    choices = case["split"]
    selected = targets + tools
    outputs = [c["id"] for c in choices]
    if (len(inputs) != len(case["bodies"]) or not targets or not tools
            or len(set(selected)) != len(selected) or not set(selected) <= inputs.keys()
            or len(set(outputs)) != len(outputs) or set(outputs) & inputs.keys()
            or any(c["target"] not in targets or c["face"] not in ("left", "right") for c in choices)):
        raise Refusal("invalid_selection")
    return inputs


def contains(box, cell):
    # Every boundary of every operand is a grid plane. Each open cell is
    # either entirely occupied or entirely empty. Contact occupies no cell.
    return all(box[i] <= cell[i] and cell[i + 3] <= box[i + 3] for i in AXES)


def portions(target, tools, mode):
    planes = [sorted({box[i + offset] for box in [target, *tools] for offset in (0, 3)}) for i in AXES]
    material = {}
    overlap = False
    for index in itertools.product(*(range(len(p) - 1) for p in planes)):
        cell = tuple(planes[i][index[i] + offset] for offset in (0, 1) for i in AXES)
        a = contains(target, cell)
        b = any(contains(box, cell) for box in tools)
        overlap |= a and b
        if {"union": a or b, "cut": a and not b, "common": a and b}[mode]:
            material[index] = cell
    if not material or (mode == "cut" and not overlap):
        raise Refusal("refused")
    components = []
    # Only cells with a shared rectangular face belong to the same solid.
    while material:
        todo = [min(material)]
        solid = []
        while todo:
            index = todo.pop()
            if index not in material:
                continue
            solid.append(material.pop(index))
            for axis, step in itertools.product(AXES, (-1, 1)):
                neighbour = list(index)
                neighbour[axis] += step
                if tuple(neighbour) in material:
                    todo.append(tuple(neighbour))
        components.append(solid)
    return components


def measure(origin, cells):
    weights = [prod(cell[i + 3] - cell[i] for i in AXES) for cell in cells]
    volume = sum(weights)
    bounds = [min(c[i] for c in cells) for i in AXES] + [max(c[i + 3] for c in cells) for i in AXES]
    # The inputs are integers. Accumulate twice each first moment exactly.
    centroid = [sum(w * (c[i + 3] + c[i]) for w, c in zip(weights, cells, strict=True))
                / (2 * volume) for i in AXES]
    return dict(origin=origin, solids=1, bounds_mm=bounds, volume_mm3=volume, centroid_mm=centroid)


def combine(case):
    inputs = select(case)
    tools = [inputs[k] for k in case["tools"]]
    result = {k: measure(k, [v]) for k, v in inputs.items()
              if k not in case["targets"] and (case["keep_tools"] or k not in case["tools"])}
    for key in case["targets"]:
        target = inputs[key]
        parts = portions(target, tools, case["mode"])
        keep = [c for c in case["split"] if c["target"] == key]
        if len(parts) == 1:
            if keep:
                raise Refusal("selection_lost")
            result[key] = measure(key, parts[0])
            continue
        if not keep:
            raise Refusal("ambiguous")
        chosen = set()
        for choice in keep:
            # The two original end faces are not cut in the accepted fixture.
            # Identify the solid by its surviving source face, never its position
            # in the traversal. Different names cannot claim the same solid.
            side = 0 if choice["face"] == "left" else 3
            matches = [i for i, cells in enumerate(parts)
                       if any(cell[side] == target[side] and contains(target, cell) for cell in cells)]
            if len(matches) != 1 or matches[0] in chosen:
                raise Refusal("selection_lost")
            chosen.add(matches[0])
            result[choice["id"]] = measure(key, parts[matches[0]])
    return result


def calculate(request):
    cases = request["cases"]
    results = {}
    for key, case in cases.items():
        if key != case["id"] or any(len(b["box"]) != 6 or any(type(v) is not int for v in b["box"])
                                    or any(b["box"][i] >= b["box"][i+3] for i in AXES)
                                    for b in case["bodies"]):
            raise ValueError(f"invalid fixture {key}")
        try:
            results[key] = dict(status="publish", bodies=combine(case))
        except Refusal as reason:
            results[key] = dict(status="reject", bodies={}, code=str(reason))
    for key, case in cases.items():
        seen = {key}
        while (previous := case["previous"]) is not None:
            if previous in seen or results[previous]["status"] != "publish":
                raise ValueError(f"invalid predecessor for {key}")
            seen.add(previous)
            case = cases[previous]
    return results


def selftest(results):
    counts = Counter(v["status"] for v in results.values())
    bodies = sum(len(v["bodies"]) for v in results.values())
    if counts != {"publish": 18, "reject": 15} or bodies != 56:
        raise ValueError("case coverage")
    # Second derivations using inclusion-exclusion and direct lengths.
    overlap = 5 * 10 * 10
    for mode, value in (("union", 2 * 10**3 - overlap), ("cut", 10**3 - overlap), ("common", overlap)):
        if results[mode + "-cubes"]["bodies"]["base"]["volume_mm3"] != value:
            raise ValueError(mode)
    for name in ("base", "rail"):
        if results["cut-both"]["bodies"][name]["volume_mm3"] != 12 * (10 * 8 - 2 * 4 - 3 * 3):
            raise ValueError(name)
    for name, a, b in (("split-pair", 7, 9), ("split-move", 11, 13)):
        items = results[name]["bodies"]
        for key, length, x in (("partA", a, a / 2), ("partB", 20 - b, (20 + b) / 2)):
            if (items[key]["volume_mm3"] != 80 * length or items[key]["centroid_mm"] != [x, 5, 4]):
                raise ValueError((name, key))
    # Extra volume outside the base, counting the two tools' overlap only once.
    total = 1000 + 4 * 6 * 7 + 6 * 6 * 5 - 4 * 4 * 5
    if results["union-overlap"]["bodies"]["base"]["volume_mm3"] != total:
        raise ValueError("tool overlap")
    print(json.dumps({"states": len(results), "statuses": counts, "bodies": bodies}, sort_keys=True))


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--selftest", action="store_true")
    answer = calculate(json.loads(CASES.read_bytes()))
    if cli.parse_args().selftest:
        selftest(answer)
    else:
        print(json.dumps(answer, indent=2, allow_nan=False, sort_keys=True))
