"""M5.3. Reprove the rational C02 witnesses with Z3, then compare both adapters."""

import argparse
import copy
import hashlib
from importlib.metadata import version
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

import z3

ROOT = Path(__file__).resolve().parents[1]
SUITE = ROOT / "contracts/C02/extension"
sys.path.insert(0, str(ROOT))
from contracts.run import compare, git, rust_binary


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def dot(u, v):
    return u[0] * v[0] + u[1] * v[1]


def cross(u, v):
    return u[0] * v[1] - u[1] * v[0]


def delta(a, b):
    return (b[0] - a[0], b[1] - a[1])


def squared(u):
    return dot(u, u)


def geometry(case):
    """Polynomial model over exact reals. No product equations, numerical solver or Jacobian."""
    seed = case["points"]
    p = {k: z3.Reals("x_" + k + " y_" + k) for k in seed}
    arcs = case.get("arcs", {})
    centers = {k: p[c] for k, (c, _) in case["circles"].items()}
    centers.update({k: p[v["center"]] for k, v in arcs.items()})
    radius = {k: z3.Real("r_" + k) for k in centers}
    domain = [r > 0 for r in radius.values()]
    for k, arc in arcs.items():
        a, b = p[arc["start"]], p[arc["end"]]
        domain += [squared(delta(a, b)) > 0]
        domain += [squared(delta(centers[k], t)) == radius[k] ** 2 for t in (a, b)]

    def within(k, w):
        # w is a radius vector up to positive scaling. Include both arc endpoints.
        arc = arcs[k]
        a, b = [delta(centers[k], p[arc[key]]) for key in ("start", "end")]
        if arc["clockwise"]:
            a, b = b, a
        tests = (cross(a, w) >= 0, cross(w, b) >= 0)
        return z3.If(cross(a, b) >= 0, z3.And(*tests), z3.Or(*tests))

    def line(k):
        a, b = (p[v] for v in case["lines"][k])
        return a, delta(a, b)

    equations, bounds = {}, {}
    for key, kind, refs, v in case["constraints"]:
        a, *tail = refs
        b = tail[0] if tail else None
        match kind:
            case "fix" | "coincident":
                q = v if kind == "fix" else p[b]
                eq = [x == y for x, y in zip(p[a], q, strict=True)]
            case "position_x" | "position_y":
                eq = [p[a][int(kind.endswith("y"))] == v]
            case "distance_x" | "distance_y":
                eq = [delta(p[a], p[b])[int(kind.endswith("y"))] == v]
            case "distance":
                eq = [squared(delta(p[a], p[b])) == v ** 2]
            case "horizontal" | "vertical":
                eq = [line(a)[1][int(kind == "horizontal")] == 0]
            case "radius":
                eq = [radius[a] == v]
            case "equal":
                eq = [radius[a] == radius[b]]
            case "parallel" | "perpendicular" | "collinear":
                start, u = line(a)
                end, w = line(b)
                test = dot if kind == "perpendicular" else cross
                eq = [squared(u) > 0, squared(w) > 0, test(u, w) == 0]
                if kind == "collinear":
                    eq += [cross(u, delta(start, end)) == 0]
            case "point_on_line" | "midpoint":
                start, u = line(b)
                w = delta(start, p[a])
                eq = ([squared(u) > 0, cross(u, w) == 0] if kind == "point_on_line"
                      else [2 * w[i] == u[i] for i in range(2)])
            case "symmetric":
                start, u = line(refs[2])
                twice_mid = [p[a][i] + p[b][i] - 2 * start[i] for i in range(2)]
                eq = [squared(u) > 0, cross(u, twice_mid) == 0, dot(u, delta(p[a], p[b])) == 0]
            case "point_on_circle" | "point_on_arc":
                w = delta(centers[b], p[a])
                eq = [squared(w) == radius[b] ** 2]
                if b in arcs:
                    bounds[key] = within(b, w)
            case "tangent":
                start, u = line(a)
                h = cross(u, delta(start, centers[b]))
                i, j = (seed[v] for v in case["lines"][a])
                initial = cross(delta(i, j), delta(i, seed[arcs[b]["center"]]))
                require(initial != 0, "undefined initial tangent side")
                eq = [squared(u) > 0, h * initial > 0, h ** 2 == squared(u) * radius[b] ** 2]
                bounds[key] = within(b, (u[1] * h, -u[0] * h))
            case _:
                raise ValueError(kind)
        require(key and key not in equations, key)
        equations[key] = z3.And(*eq)
    return p, radius, domain, equations, bounds


