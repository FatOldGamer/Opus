"""M5.2 reference mutations. Run on a clean source revision.

python -B bench/m52_mutations.py OUTPUT.json [--require-local]
python -B bench/m52_mutations.py OUTPUT.json --replay

The oracle uses only profile entities, coordinates and edit parameters.
No OCCT index is used to decide which geometric target is correct.
"""

import argparse
from collections import Counter
import hashlib
import json
import math
import os
from pathlib import Path
import random
import subprocess

ROOT = Path(__file__).resolve().parents[1]
RULES = ROOT / "bench/audit/criteria/m52-mutations.json"
PLAN = json.loads(RULES.read_bytes())
TOL = PLAN["tolerances_absolute"]
EXE = ROOT / "product/target/release/examples" / ("opus-mutations.exe" if os.name == "nt" else "opus-mutations")
BACK, TOP, BOTTOM, CAP = "rear_top", "front_top", "front_bottom", "face"
SEGMENT = "bottom:A→B"


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def git(*args):
    return subprocess.check_output(["git", *args], cwd=ROOT, text=True).strip()


def corpus():
    """Unique widths within a family. Other dimensions and feature parameters vary independently."""
    rng = random.Random(PLAN["seed"])
    for family in PLAN["families"]:
        for i in range(PLAN["variants_per_family"]):
            x = rng.randint(8, 48) / 4
            w = 40 + i / 8
            d = rng.randint(80, 120) / 4
            h = rng.randint(28, 48) / 4
            r = rng.randint(5, 12) / 8
            rect = [[x, 0], [x + w, 0], [x + w, d], [x, d]]
            base = dict(op="extrude", entities=list("ABCD"), profile=rect, height=h)
            refs = [BOTTOM, TOP, BACK]
            injection = None
            if family in ("resize", "cyclic"):
                dx = rng.randint(1, 24) / 4
                dy = rng.randint(1, 16) / 4
                profile = [[x, 0], [x+w+dx, 0], [x+w+dx, d+dy], [x, d+dy]]
                shift = i % 3 + 1 if family == "cyclic" else 0
                ids = base["entities"]
                edit = [dict(base, entities=ids[shift:]+ids[:shift], profile=profile[shift:]+profile[:shift],
                             height=h+r)]
                refs = [SEGMENT, BACK] if family == "cyclic" else [BOTTOM, TOP, CAP]
            elif family == "rebound":
                profile = [[x, d/3], [x+r*3, 0], *rect[1:]]
                edit = [dict(base, profile=profile, entities=list("ABCDE"))]
                refs = [BOTTOM, TOP]
            elif family in ("notch", "pattern-interior", "pattern-edge"):
                n = 1 if family == "notch" else 2 + i % 5
                y = d * (2+i % 5)/8 if family == "pattern-interior" else 0
                centers = [[x + w*(j+1)/(n+1), y] for j in range(n)]
                if n == 1:
                    centers[0][0] += w*(i % 5 - 2)/16
                edit = [dict(op="holes", centers=centers, diameter=2*r)]
                if family == "pattern-interior":
                    refs.append(CAP)
                    if i == 0:
                        injection = [BOTTOM, TOP]
            elif family == "close":
                base = dict(op="revolve", profile=rect, entities=list("ABCD"), degrees=45+2*i)
                edit = [dict(base, degrees=360)]
                refs = ["end"]
            elif family == "fillet-chain":
                edit = [dict(op="fillet", reference=BACK, radius=r),
                        dict(op="fillet", reference=BOTTOM, radius=r+0.25)]
                refs = [TOP, CAP]
            elif family == "two-solids":
                edit = [dict(op="bisect", x=x+w*(3+i % 10)/16)]
                refs.append(CAP)
            elif family == "body-switch":
                edit = [dict(base, entities=[f"other_{n}" for n in base["entities"]])]
            elif family == "asymmetric":
                def stepped(width, rear):
                    return [[x, 0], [x+width, 0], [x+width, d/2], [x+rear, d/2],
                            [x+rear, d], [x, d]]
                base = dict(base, entities=list("ABCDEF"), profile=stepped(w, w/2))
                edit = [dict(base, profile=stepped(w+3*r, w/2))]
            else:
                raise ValueError(family)
            yield dict(id=f"{family}/{i:03d}", base=base, edit=edit, references=refs, injection=injection)


def edge(x0, x1, y, z):
    return [6, abs(x1-x0), (x0+x1)/2, y, z]


def face(area, x, y, z):
    return [4, area, x, y, z]


