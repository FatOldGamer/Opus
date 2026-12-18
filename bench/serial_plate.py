"""Portable geometry qualification and Windows paired timings of the M4.6 plate.

After a release build, use --geometry NEW_DIRECTORY from a clean checkout.
Use --replay DIRECTORY to check the sealed results without OCCT. Appending
--inject-error to a geometry replay must fail at Gat 075, leaving files intact.
"""
import argparse
from copy import deepcopy
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import random
from statistics import median
import subprocess
import time

from m52_witness import BREPS, check_ports

ROOT = Path(__file__).resolve().parents[1]
SEED, BLOCKS, RESAMPLES = 1729, 12, 5000
# (recomputed features, exact reuse, comparisons with the old history)
WORK = {"early": (150, 1, 150), "late": (1, 150, 1), "height": (151, 0, 151), "cold": (151, 0, 0)}
ARMS = {"A1": "before", "A2": "before", "B1": "product", "B2": "product"}
PHASES = ("elapsed_ms", "build_ms", "measure_ms", "evidence_ms", "through_reply_ms")
SOURCE = ROOT / "evidence/m4.6"
EXE = ROOT / "product/target/release/examples" / ("opus-serial.exe" if os.name == "nt" else "opus-serial")


def check(ok, detail):
    if not ok:
        raise RuntimeError(detail)


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def git(*args):
    return subprocess.check_output(["git", *args], cwd=ROOT, text=True).strip()


def schedule():
    rng = random.Random(SEED)
    for case in WORK:
        for label in ("A1", "B1"):
            yield -1, case, label
    for block in range(BLOCKS):
        cases = list(WORK)
        rng.shuffle(cases)
        for case in cases:
            order = list(ARMS)
            rng.shuffle(order)
            for label in order:
                yield block, case, label


def reference():
    lines = (SOURCE / "SHA256SUMS").read_text(encoding="utf8").splitlines()
    seals = {name: h for h, name in (s.split(maxsplit=1) for s in lines)}
    for path in ("fixtures.json", "scaling.json", "plate150-0.brep"):
        check(digest(SOURCE / path) == seals[path], ("M4.6 seal", path))
    expected, = json.loads((SOURCE / "scaling.json").read_bytes())["serial_witnesses"]["plate150"]
    check(expected[0] == seals["plate150-0.brep"], "M4.6 B-rep")
    return {"cold": expected}


def schema_v2(record):
    schema = record.get("reference_schema", 1)
    check(schema in (1, 2), "unknown reference schema")
    return schema == 2


def full_signature(exe, fixture, case="cold"):
    """Unscored FullOcct request in a separate process, before any timed arms."""
    data = json.dumps(dict(arm="before", case=case)) + "\n"
    response = subprocess.check_output([exe, fixture], input=data.encode(), timeout=180)
    row = json.loads(response)
    check(row["measure"]["valid"] and row["local_cuts"] == 0, "FullOcct preflight")
    return [row["brep_sha256"], row["bytes"], row["metadata_sha256"]]


def checked_signatures(signatures):
    old = reference()
    check(signatures["cold"][:2] == old["cold"][:2], "M4.6 cold bytes")
    for name, (brep, size, ports) in signatures.items():
        check(brep == BREPS[name][-1] and size > 0 and len(bytes.fromhex(ports)) == 32,
              ("FullOcct signature", name))
    return dict(signatures)


