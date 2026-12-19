"""Verify headless work-plane observations, including repeated pool widths.

Capture with OUT --observer EXE. Check an existing recording with OUT --replay.
Use --require-local for the per-worker allocator and --compare OTHER for the
other allocation strategy on the same host, sources and commit.
"""

import argparse
from collections import Counter
from copy import deepcopy
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import re
import subprocess

from oracle import fixtures


HERE = Path(__file__).resolve().parent
ROOT = next(p for p in HERE.parents if (p / "product/Cargo.toml").is_file())
RULE = "bench/audit/criteria/m55-workplane.md"
WIDTHS = [1, 2, 4, 8, 8, 4, 2, 1]
HASHES = ("brep_sha256", "metadata_sha256")
FLAGS = ("source_unchanged", "valid", "saved")
SEED = 1729


def check(ok, where):
    if not ok:
        raise ValueError(where)


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def encode(value):
    return json.dumps(value, separators=(",", ":"), sort_keys=True, allow_nan=False).encode()


def unique(values):
    result = dict(values)
    check(len(result) == len(values), "duplicate JSON key")
    return result


def decode(raw):
    return json.loads(raw, object_pairs_hook=unique)


def git(*args):
    return subprocess.check_output(["git", *args], cwd=ROOT, timeout=180).decode("utf-8")


def clean():
    check(not git("status", "--porcelain"), "clean commit required")
    return git("rev-parse", "HEAD").strip()


def corpus():
    paths = fixtures()
    request = {"widths": WIDTHS, "cases": {p.stem: decode(p.read_bytes()) for p in paths}}
    answers = [HERE / "expected" / p.name for p in paths]
    expected = {p.stem: decode(p.read_bytes()) for p in answers}
    files = paths + answers + [HERE / f for f in ("contract.md", "oracle.py", "run.py")]
    files.append(ROOT / RULE)
    hashes = {p.relative_to(ROOT).as_posix(): digest(p) for p in files}
    return request, expected, hashes


def sources(contract):
    names = git("ls-files", "-z", "--", "product", *contract).split("\0")
    check(set(contract) <= set(names), "untracked contract or criteria")
    check("product/cli/examples/opus-workplane.rs" in names, "untracked observer")
    return {name: digest(ROOT / name) for name in names if name}


def binaries(exe):
    folder = exe.parent
    release = folder.parent
    worker = release / ("opus-kernel-worker.exe" if os.name == "nt" else "opus-kernel-worker")
    check(folder.name == "examples" and not (folder / worker.name).exists(), "unexpected worker")
    if os.name == "nt":
        kernel, = release.glob("TKernel-*.dll")
        local, = folder.glob("TKernel-*.dll")
        check(digest(kernel) == digest(local), "different observer and worker runtimes")
    else:
        lookup = [p for p in os.environ.get("LD_LIBRARY_PATH", "").split(os.pathsep) if p]
        if os.environ.get("OCCT_LIB"):
            lookup.append(os.environ["OCCT_LIB"])
        choices = [Path(p) / "libTKernel.so" for p in lookup]
        kernel = next((p for p in choices if p.is_file()), None)
        check(kernel is not None, "libTKernel.so missing from LD_LIBRARY_PATH and OCCT_LIB")
        if os.environ.get("OCCT_LIB"):
            check(kernel.samefile(Path(os.environ["OCCT_LIB"]) / kernel.name), "shadowed TKernel")
    return {"observer": digest(exe), "worker": digest(worker), "kernel": digest(kernel)}


def valid_hash(value):
    return isinstance(value, str) and re.fullmatch("[0-9a-f]{64}", value) is not None


def near(actual, wanted, eps, label):
    if isinstance(wanted, list):
        check(isinstance(actual, list) and len(actual) == len(wanted), (label, "arity"))
        for i, (x, y) in enumerate(zip(actual, wanted, strict=True)):
            near(x, y, eps, (label, i))
        return
    check(type(actual) in (int, float) and math.isfinite(actual)
          and abs(actual - wanted) <= eps, (label, actual, wanted, eps))


def proof(stage, target, tolerance, label):
    check(isinstance(stage, dict) and stage.get("status") == target["status"], (label, "status"))
    if target["status"] != "ok":
        check(stage.keys() == {"status"}, (label, "geometry after refusal"))
        return None
    check(stage.keys() == target.keys() | set(HASHES) | set(FLAGS), (label, "observation fields"))
    for key in FLAGS:
        check(stage[key] is True, (label, key))
    for key in HASHES:
        check(valid_hash(stage[key]), (label, key))
    for key in target.keys() - {"status"}:
        near(stage[key], target[key], tolerance[key], (label, key))
    return tuple(stage[k] for k in HASHES)


def verify(batches, expected, local):
    check(isinstance(batches, list) and len(batches) == len(WIDTHS), "pool count")
    reference = {}
    statuses = Counter()
    matched = 0
    for index, (width, batch) in enumerate(zip(WIDTHS, batches, strict=True)):
        check(type(batch["workers"]) is int and batch["workers"] == width
              and batch["worker_allocator"] is local, (index, "pool or allocator"))
        check(batch["records"].keys() == expected.keys(), (index, "cases"))
        for name, oracle in expected.items():
            states = batch["records"][name]
            check(len(states) == len(oracle["stages"]), (index, name, "stage count"))
            previous = None
            for step, (actual, target) in enumerate(zip(states, oracle["stages"], strict=True)):
                label = (index, name, step)
                value = proof(actual, target, oracle["tolerance"], label)
                statuses[actual["status"]] += 1
                if value is not None:
                    if index:
                        check(reference[name, step] == value, (label, "different from one worker"))
                        matched += 1
                    else:
                        reference[name, step] = value
                    # The origin can stay fixed when the opposite wall moves.
                    if previous is not None and previous[0] != target["origin_mm"]:
                        check(previous[1] != value[0], (label, "stale prism"))
                    previous = target["origin_mm"], value[0]
    return dict(pools=len(batches), states=sum(statuses.values()), statuses=dict(statuses),
                baseline_shapes=len(reference), matched_to_one_worker=matched)