def prove(case, expected):
    p, radii, domain, equations, bounds = geometry(case)
    full = domain + list(equations.values()) + list(bounds.values())

    def checked(constraints, result):
        solver = z3.SolverFor("QF_NRA")
        solver.add(*constraints)
        actual = solver.check()
        require(actual == result, f"Z3 {actual}, expected {result}")
        return str(actual)

    fields = expected["fields"]
    if "minimal_conflict" in expected:
        core = expected["minimal_conflict"]
        require(not bounds and sorted(set(core)) == core and core, core)
        # Every member is necessary in the entire system, even with distractors.
        return dict(full=checked(full, z3.unsat),
                    core=checked(domain + [equations[k] for k in core], z3.unsat),
                    deletion={k: checked(domain + [e for j, e in equations.items() if j != k], z3.sat)
                              for k in core})
    if fields.get("status") == "outside_arc":
        require(sorted(bounds) == fields["diagnostic_ids"], "arc diagnostics")
        return dict(full=checked(full, z3.unsat),
                    without_arc_bounds=checked(domain + list(equations.values()), z3.sat))

    if "pointer" in case:
        pointer = case["pointer"]
        point = p[pointer["point"]]
        require(expected["absolute_tolerance"]["point"] >= 1e-6 and fields["anchor_ok"], "drag tolerance")
        values = list(zip(point, fields["point"], pointer["target_mm"], strict=True))
        metric = "cursor"
    else:
        require(p.keys() == fields["positions_mm"].keys() and radii.keys() == fields["radii_mm"].keys(),
                "missing geometric witness")
        values = [(xy[j], fields["positions_mm"][k][j], case["points"][k][j])
                  for k, xy in p.items() for j in range(2)]
        values += [(r, fields["radii_mm"][k], None) for k, r in radii.items()]
        require(fields["rank"] == len(values) and fields["dof"] == 0, "not a fully constrained case")
        metric = "seed"
    pin = [x == y for x, y, _ in values]
    # Rational witness plus proof that no other solution on this side is closer or tied.
    score = sum((x - t) ** 2 for x, _, t in values if t is not None)
    limit = sum((z3.RealVal(y) - t) ** 2 for _, y, t in values if t is not None)
    alternative = [z3.Not(z3.And(*pin)), score <= limit]
    return dict(witness=checked(full + pin, z3.sat), metric=metric,
                alternative=checked(full + alternative, z3.unsat))


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def corpus():
    inputs, expected = SUITE / "cases", SUITE / "expected"
    files = sorted(inputs.glob("*.json"))
    require(len(files) == 27 and {p.name for p in files} == {p.name for p in expected.glob("*.json")},
            "wrong M5.3 corpus")
    jobs, goals, proofs = [], {}, {}
    for path in files:
        name = "C02/" + path.stem
        case = json.loads(path.read_bytes())
        goals[name] = json.loads((expected / path.name).read_bytes())
        jobs.append({"id": name, "case": case})
        proofs[name] = prove(case, goals[name])
    # Negative controls for branch ambiguity and missing members of a conflict set.
    wrong = {"C02/circle-above": "C02/circle-below", "C02/conflict-loop": "C02/conflict-loop"}
    detected = []
    for job in jobs:
        key = job["id"]
        if key in wrong:
            mutant = copy.deepcopy(goals[wrong[key]])
            if "minimal_conflict" in mutant:
                mutant["minimal_conflict"].pop()
            try:
                prove(job["case"], mutant)
            except ValueError as exc:
                detected.append(dict(case=key, rejection=str(exc)))
    require(len(detected) == len(wrong), "oracle accepted a known wrong witness")
    return jobs, goals, proofs, detected


def execute(command, jobs):
    with tempfile.TemporaryDirectory() as tmp:
        request, response = (Path(tmp) / s for s in ("input.json", "output.json"))
        request.write_text(json.dumps({"schema": 1, "seed": 1729, "jobs": jobs}), "utf-8")
        subprocess.run([*command, request, response], check=True, cwd=ROOT, timeout=180,
                       env={**os.environ, "PYTHONHASHSEED": "1729"})
        return json.loads(response.read_bytes())["rows"]