def analytic(case, m, refs=None, *, v2=False):
    height = 14 if case == "height" else 12
    width = 1210 if case == "width" else 1200
    changed = {"early": 0, "late": 149}.get(case)
    holes = [(width * (i // 3 + .5) / 50 + (2 if case == "middle" and i == 74 else 0),
              20 * (1 + i % 3), 2 if i == changed else 1.5) for i in range(150)]
    area = width * 80 - math.pi * math.fsum(r * r for _, _, r in holes)
    volume = height * area
    check(m["valid"] and (m["faces"], m["edges"], m["solids"]) == (156, 462, 1), "topology")
    check(abs(m["volume"] - volume) <= 1e-6, "volume")
    check(all(math.dist(h, k) <= 1e-7 for h, k in zip(m["holes"], holes, strict=True)), "hole locations")
    if refs is not None:
        centre = [(width * 80 * c - math.pi * math.fsum(h[i] * h[2]**2 for h in holes)) / area
                  for i, c in enumerate((width / 2, 40))]
        if v2:
            return check_ports(case, refs, width, height, area, centre, check)
        expected = {"face": [4, area, *centre, height], "front_bottom": [6, width, width / 2, 0, 0],
                    "front_top": [6, width, width / 2, 0, height], "rear_top": [6, width, width / 2, 80, height]}
        check(refs.keys() == expected.keys(), "reference set")
        for key, target in expected.items():
            ref = refs[key]
            actual, = ref["witness"]
            check(math.dist(target, actual) <= 1e-7 and len(ref["indices"]) == 1, (case, key, actual))
            change, = ref["history"]
            check(not change["deleted"] and change["retained"] == (key != "face"), (case, key, change))
            check(change["modified"] == (ref["indices"] if key == "face" else []), (case, key, change))


def verify_stages(rows, *, v2=True):
    check([r["case"] for r in rows] == ["cold", "early", "late", "height", "width", "middle"], "coverage")
    witnesses = reference()
    ids = ["Extrusie"] + [f"Gat {i:03d}" for i in range(1, 151)]
    for row in rows:
        case, stages = row["case"], row["stages"]
        analytic(case, row["measure"], row["references"], v2=v2)
        check([s["id"] for s in stages] == ids, "preserve order")
        start = {"early": 1, "late": 150, "middle": 75}.get(case, 0)
        check(row["recomputed"] == list(range(start, 151)) and row["reused"] == list(range(start)), case)
        check(row["decisions"] == ([] if case == "cold" else [[s, False] for s in ids[start:]]), case)
        for stage, prior in zip(stages, BREPS[case], strict=True):
            check(stage["live"] == stage["fresh"] == prior, stage["id"])
            check(stage["ports"] == stage["fresh_ports"] and len(bytes.fromhex(stage["ports"])) == 32,
                  stage["id"])
        if case in witnesses:
            brep, _, ports = witnesses[case]
            check(stages[-1]["live"] == brep, "M4.6 geometry")
            if not v2:
                check(stages[-1]["ports"] == ports, "M4.6 reference schema")


def inject_error(rows):
    # Flip a bit in one intermediate live B-rep digest, retaining all other evidence.
    changed = deepcopy(rows)
    row = next(r for r in changed if r["case"] == "middle")
    stage = next(s for s in row["stages"] if s["id"] == "Gat 075")
    data = bytearray.fromhex(stage["live"])
    data[0] ^= 1
    stage["live"] = data.hex()
    return changed, dict(case=row["case"], stage=stage["id"], injected=stage["live"], expected=stage["fresh"])


def geometry(target, base, exe, require_local):
    reference()  # Check the three M4.6 inputs against their seals before starting OCCT.
    paths = git("ls-files", "product", "bench/serial_plate.py", "bench/serial_plate.rs",
                "bench/m52_witness.py", "bench/audit/criteria/m52-breps.json",
                "evidence/m4.6/SHA256SUMS", "evidence/m4.6/scaling.json",
                "evidence/m4.6/fixtures.json", "evidence/m4.6/plate150-0.brep").splitlines()
    sources = {path: digest(ROOT / path) for path in paths}
    # Resolve exactly the path used by the production worker launcher.
    suffix = exe.suffix
    worker = exe.with_name("opus-kernel-worker" + suffix)
    if not worker.is_file() and exe.parent.name in ("examples", "deps"):
        worker = exe.parent.parent / worker.name
    scale = exe.with_name("opus-scale" + suffix)
    images = [exe, worker] + ([scale] if scale.is_file() else [])
    binaries = {p.name: digest(p) for p in images}
    target.mkdir(exist_ok=False)
    command = [exe, SOURCE / "fixtures.json", "--verify"]
    if require_local:
        command.append("--require-local")
    rows = json.loads(subprocess.check_output(command, timeout=180))
    verify_stages(rows)
    changed, control = inject_error(rows)
    try:
        verify_stages(changed)
    except RuntimeError as err:
        check(err.args == (control["stage"],), ("unexpected rejection", str(err)))
        control["rejected_at"] = str(err)
    else:
        raise RuntimeError("geometry accepted the injected B-rep error")
    check(not git("status", "--porcelain") and git("rev-parse", "HEAD") == base["git_commit"],
          "workspace changed")
    check(all(digest(p) == binaries[p.name] for p in images), "binary changed")
    stages = sum(len(r["stages"]) for r in rows)
    localized = {r["case"]: sum(s["localized"] for s in r["stages"]) for r in rows}
    output = target / "geometry.json"
    save(output, dict(**base, reference_schema=2, cases=rows, stages=stages, localized=localized, negative_control=control))
    save(target / "environment.json",
         dict(**base, seed=SEED, workers=1, require_local=require_local, sources=sources,
              binaries=binaries, sha256={output.name: digest(output)}))
    print(f"{len(rows)} cases, {stages} stages verified, injected error rejected at {control['rejected_at']}")


def verify(row, witnesses):
    case = row["case"]
    check(0 < row["elapsed_ms"] <= row["through_reply_ms"] < 180000, "action budget")
    check(all(0 <= row[k] <= row["elapsed_ms"] for k in PHASES[1:4]), "phase time")
    check((row["features"], row["reused"], row["decisions"]) == WORK[case], ("feature graph", case))
    check(row["serializations"] >= 0 and row["local_cuts"] >= 0, "work counters")
    analytic(case, row["measure"])
    signature = [row["brep_sha256"], row["bytes"], row["metadata_sha256"]]
    check(signature[1] > 0 and all(len(bytes.fromhex(h)) == 32 for h in signature[::2]), "digest format")
    check(signature == witnesses.setdefault(case, signature), ("B-rep or references", case, row["label"]))


def interval(values):
    rng = random.Random(SEED)
    samples = sorted(median(rng.choices(values, k=len(values))) for _ in range(RESAMPLES))

    def p(level):
        x = level * (RESAMPLES - 1)
        i = int(x)
        return samples[i] + (x - i) * (samples[i + 1] - samples[i])

    return [median(values), p(.025), p(.975)]


def compare(blocks, phase):
    # Keep both repeats in their original block, including for uncertainty estimates.
    pairs = [tuple(b[label][phase] for label in ARMS) for b in blocks]
    means = [((a + a2) / 2, (b + b2) / 2) for a, a2, b, b2 in pairs]
    result = dict(before=interval([a for a, b in means]), product=interval([b for a, b in means]),
                  saved_ms=interval([a - b for a, b in means]))
    if all(min(p) > 0 for p in pairs):
        result.update(speedup=interval([a / b for a, b in means]),
                      saved_pct=interval([100 * (1 - b / a) for a, b in means]),
                      aa=interval([a / a2 for a, a2, _, _ in pairs]),
                      bb=interval([b / b2 for _, _, b, b2 in pairs]))
    return result


def summarize(target, base, full=None):
    groups = {case: [{} for _ in range(BLOCKS)] for case in WORK}
    if schema_v2(base):
        check(full and full.keys() == WORK.keys(), "missing FullOcct witnesses")
        witnesses = checked_signatures(full)
    else:
        witnesses = reference()
    longest = longest_warm = 0
    timed = warm = 0
    with (target / "samples.jsonl").open(encoding="utf8") as lines:
        for line, (block, case, label) in zip(lines, schedule(), strict=True):
            row = json.loads(line)
            check(all(row[k] == v for k, v in base.items()) and not row["dirty"], "mixed revisions")
            check((row["block"], row["case"], row["label"], row["arm"]) ==
                  (block, case, label, ARMS[label]), "unexpected order")
            verify(row, witnesses)
            if block < 0:
                longest_warm = max(longest_warm, row["through_reply_ms"])
                warm += 1
            else:
                longest = max(longest, row["through_reply_ms"])
                groups[case][block][label] = row
                timed += 1
    cases = {}
    for case, blocks in groups.items():
        work = {arm: {k: sorted({b[label][k] for b in blocks for label in ARMS if ARMS[label] == arm})
                      for k in ("local_cuts", "serializations", "gate_serializations", "early_negative",
                                "features", "reused", "decisions")}
                for arm in ("before", "product")}
        cases[case] = dict(blocks=len(blocks), counters=work, witness=witnesses[case],
                           **{key: compare(blocks, key) for key in PHASES})
    return dict(**base, seed=SEED, resamples=RESAMPLES, timed=timed, warmup=warm, max_reply_ms=longest,
                max_warmup_reply_ms=longest_warm,
                estimator="median over blocks of paired statistics of two-repeat arm means",
                intervals="[estimate, p2.5, p97.5], whole-block percentile bootstrap",
                ratios="speedup A/B, aa A1/A2, bb B1/B2", cases=cases)


def collect(target, base, full):
    import ctypes as c
    from m46_contention import host_times
    from m46_product import call, process, write
    from m46_scope import memory

    witnesses = checked_signatures(full)
    with (target / "samples.jsonl").open("x", encoding="utf8", newline="\n") as out, \
            (target / "worker.stderr").open("x", encoding="utf8") as err, \
            process([EXE, SOURCE / "fixtures.json"], err) as worker:
        h = c.c_void_p(int(worker._handle))
        actual, system = c.c_size_t(), c.c_size_t()
        check(c.windll.kernel32.SetProcessAffinityMask(h, 0x5555)
              and c.windll.kernel32.GetProcessAffinityMask(h, c.byref(actual), c.byref(system))
              and actual.value == 0x5555, "physical mask")
        previous = None
        for block, case, label in schedule():
            if block != previous:
                print("warmup" if block < 0 else f"block {block + 1}/{BLOCKS}", flush=True)
                previous = block
            request = dict(case=case, arm=ARMS[label])
            before = host_times()
            start = time.perf_counter_ns()
            response = call(worker, request)
            elapsed = (time.perf_counter_ns() - start) / 1e6
            after = host_times()
            row = json.loads(response)
            check(all(row.get(k, v) == v for k, v in request.items()), "response identity")
            row.update(request, block=block, label=label, through_reply_ms=elapsed,
                       host_before=before, host_after=after, **memory(worker))
            write(out, base, **row)
            verify(row, witnesses)
    print("measurements complete", flush=True)


def save(path, data):
    with path.open("x", encoding="utf8", newline="\n") as out:
        print(json.dumps(data, indent=2, allow_nan=False), file=out)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("out", type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--replay", action="store_true")
    mode.add_argument("--geometry", action="store_true", help="untimed differential test of every stage")
    parser.add_argument("--exe", type=Path, help="override opus-serial for --geometry")
    parser.add_argument("--require-local", action="store_true", help="require worker allocator for --geometry")
    parser.add_argument("--inject-error", action="store_true", help="deliberately fail a geometry replay")
    args = parser.parse_args()
    if (args.exe or args.require_local) and not args.geometry:
        parser.error("--exe and --require-local apply only to --geometry")
    if args.inject_error and not args.replay:
        parser.error("--inject-error requires --replay")
    exe = (args.exe or EXE).resolve()
    target = args.out.resolve()
    os.chdir(ROOT)
    if args.replay:
        env = json.loads((target / "environment.json").read_text())
        check(all(digest(target / k) == v for k, v in env["sha256"].items()), "output seals")
        base = {k: env[k] for k in ("run_id", "git_commit", "dirty")}
        if (target / "geometry.json").is_file():
            record = json.loads((target / "geometry.json").read_bytes())
            rows = record["cases"]
            v2 = schema_v2(record)
            verify_stages(rows, v2=v2)
            if args.inject_error:
                verify_stages(inject_error(rows)[0], v2=v2)
            print("geometry verified")
            return
        if args.inject_error:
            parser.error("--inject-error requires a geometry result")
        if schema_v2(env):
            base["reference_schema"] = 2
        result = summarize(target, base, env.get("full_signatures"))
        check(result == json.loads((target / "summary.json").read_text()), "summary mismatch")
        print(json.dumps(result, indent=2))
        return
    base = dict(run_id=target.name, git_commit=git("rev-parse", "HEAD"), dirty=bool(git("status", "--porcelain")))
    check(not base["dirty"], "require_clean_commit")
    if args.geometry:
        geometry(target, base, exe, args.require_local)
        return
    from m46_contention import topology

    host = topology()
    original = json.loads((ROOT / "evidence/m4.6-scope/environment.json").read_text())["host"]
    check(host == original, "host changed")
    paths = git("ls-files", "product", "bench/serial_plate.*",
                "bench/m52_witness.py", "bench/audit/criteria/m52-breps.json",
                "bench/m46_scope.py", "bench/m46_product.py", "bench/m46_contention.py",
                "evidence/m4.6-scope/environment.json", "evidence/m4.6/SHA256SUMS", "evidence/m4.6/scaling.json",
                "evidence/m4.6/fixtures.json", "evidence/m4.6/plate150-0.brep").splitlines()
    check({"bench/serial_plate.py", "bench/serial_plate.rs"} <= set(paths), "untracked harness")
    sources = {path: digest(Path(path)) for path in paths}
    dll, = EXE.parent.glob("TKernel-*.dll")
    runtime = Path(os.environ["OPUS_OCCT_SDK"]).parent.parent / ".venv/Lib/site-packages/cadquery_ocp_novtk.libs"
    wheel = {p.name: digest(p) for p in sorted(runtime.glob("*.dll"))}
    check(wheel[dll.name] != digest(dll), "missing worker allocator")
    binaries = {p.name: digest(p) for p in (EXE, dll)}
    target.mkdir(exist_ok=False)
    base["reference_schema"] = 2
    full = {k: full_signature(EXE, SOURCE / "fixtures.json", k) for k in WORK}
    collect(target, base, full)
    save(target / "summary.json", summarize(target, base, full))
    check(not git("status", "--porcelain") and git("rev-parse", "HEAD") == base["git_commit"],
          "workspace changed")
    check(all(digest(p) == binaries[p.name] for p in (EXE, dll)), "binary changed")
    save(target / "environment.json",
         dict(**base, host=host, seed=SEED, mask="0x5555", workers=1, sources=sources, full_signatures=full,
              binaries=binaries, wheel=wheel, sha256={p.name: digest(p) for p in sorted(target.iterdir())}))


if __name__ == "__main__":
    main()