def controls(batches, expected, local):
    """Each corruption is applied to an independent copy of the real answer."""
    events = {}
    for field in ("origin_mm", "y_axis", "vertices_mm", "probe_mm3", "status", *FLAGS, *HASHES):
        modified = deepcopy(batches)
        records = modified[-1]["records"]
        row = records["top-minus"][0]
        if field in HASHES:
            row[field] = ("1" if row[field][0] == "0" else "0") + row[field][1:]
        elif field in FLAGS:
            row[field] = False
        elif field == "status":
            records["replaced"][-1] = deepcopy(records["replaced"][0])
        elif field == "vertices_mm":
            row[field][1][0] += 1
        elif field == "probe_mm3":
            row[field] += 1
        elif field == "y_axis":
            row[field] = [-v for v in row[field]]
        else:
            row[field][2] += 1
        try:
            verify(modified, expected, local)
        except ValueError as exc:
            events[field] = str(exc)
        else:
            raise ValueError(f"Undetected corruption of {field}")
    return events


def replay(path, request, expected, contract, local):
    record = decode(path.read_bytes())
    check("failure" not in record and record["dirty"] is False and record["seed"] == SEED
          and record["worker_allocator"] is local and encode(record["input"]) == encode(request)
          and record["sha256"] == contract, (path, "recording metadata"))
    check(re.fullmatch("[0-9a-f]{40,64}", record["git_commit"]) is not None
          and record["run_id"] and set(record["programs"]) == {"kernel", "worker", "observer"}
          and all(valid_hash(v) for v in record["programs"].values()), (path, "program hashes"))
    check(record["sources"].items() >= contract.items()
          and "product/cli/examples/opus-workplane.rs" in record["sources"]
          and all(valid_hash(v) for v in record["sources"].values()), (path, "source hashes"))
    batches = record["batches"]
    check(record["summary"] == verify(batches, expected, local), (path, "totals"))
    check(record["injections"] == controls(batches, expected, local), (path, "negative controls"))
    return record


def compare(record, previous, path):
    check(record["worker_allocator"] is not previous["worker_allocator"]
          and record["programs"]["kernel"] != previous["programs"]["kernel"]
          and record["git_commit"] == previous["git_commit"] and record["sources"] == previous["sources"]
          and record["input"] == previous["input"], "cross-build conditions")
    paired = rejected = 0
    for batch, other in zip(record["batches"], previous["batches"], strict=True):
        for name, states in batch["records"].items():
            for i, (a, b) in enumerate(zip(states, other["records"][name], strict=True)):
                check(a["status"] == b["status"], (name, i, "different decisions"))
                if a["status"] == "ok":
                    check(all(a[k] == b[k] for k in HASHES), (name, i, "cross-build digests"))
                    paired += 1
                else:
                    rejected += 1
    return dict(sha256=digest(path), paired_shapes=paired, paired_refusals=rejected)


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("out", type=Path)
    mode = cli.add_mutually_exclusive_group(required=True)
    mode.add_argument("--observer", type=Path)
    mode.add_argument("--replay", action="store_true")
    cli.add_argument("--compare", type=Path)
    cli.add_argument("--ci-smoke", action="store_true",
                     help="Separate check on a smaller hosted runner. Never qualifies 4 or 8 workers.")
    cli.add_argument("--require-local", action="store_true")
    args = cli.parse_args()
    if args.ci_smoke:
        if args.compare:
            cli.error("cross-build qualification requires the full series")
        WIDTHS[:] = [1, 2, 2, 1]
    local = args.require_local
    request, expected, contract = corpus()
    if args.compare:
        prior_hash = digest(args.compare)
        prior = replay(args.compare, request, expected, contract, not local)
    if args.observer:
        check(not args.out.exists() and args.out.parent.is_dir(), "fresh output required")
        exe = args.observer.resolve(strict=True)
        record = dict(git_commit=clean(), dirty=False, run_id=args.out.stem, seed=SEED,
                      input=request, worker_allocator=local, sha256=contract,
                      sources=sources(contract), programs=binaries(exe))
        try:
            raw = subprocess.check_output([exe], cwd=ROOT, input=encode(request), timeout=180,
                                          env={**os.environ, "OPUS_COMPUTE_SLOTS": str(max(WIDTHS))})
            record["batches"] = decode(raw)
            record["summary"] = verify(record["batches"], expected, local)
            record["injections"] = controls(record["batches"], expected, local)
            if args.compare:
                record["cross_build"] = compare(record, prior, args.compare)
                check(prior_hash == digest(args.compare), "comparison file changed")
            check(clean() == record["git_commit"] and sources(contract) == record["sources"]
                  and binaries(exe) == record["programs"], "inputs changed")
        except Exception as exc:
            record["failure"] = str(exc)
            raise
        finally:
            with args.out.open("xb") as stream:
                stream.write(encode(record) + b"\n")
    saved = replay(args.out, request, expected, contract, local)
    if args.compare:
        pair = compare(saved, prior, args.compare)
        check(prior_hash == pair["sha256"], "comparison file changed")
        if "cross_build" in saved:
            check(saved["cross_build"] == pair, "recorded cross-build totals")
        print("cross-build", pair)
    print(saved["summary"], "injections", len(saved["injections"]), args.out, digest(args.out))


if __name__ == "__main__":
    main()
