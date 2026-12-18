"""Cross-pool ADR-012 pattern tests. Add --circular for rotations. Timings are intentionally excluded.

Run with a stock build first, then with --require-local --compare STOCK.json
after building the alternate TKernel. Use --replay to verify without OCCT.
"""
import argparse
from hashlib import sha256
import json
from math import hypot, isclose, pi
import os
from pathlib import Path
import subprocess as sp

ROOT = Path(__file__).resolve().parents[1]
RULE = "bench/audit/criteria/m55-linear.md"
BINDING = dict(owner="opus.occt", name="opus.linear-pattern", version=1)
WIDTHS = [1, 2, 4, 8, 8, 4, 2, 1]
EPS = 1e-7


def check(ok, detail):
    if not ok:
        raise ValueError(detail)


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def git(*args):
    return sp.check_output(["git", *args], cwd=ROOT, text=True, encoding="utf-8").strip()


def inputs(circular=False):
    """Eight distinct pierced plates, with pitch larger than the bounding diagonal."""
    directions = [(1, 0, 0), (0, -2, 0), (-3, 0, 0), (0, 0, 4),
                  (3, 1, 2), (-2, 3, 1), (4, -1, 0), (1, 2, -3)]
    cases = []
    for i, (dx, dy, dz) in enumerate(directions):
        a, b, h = 40 + 2*i, 20 + i, 5 + i
        points = zip("ABCD", [(0, 0), (a, 0), (a, b), (0, b)], strict=True)
        pitch = 80 + i
        sketch = dict(points=[dict(id=k, x=u, y=v) for k,(u,v) in points],
                      lines=[], circles=[],
                      constraints=[dict(kind="fix", refs=[k], value=None) for k in "ABCD"])
        part = dict(
            parameters=[["pitch", pitch], ["diameter", 4]],
            profile=list("ABCD"), sketch=sketch,
            features=[
                dict(id="plate", kind="extrude", values=[["height", h]]),
                dict(id="bore", kind="hole",
                     values=[["x", 7+i], ["y", 6], ["diameter", "diameter"]]),
                dict(id="linear", kind=BINDING["name"], operation_version=1,
                     values=[["dx", dx], ["dy", dy], ["dz", dz],
                             ["step", "pitch"], ["count", 4]])])
        cases.append(dict(part=part, edits=[["pitch", pitch+3], ["diameter", 6]]))
    request = dict(widths=WIDTHS, cases=cases)
    if circular:
        from m55_circular import circle_cases
        return circle_cases(request)
    return request


def expected_pins(binding=BINDING, feature="linear"):
    """A retained source and one distinct lineage per generated position."""
    pins = {}
    for key, role, points in [("bottom:A→B", "bottom", "AB"),
                              ("swept:A→B", "swept", "AB"),
                              ("top", "cap_top", "ABCD")]:
        original = dict(feature="plate", operation="extrude", role=role, entities=list(points))
        pins[key] = [dict(name=key, expected=original)]
        for position in range(1, 4):
            replica = dict(feature=feature, operation=binding["name"],
                           owner=binding["owner"], version=binding["version"], position=position)
            pins[key].append(dict(name=f"pattern:{len(feature)}:{feature}:{position}:{key}",
                                  expected=dict(original, lineage=[replica])))
    return pins


def expected(part, edits):
    """Prism minus through cylinder, then translations by multiples of the pitch."""
    parameters = dict(part["parameters"] + edits)
    a, b = [part["sketch"]["points"][2][k] for k in ("x", "y")]
    extrusion, hole, pattern = (dict(f["values"]) for f in part["features"])
    h = extrusion["height"]
    copies = pattern["count"]
    radius = parameters["diameter"]/2
    disk = pi * radius**2
    area = a*b - disk
    centroid = [(a*b*length/2 - disk*hole[k])/area
                for k, length in zip(("x", "y"), (a, b), strict=True)]
    direction = [pattern[k] for k in ("dx", "dy", "dz")]
    original = {"bottom:A→B": [6, a, a/2, 0, 0],
                "swept:A→B": [4, a*h, a/2, 0, h/2],
                "top": [4, area, *centroid, h]}
    if "angle" in pattern:
        from m55_circular import rotate_targets
        anchors, holes = rotate_targets(original,part,parameters,pattern,copies)
    else:
        pitch = parameters[pattern["step"]]
        offsets = [[i*pitch*u/hypot(*direction) for u in direction] for i in range(copies)]
        holes = sorted([hole["x"]+x, hole["y"]+y, radius] for x,y,_ in offsets)
        anchors = {key: [row[:2] + [x+d for x,d in zip(row[2:], delta, strict=True)]
                         for delta in offsets] for key, row in original.items()}
    return dict(volume=copies*area*h, faces=7*copies, edges=15*copies, solids=copies,
                anchors=anchors, holes=holes)