def prism(sweep):
    """Segment origins and independent planar moments of a counterclockwise polygon."""
    p, ids, h = sweep["profile"], sweep["entities"], sweep["height"]
    segments = list(zip(p, p[1:]+p[:1], ids, ids[1:]+ids[:1], strict=True))
    cross = [x*v - u*y for (x, y), (u, v), _, _ in segments]
    area = sum(cross)/2
    centre = [sum((a[k]+b[k])*s for (a, b, _, _), s in zip(segments, cross, strict=True))/(6*area)
              for k in (0, 1)]
    refs = {CAP: (None, [face(area, *centre, h)])}
    for y, role, z in ((min(pt[1] for pt in p), BOTTOM, 0), (max(pt[1] for pt in p), BACK, h)):
        ((x0, _), (x1, _), a, b), = [s for s in segments if s[0][1] == s[1][1] == y]
        refs[role] = ((a, b), [edge(x0, x1, y, z)])
        if role == BOTTOM:
            refs[TOP] = ((a, b), [edge(x0, x1, y, h)])
            refs[f"bottom:{a}→{b}"] = refs[role]
    return area*h, refs


def oracle(case):
    """Return solid count, volume, and per-reference predictions for both states."""
    base, steps = case["base"], case["edit"]
    first = steps[0]
    if base["op"] == "revolve":
        (x, _), (u, _), (_, d), _ = base["profile"]
        theta = math.radians(base["degrees"])
        radius = (x+u)/2
        old = face((u-x)*d, radius*math.cos(theta), d/2, -radius*math.sin(theta))
        require(first["degrees"] == 360, "not a closed revolution")
        return 1, math.pi*(u*u-x*x)*d, {"end": ("Resolved", [old])}, {"end": ("Missing", [])}

    volume, stock = prism(base)
    h = base["height"]
    (x, _), (u, _), *_, (_, d) = base["profile"]
    w = u-x
    solids = 1
    current = stock.copy()
    if first["op"] == "extrude":
        volume, current = prism(first)
    elif first["op"] == "fillet":
        r = first["radius"]
        volume -= sum(w*s["radius"]**2*(1-math.pi/4) for s in steps)
        current[CAP] = (None, [face(w*(d-r), (x+u)/2, (d-r)/2, h)])
    elif first["op"] in ("holes", "bisect"):
        if first["op"] == "bisect":
            solids = 2
            cut = first["x"]
            spans = [(x, cut), (cut, u)]
            current[CAP] = (None, [face((b-a)*d, (a+b)/2, d/2, h) for a, b in spans])
        else:
            centers = first["centers"]
            radius = first["diameter"]/2
            disk = math.pi*radius**2
            if all(y == 0 for _, y in centers):
                volume -= len(centers)*disk*h/2
                spans = []
                lo = x
                for cx, _ in sorted(centers):
                    spans.append((lo, cx-radius))
                    lo = cx+radius
                spans.append((lo, u))
            else:
                volume -= len(centers)*disk*h
                area = w*d - len(centers)*disk
                cx = (w*d*(x+u)/2 - disk*sum(a for a, _ in centers))/area
                cy = (w*d*d/2 - disk*sum(b for _, b in centers))/area
                current[CAP] = (None, [face(area, cx, cy, h)])
                spans = None
        if spans:
            for role, y, z in ((BOTTOM, 0, 0), (TOP, 0, h), (BACK, d, h)):
                if role != BACK or solids == 2:
                    current[role] = (stock[role][0], [edge(a, b, y, z) for a, b in spans])
    else:
        raise ValueError(first)
    before, after = {}, {}
    for name in case["references"]:
        origin, old = stock[name]
        successor, witnesses = current[name]
        before[name] = ("Resolved", old)
        if origin != successor:
            status = "ProvenanceChanged"
        elif len(witnesses) > 1:
            status = "Ambiguous"
        else:
            status = "Resolved"
        after[name] = (status, witnesses)
    return solids, volume, before, after


def witnesses_match(actual, expected):
    if len(actual) != len(expected):
        return False

    def order(witnesses):
        return sorted(witnesses, key=lambda a: a[2:5])

    for a, e in zip(order(actual), order(expected), strict=True):
        if len(a) != 5 or a[0] != e[0]:
            return False
        bound = TOL["length_mm"] if e[0] == 6 else TOL["area_mm2"]
        if not math.isclose(a[1], e[1], rel_tol=0, abs_tol=bound):
            return False
        if not all(math.isclose(x, y, rel_tol=0, abs_tol=TOL["centre_mm"])
                   for x, y in zip(a[2:], e[2:], strict=True)):
            return False
    return True


def compare(observation, expected):
    target = observation["indices"]
    status, witnesses = expected
    unique = {index for index, _ in target if index > 0}
    return (observation["status"] == status
            and len(target) == len(unique) == len(witnesses)
            and witnesses_match(observation["witness"], witnesses)
            and witnesses_match(observation["physical"], witnesses)
            and all(witnesses_match([claimed], [actual])
                    for claimed, actual in zip(observation["witness"], observation["physical"], strict=True)))