def evaluate(rows, jobs, goals):
    require([r["id"] for r in rows] == list(goals), "adapter order changed")
    scores, conflicts = [], []
    for row, job in zip(rows, jobs, strict=True):
        key = row["id"]
        expected = goals[key]
        require(("observed" in row) != ("error" in row), key)
        observed = row.get("observed", {})
        diff = compare(observed, expected)
        scores.append(dict(id=key, passed=not diff and "observed" in row, differences=diff))
        if "minimal_conflict" in expected:
            kinds = {r[1] for r in job["case"]["constraints"]}
            nonlinear = bool(kinds & {"perpendicular", "point_on_circle", "distance"})
            core = set(expected["minimal_conflict"])
            reported = observed.get("conflict_ids", [])
            require(isinstance(reported, list) and all(isinstance(s, str) for s in reported), key)
            found = set(reported)
            conflicts.append(dict(id=key, nonlinear=nonlinear, expected=sorted(core),
                                  hits=sorted(core & found), missed=sorted(core - found),
                                  extra=sorted(found - core), exact=core == found and len(reported) == len(core),
                                  recall=len(found & core) / len(core)))

    def totals(group):
        hits = sum(len(c["hits"]) for c in group)
        expected = sum(len(c["expected"]) for c in group)
        return dict(sets=len(group), exact_sets=sum(c["exact"] for c in group), hits=hits,
                    expected=expected, extra=sum(len(c["extra"]) for c in group), recall=hits / expected)

    return dict(passed=sum(r["passed"] for r in scores), total=len(rows), scores=scores,
                conflicts=conflicts, all=totals(conflicts),
                linear=totals([c for c in conflicts if not c["nonlinear"]]),
                nonlinear=totals([c for c in conflicts if c["nonlinear"]]))


def worker_check(binary, worker):
    check = binary.parent / "examples" / ("opus-worker-check" + binary.suffix)
    args = ["--require-local"] if worker else []
    state = json.loads(subprocess.check_output([check, "--smoke", *args], cwd=ROOT, timeout=180))
    require((state["after"]["created"] > 0) == worker and not state["failures"], "wrong build")
    libraries = {}
    if os.name == "nt":
        for folder in (binary.parent, check.parent):
            dll, = folder.glob("TKernel-*.dll")
            libraries[dll.relative_to(binary.parent).as_posix()] = sha(dll)
        require(len(set(libraries.values())) == 1, "mismatched TKernel")
    return dict(require_local=worker, state=state, sha256=libraries, smoke_binary_sha256=sha(check))


def hashes():
    paths = ["product/sketch", "product/cli", "product/Cargo.toml", "product/Cargo.lock",
             "contracts/run.py", "contracts/portable.py", "contracts/adapters/legacy.py",
             "legacy/phase1/sketch.py", "contracts/C02/extension", "bench/m53_oracle.py"]
    return {k: sha(ROOT / k) for k in git("ls-files", *paths).splitlines()}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", nargs="?", type=Path)
    parser.add_argument("--require-local", action="store_true")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dev", action="store_true", help="print only, allow a dirty tree")
    mode.add_argument("--replay", action="store_true", help="recheck archived responses and statistics")
    args = parser.parse_args()
    require(args.dev == (args.output is None), "provide OUTPUT.json except in --dev mode")
    release = version("z3-solver")
    require(release == "4.15.4.0" and z3.get_version_string() == "4.15.4", "wrong Z3 version")
    commit = git("rev-parse", "HEAD")
    if not args.dev and not args.replay:
        require(not git("status", "--porcelain") and not args.output.exists(), "need clean commit and new path")
    sources = hashes()
    jobs, goals, proofs, injections = corpus()
    if args.replay:
        report = json.loads(args.output.read_bytes())
        require(report["proofs"] == proofs and report["injections"] == injections and
                report["sha256"] == sources and report["z3_solver"] == release and
                report["seed"] == 1729 and not report["dirty"], "changed sources or proof")
        results = report["results"]
        require(set(results) == {"rust", "legacy"}, "missing adapter")
        for arm in results.values():
            require(evaluate(arm["rows"], jobs, goals) == arm["summary"], "wrong summary")
    else:
        binary = rust_binary()
        digest = sha(binary)
        variant = worker_check(binary, args.require_local)
        results = {}
        for name, command in [("rust", [binary]),
                              ("legacy", [sys.executable, "-B", ROOT / "contracts/adapters/legacy.py"])]:
            rows = execute(command, jobs)
            results[name] = dict(rows=rows, summary=evaluate(rows, jobs, goals))
        if not args.dev:
            require(not git("status", "--porcelain") and git("rev-parse", "HEAD") == commit and
                    sha(binary) == digest and hashes() == sources, "source or binary changed")
            report = dict(git_commit=commit, dirty=False, run_id=args.output.stem, seed=1729,
                          z3_solver=release, adapter_sha256=digest, sha256=sources, variant=variant,
                          proofs=proofs, injections=injections, results=results)
            with args.output.open("x", encoding="utf-8", newline="\n") as f:
                json.dump(report, f, allow_nan=False, indent=2)
                f.write("\n")
    for name, arm in results.items():
        s = arm["summary"]
        print(name, s["passed"], "/", s["total"], "conflicts", s["all"])
    if args.output:
        print(args.output, sha(args.output))
    rust = results["rust"]["summary"]
    failures = [r for r in rust["scores"] if not r["passed"]]
    require(not failures, failures)


if __name__ == "__main__":
    main()