def close(x,y):
    return isclose(x,y,abs_tol=EPS,rel_tol=0.0)


def verify_shape(row, target, first, label):
    m = row["measure"]
    check(m["valid"] is True and close(m["volume"],target["volume"])
          and all(m[k] == target[k] for k in ("faces","edges","solids")),
          (label, "shape", m, target))
    check(all(close(a,b) for hole, goal in zip(sorted(m["holes"]), target["holes"], strict=True)
              for a,b in zip(hole, goal, strict=True)), (label,"bore centres or radii"))
    check(row["recomputed"] == list(range(first,target.get("operations",3))) and row["reused"] == list(range(first)),
          (label,"graph",row["recomputed"],row["reused"]))
    check(row["anchors"].keys() == target["anchors"].keys(), (label,"anchor names"))
    members = set()
    for key, anchors in target["anchors"].items():
        pairs = zip(row["anchors"][key], anchors, strict=True)
        for position, (ref, witness) in enumerate(pairs):
            check(ref["status"]=="resolved" and len(ref["indices"])==len(ref["witness"])==1
                  and ref["witness"][0][0]==witness[0]
                  and all(close(a,b) for a,b in zip(ref["witness"][0][1:],witness[1:],strict=True)),
                  (label,key,position,ref,witness))
            index = ref["indices"][0][0]
            check(index > 0 and index not in members, (label,key,position,"nonunique member"))
            members.add(index)
    check(row["bytes"] > 0 and all(len(bytes.fromhex(row[k]))==32
          for k in ("brep_sha256","metadata_sha256")), (label,"digests"))
    return row["brep_sha256"], row["metadata_sha256"]


def verify(record):
    circular = record.get("circular", False)
    request = inputs(circular)
    binding, feature = BINDING, "linear"
    if circular:
        from m55_circular import BINDING as circle_binding
        binding, feature = circle_binding, "circle"
    return verify_group(record, request, binding, expected_pins(binding,feature), expected, [2,1])


def verify_group(record, request, binding, pins, target_for, starts):
    """Check all paired states and all widths using the supplied analytical targets."""
    check(record["dirty"] is False and record["input"] == request
          and record["seed"] == 1729 and record["abs_tolerance"] == EPS, "plan")
    one = {}
    observations = paired = matched = 0
    for run,(width,batch) in enumerate(zip(WIDTHS,record["batches"],strict=True)):
        check(batch["workers"] == width and batch["worker_allocator"] is record["worker_allocator"],
              ("configuration",run))
        for i,(case,item) in enumerate(zip(request["cases"],batch["records"],strict=True)):
            check((item["index"],item["lane"],item["binding"]) == (i,i%width,binding),
                  ("assignment or worker operation",run,i))
            check(item["pins"] == pins, (run,i,"source or copy provenance"))
            previous = None
            for version in range(len(case["edits"])+1):
                target = target_for(case["part"],case["edits"][:version])
                label = (run,i,version)
                if version:
                    edit = item["edits"][version-1]
                    check(edit["parameter"]==case["edits"][version-1][0], (label,"edit"))
                    fresh = verify_shape(edit["fresh"],target,0,label)
                    actual = verify_shape(edit["incremental"],target,starts[version-1],label)
                    check(fresh==actual, (label,"fresh vs incremental"))
                    check(previous[0]!=actual[0], (label,"stale B-rep"))
                    check(previous[1]!=actual[1], (label,"stale ports"))
                    paired += 1
                    observations += 2
                else:
                    check(len(item["edits"])==len(case["edits"]), (label,"edit count"))
                    actual = verify_shape(item["initial"],target,0,label)
                    observations += 1
                previous = actual
                if run:
                    check(actual==one[i,version], (label,"different result from one worker"))
                    matched += 1
                else:
                    one[i,version] = actual
    return dict(checked_shapes=observations, fresh_vs_incremental=paired,
                baseline_shapes=len(one), matched_to_one_worker=matched)