def summarize(requests, observations, worker):
    count = Counter()
    statuses = Counter()
    discrepancies = []
    per_family = {key: Counter() for key in PLAN["families"]}
    require(len({json.dumps([r["base"], r["edit"]], sort_keys=True)
                 for r in requests}) == len(requests), "duplicate geometric mutation")
    for case, row in zip(requests, observations, strict=True):
        require(row["id"] == case["id"], "response order")
        family = per_family[case["id"].split("/")[0]]
        family["mutations"] += 1
        solids, volume, before, after = oracle(case)
        if "error" in row:
            discrepancies.append([case["id"], "kernel", row["error"]])
            family["oracle_mismatches"] += 1
            continue
        if not (row["worker_allocator"] is worker and row["valid"] and row["stock_unchanged"]
                and row["solids"] == solids and math.isclose(row["volume"], volume, rel_tol=0,
                                                             abs_tol=TOL["volume_mm3"])):
            discrepancies.append([case["id"], "body", solids, volume])
            family["oracle_mismatches"] += 1
        for state, expected in (("before", before), ("after", after)):
            require(row[state].keys() == expected.keys(), f"{case['id']}: reference set")
            for name, prediction in expected.items():
                live = row[state][name]
                if state == "after":
                    statuses[live["status"]] += 1
                    family["reference_checks"] += 1
                if not compare(live, prediction):
                    family["oracle_mismatches"] += 1
                    family["silent_wrong_bindings"] += int(live["status"] == "Resolved")
                    discrepancies.append([case["id"], state, name, prediction])
        if case["injection"]:
            src, dst = case["injection"]
            injected = row["injected"]
            require(injected.keys() == after.keys(), "injected reference set")
            require(injected[dst]["indices"] == row["after"][src]["indices"]
                    and injected[dst]["indices"] != row["after"][dst]["indices"]
                    and injected[dst]["witness"] == row["after"][dst]["witness"]
                    and injected[dst]["physical"] == row["after"][src]["physical"]
                    and injected[dst]["status"] == "Resolved", "injection did not bind wrong edge")
            caught = [n for n, pred in after.items() if not compare(injected[n], pred)]
            family["injections"] += 1
            family["detected_injections"] += int(caught == [dst])
        else:
            require(row["injected"] is None, "unexpected injection")
    fields = ("mutations", "reference_checks", "silent_wrong_bindings", "oracle_mismatches",
              "injections", "detected_injections")
    for counters in per_family.values():
        count.update(counters)
    passed = (count["mutations"] >= PLAN["minimum_mutations"]
              and count["silent_wrong_bindings"] == PLAN["expected_silent_wrong_bindings"]
              and count["oracle_mismatches"] == PLAN["expected_oracle_mismatches"]
              and count["injections"] == count["detected_injections"] == PLAN["expected_detected_injections"])
    return dict(passed=passed, totals={k: count[k] for k in fields}, statuses=dict(statuses),
                families={name: {k: vals[k] for k in fields} for name, vals in per_family.items()},
                differences=discrepancies)


def execute(requests):
    for start in range(0, len(requests), 50):
        lines = "".join(json.dumps(r)+"\n" for r in requests[start:start+50])
        p = subprocess.run([EXE], cwd=ROOT, input=lines, encoding="utf-8", stdout=subprocess.PIPE,
                           env=dict(os.environ, OPUS_COMPUTE_SLOTS="1"), timeout=180, check=True)
        for line in p.stdout.splitlines():
            yield json.loads(line)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--replay", action="store_true")
    modes.add_argument("--require-local", action="store_true", help="Use the worker-specific allocator")
    args = parser.parse_args()
    requests = list(corpus())
    if args.replay:
        report = json.loads(args.output.read_bytes())
        require(report["plan"] == PLAN and not report["dirty"] and report["requests"] == requests,
                "changed plan, dirty checkout or altered input")
        for path in (RULES, Path(__file__).resolve(), Path(__file__).resolve().with_suffix(".rs")):
            require(report["sha256"][path.relative_to(ROOT).as_posix()] == digest(path), "source mismatch")
        summary = summarize(requests, report["observations"], report["worker_allocator"])
        require(summary == report["summary"], "wrong counters or verdict")
    else:
        require(not args.output.exists() and args.output.parent.is_dir(), "new output file required")
        require(not git("status", "--porcelain"), "require_clean_commit")
        commit = git("rev-parse", "HEAD")
        sources = git("ls-files", "product", "bench/m52_mutations.*",
                      RULES.relative_to(ROOT).as_posix()).splitlines()
        source_hashes = {name: digest(ROOT/name) for name in sources}
        binary = digest(EXE)
        observations = list(execute(requests))
        summary = summarize(requests, observations, args.require_local)
        require(not git("status", "--porcelain") and git("rev-parse", "HEAD") == commit, "source changed")
        require(digest(EXE) == binary, "binary changed")
        report = dict(git_commit=commit, dirty=False, run_id=args.output.stem, plan=PLAN,
                      worker_allocator=args.require_local, sha256=source_hashes, executable_sha256=binary,
                      requests=requests, observations=observations, summary=summary)
        with args.output.open("x", encoding="utf-8", newline="\n") as f:
            json.dump(report, f, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
            f.write("\n")
    print(args.output, digest(args.output), summary["totals"], summary["statuses"])
    require(summary["passed"], summary["differences"][:4])


if __name__ == "__main__":
    main()