def quantify(path):
    record = json.loads(path.read_bytes())
    summary = verify(record)
    check(summary==record["summary"], "recorded totals")
    return record


def compare(first, other):
    check(first["worker_allocator"] != other["worker_allocator"]
          and first["input"] == other["input"] and first["git_commit"] == other["git_commit"] and first["sources"]==other["sources"],
          "wrong cross-build controls")
    count = 0
    for a,b in zip(first["batches"],other["batches"],strict=True):
        for u,v in zip(a["records"],b["records"],strict=True):
            def proofs(item):
                shapes = [item["initial"]]
                for edit in item["edits"]:
                    shapes.extend((edit["incremental"],edit["fresh"]))
                return [(s["brep_sha256"],s["metadata_sha256"]) for s in shapes]
            check(proofs(u)==proofs(v), ("cross-allocator mismatch",a["workers"],u["index"]))
            count += 1
    return count


def sources():
    names = git("ls-files", "product", RULE, "bench/audit/criteria/m55-circular.md", "bench/m55_circular.py", "bench/m55_linear.rs", "bench/m55_linear.py")
    files = names.splitlines()
    check({RULE,"bench/m55_linear.rs","bench/m55_linear.py"} <= set(files), "missing input")
    return {name:digest(ROOT/name) for name in files}


def binaries(release, exe, worker):
    check(not (exe.parent/worker.name).exists(), "shadowed worker")
    dll, = release.glob("TKernel-*.dll")
    local, = exe.parent.glob("TKernel-*.dll")
    check(digest(dll)==digest(local), "mismatched TKernel")
    return {p.relative_to(ROOT).as_posix():digest(p) for p in (exe,worker,dll,local)}


def run(args, *, generate=inputs, oracle=verify, load=quantify, hashes=sources):
    check(not args.out.exists() and not git("status","--porcelain"), "new output and clean commit required")
    commit = git("rev-parse","HEAD")
    release = ROOT/"product/target/release"
    exe, worker = release/"examples/opus-linear.exe", release/"opus-kernel-worker.exe"
    src, bins = hashes(), binaries(release,exe,worker)
    request = generate(args.circular)
    payload = json.dumps(request, separators=(",",":")).encode()
    output = sp.check_output([exe], input=payload, timeout=180, cwd=ROOT,
                             env={**os.environ,"OPUS_COMPUTE_SLOTS":"8"})
    record = dict(git_commit=commit, dirty=False, run_id=args.out.stem, seed=1729, circular=args.circular,
                  worker_allocator=args.require_local, abs_tolerance=EPS,
                  sources=src, binaries=bins, input=request, batches=json.loads(output))
    check(not git("status","--porcelain") and git("rev-parse","HEAD")==commit
          and hashes()==src and binaries(release,exe,worker)==bins, "changed inputs")
    try:
        record["summary"] = oracle(record)
        if args.compare:
            record["cross_build"] = dict(sha256=digest(args.compare),
                                         paired_parts=compare(record,load(args.compare)))
    except Exception as error:
        record["failure"] = str(error)
        raise
    finally:
        with args.out.open("x", encoding="utf8",newline="\n") as f:
            json.dump(record,f,separators=(",",":"),allow_nan=False)
            f.write("\n")


if __name__=="__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("out", type=Path)
    cli.add_argument("--circular", action="store_true")
    cli.add_argument("--require-local",action="store_true")
    cli.add_argument("--replay",action="store_true")
    cli.add_argument("--compare",type=Path)
    args = cli.parse_args()
    if not args.replay:
        run(args)
    result = quantify(args.out)
    check(result.get("circular",False) is args.circular, "wrong pattern")
    check(result['worker_allocator'] is args.require_local, 'allocator argument')
    if args.compare:
        cross = dict(sha256=digest(args.compare),paired_parts=compare(result,quantify(args.compare)))
        if "cross_build" in result:
            check(result["cross_build"]==cross,"recorded cross-build totals")
        print("cross-build",cross)
    print(result["summary"],args.out,digest(args.out))
