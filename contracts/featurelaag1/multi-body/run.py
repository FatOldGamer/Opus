"""Independent multi-body recording, verification, negative controls and replay."""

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
import sys

from oracle import CASES, calculate


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
RULE = ROOT / "bench/audit/criteria/m55-multi-body.md"
CASES_SHA256 = "ee27ffed156f377954578486e07f10bf09f3c2f58a552f9687506262f16fc25e"
OBSERVER = "product/cli/examples/opus-multi-body.rs"
WIDTHS = [1, 2, 4, 8, 8, 4, 2, 1]
HASHES = ("brep_sha256", "metadata_sha256", "full_sha256", "full_metadata_sha256", "lineage_sha256")
TOPOLOGY = ("faces", "edges", "solids")
METRICS = ("volume_mm3", "bounds_mm", "centroid_mm")
FLAGS = ("source_unchanged", "saved", "incremental_equal")
SEED = 1729


def check(ok, where):
    if not ok:
        raise ValueError(where)


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def valid_hash(value):
    return isinstance(value, str) and re.fullmatch("[0-9a-f]{64}", value) is not None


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
    check(digest(CASES) == CASES_SHA256, "frozen inputs changed")
    request = decode(CASES.read_bytes())
    request["widths"] = WIDTHS
    files = [RULE, CASES, HERE / "oracle.py", HERE / "contract.md", HERE / "run.py"]
    contract = {p.relative_to(ROOT).as_posix(): digest(p) for p in files}
    return request, calculate(request), contract


def sources(contract):
    names = git("ls-files", "-z", "--", "product", *contract).split("\0")
    check(set(contract) <= set(names) and OBSERVER in names, "untracked contract or observer")
    return {name: digest(ROOT / name) for name in names if name}


def binaries(exe):
    folder, release = exe.parent, exe.parent.parent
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


def number(value):
    return type(value) in (int, float) and math.isfinite(value)


def near(actual, wanted, eps, label, maxima, metric):
    if isinstance(wanted, list):
        check(isinstance(actual, list) and len(actual) == len(wanted), (label, metric, "arity"))
        for i, (x, y) in enumerate(zip(actual, wanted, strict=True)):
            near(x, y, eps, (label, i), maxima, metric)
        return
    check(number(actual), (label, metric, "expected finite number"))
    error = abs(actual - wanted)
    check(error <= eps, (label, metric, actual, wanted, eps))
    maxima[metric] = max(maxima.get(metric, 0), error)


def geometry(observed, target, label, maxima):
    check(observed["origin"] == target["origin"], (label, "wrong source body"))
    for metric in METRICS:
        near(observed[metric], target[metric], 1e-7, label, maxima, metric)


def proof(row, target, case, label, counts, maxima):
    check(row["status"] == target["status"], (label, "decision", row["status"], target["status"]))
    check(row["source_unchanged"] is True, (label, "modified source or kept instance"))
    bodies = row["bodies"]
    check(bodies.keys() == target["bodies"].keys(), (label, "incomplete or extra output", sorted(bodies)))
    counts[row["status"]] += 1
    if row["status"] == "reject":
        fields = {"status", "code", "bodies", "source_unchanged", "previous_revision_unchanged"}
        check(row.keys() == fields, (label, "refusal fields"))
        check(row["previous_revision_unchanged"] is True, (label, "lost published revision"))
        check(row["code"] == target["code"], (label, "refusal code", row["code"], target["code"]))
        return
    check(row.keys() == {"status", "bodies", *FLAGS}, (label, "publication fields"))
    for flag in FLAGS:
        check(row[flag] is True, (label, flag))
    for name, body in bodies.items():
        where = (*label, name)
        expected = target["bodies"][name]
        check(body.keys() == expected.keys() | set(HASHES + TOPOLOGY + ("valid",)), (where, "body fields"))
        for key in TOPOLOGY:
            check(type(body[key]) is int and body[key] > 0, (where, key))
        check(body["valid"] is True and body["solids"] == expected["solids"], (where, "solid"))
        if name not in case["targets"] and name == expected["origin"]:
            check((body["faces"], body["edges"]) == (6, 12), (where, "original box topology"))
            counts["kept_tools" if name in case["tools"] else "untouched"] += 1
        if name != expected["origin"]:
            counts["split_outputs"] += 1
        for key in HASHES:
            check(valid_hash(body[key]), (where, key))
        check(body["brep_sha256"] == body["full_sha256"], (where, "incremental shape"))
        check(body["metadata_sha256"] == body["full_metadata_sha256"], (where, "incremental ports"))
        geometry(body, expected, where, maxima)
        counts["bodies"] += 1


def retained(records, request, expected, label, counts):
    for name, case in request["cases"].items():
        previous = case["previous"]
        if previous is None or records[name]["status"] != "publish":
            continue
        earlier, later = (records[k]["bodies"] for k in (previous, name))
        for key in earlier.keys() & later.keys():
            old, new = earlier[key], later[key]
            if expected[name]["bodies"][key] != expected[previous]["bodies"][key]:
                check(old["brep_sha256"] != new["brep_sha256"], (label, name, key, "stale body"))
                counts["changed_bodies"] += 1
            else:
                check(all(old[field] == new[field] for field in HASHES + TOPOLOGY + ("origin",)),
                      (label, name, key, "changed unchanged body"))
                counts["unchanged_bodies"] += 1


def verify(batches, request, expected, local):
    check(isinstance(batches, list) and len(batches) == len(WIDTHS), "pool count")
    counts = Counter()
    maxima = {}
    for index, (width, batch) in enumerate(zip(WIDTHS, batches, strict=True)):
        check(type(batch["workers"]) is int and batch["workers"] == width
              and batch["worker_allocator"] is local, (index, "pool or allocator"))
        records = batch["records"]
        check(records.keys() == expected.keys(), (index, "cases"))
        for name, target in expected.items():
            case = request["cases"][name]
            proof(records[name], target, case, (index, name), counts, maxima)
            if index:
                first = batches[0]["records"][name]["bodies"]
                for key, body in records[name]["bodies"].items():
                    check(all(first[key][k] == body[k] for k in TOPOLOGY + HASHES + ("origin",)),
                          (index, name, key, "different from one worker"))
                    geometry(body, first[key], (index, name, key), {})
                    counts["matched_to_one_worker"] += 1
        retained(records, request, expected, index, counts)
    states = counts.pop("publish"), counts.pop("reject")
    return dict(pools=len(batches), states=sum(states), statuses=dict(publish=states[0], reject=states[1]),
                max_abs_error=maxima, **counts)


def controls(batches, request, expected, local):
    """Apply each semantic corruption to every pool, so pool comparison alone cannot catch it."""
    events = {}

    def detect(name, corrupt, *, last_only=False):
        trial = deepcopy(batches)
        for group in trial[-1:] if last_only else trial:
            corrupt(group["records"])
        try:
            verify(trial, request, expected, local)
        except ValueError as exc:
            events[name] = str(exc)
        else:
            raise ValueError(f"undetected corruption of {name}")

    def replace(name, value, *path):
        def mutate(records):
            row = records
            for key in path[:-1]:
                row = row[key]
            row[path[-1]] = value
        detect(name, mutate)

    for flag in FLAGS:
        replace(flag, False, "cut-keep", flag)
    base = ("union-cubes", "bodies", "base")
    replace("volume", 2000, *base, "volume_mm3")
    replace("centroid", 1, *base, "centroid_mm", 2)
    replace("bounds", 0, *base, "bounds_mm", 3)
    replace("wrong_origin", "tool", *base, "origin")
    replace("invalid", False, *base, "valid")
    replace("solid_count", 2, *base, "solids")
    replace("wrong_decision", "publish", "reject-ambiguous", "status")
    replace("wrong_code", "refused", "reject-twice", "code")
    replace("lost_revision", False, "reject-erased", "previous_revision_unchanged")
    replace("partial", {"base": {}}, "reject-last-target", "bodies")
    detect("missing_target", lambda r: r["cut-both"]["bodies"].pop("rail"))
    detect("missing_tool", lambda r: r["cut-keep"]["bodies"].pop("second"))
    detect("missing_spare", lambda r: r["cut-both"]["bodies"].pop("spare"))
    detect("unconsumed", lambda r: r["cut-both"]["bodies"].update(first=r["cut-keep"]["bodies"]["first"]))

    def exchange(records, case, a, b):
        outputs = records[case]["bodies"]
        outputs[a], outputs[b] = outputs[b], outputs[a]

    detect("swapped_sides", lambda r: exchange(r, "split-pair", "partA", "partB"))
    detect("swapped_targets", lambda r: exchange(r, "cut-both", "rail", "base"))
    detect("stale_split", lambda r: r["split-move"]["bodies"].update(r["split-pair"]["bodies"]))

    def flip(records, name, body, *keys):
        row = records[name]["bodies"][body]
        for key in keys:
            old = row[key]
            row[key] = ("1" if old[0] == "0" else "0") + old[1:]

    detect("incremental_shape", lambda r: flip(r, "cut-keep", "rail", "full_sha256"))
    detect("incremental_ports", lambda r: flip(r, "cut-keep", "base", "full_metadata_sha256"))
    detect("changed_spare", lambda r: flip(r, "cut-move", "spare", "metadata_sha256", "full_metadata_sha256"))
    detect("pool_shape", lambda r: flip(r, "split-left", "partA", "brep_sha256", "full_sha256"), last_only=True)
    detect("pool_ports", lambda r: flip(r, "split-right", "partB", "metadata_sha256", "full_metadata_sha256"),
           last_only=True)
    detect("pool_lineage", lambda r: flip(r, "split-left", "partA", "lineage_sha256"), last_only=True)
    detect("pool_faces", lambda r: r["split-left"]["bodies"]["partA"].update(faces=1), last_only=True)
    return events


def replay(path, request, expected, contract, local):
    record = decode(path.read_bytes())
    check("failure" not in record and record["dirty"] is False and record["seed"] == SEED
          and record["platform"] in ("linux", "win32")
          and record["worker_allocator"] is local and encode(record["input"]) == encode(request)
          and record["sha256"] == contract, (path, "recording metadata"))
    check(re.fullmatch("[0-9a-f]{40,64}", record["git_commit"]) is not None
          and record["run_id"] and set(record["programs"]) == {"kernel", "worker", "observer"}
          and all(valid_hash(v) for v in record["programs"].values()), (path, "program hashes"))
    check(record["sources"].items() >= contract.items() and OBSERVER in record["sources"]
          and all(valid_hash(v) for v in record["sources"].values()), (path, "source hashes"))
    batches = record["batches"]
    check(record["summary"] == verify(batches, request, expected, local), (path, "totals"))
    check(record["injections"] == controls(batches, request, expected, local), (path, "negative controls"))
    return record


def compare(record, previous, path, *, platform=False):
    check((record["worker_allocator"] is previous["worker_allocator"]) == platform
          and (record["platform"] != previous["platform"]) == platform
          and record["programs"]["kernel"] != previous["programs"]["kernel"]
          and record["git_commit"] == previous["git_commit"] and record["sources"] == previous["sources"]
          and record["input"] == previous["input"], "cross-build conditions")
    paired = rejected = bindings = 0
    maxima = {}
    differences = {"brep_sha256": [], "metadata_sha256": []}
    for batch, other in zip(record["batches"], previous["batches"], strict=True):
        for name, a in batch["records"].items():
            b = other["records"][name]
            check(a["status"] == b["status"], (name, "different decisions"))
            if a["status"] == "publish":
                check(a["bodies"].keys() == b["bodies"].keys(), (name, "different body IDs"))
                for key, body in a["bodies"].items():
                    prior = b["bodies"][key]
                    check(all(body[k] == prior[k] for k in TOPOLOGY + ("lineage_sha256",)),
                          (name, key, "topology or binding"))
                    for field in differences:
                        if body[field] != prior[field]:
                            check(platform, (name, key, "cross-build", field))
                            differences[field].append(f"{name}/{key}")
                    geometry(body, prior, (name, key), maxima)
                    bindings += 1
                paired += 1
            else:
                check(a["code"] == b["code"], (name, "refusal"))
                rejected += 1
    return dict(sha256=digest(path), paired_shapes=paired, paired_refusals=rejected,
                paired_bindings=bindings, paired_bodies=bindings,
                max_abs_error=maxima, digest_differences={k: dict(Counter(v)) for k, v in differences.items()})


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("out", type=Path)
    mode = cli.add_mutually_exclusive_group(required=True)
    mode.add_argument("--observer", type=Path)
    mode.add_argument("--replay", action="store_true")
    cli.add_argument("--compare", type=Path)
    cli.add_argument("--compare-platform", type=Path,
                     help="Replay two full recordings with the same allocator. Prints JSON.")
    cli.add_argument("--ci-smoke", action="store_true",
                     help="Separate check on a smaller hosted runner. Never qualifies 4 or 8 workers.")
    cli.add_argument("--require-local", action="store_true")
    args = cli.parse_args()
    if args.compare_platform and (not args.replay or args.compare or args.ci_smoke):
        cli.error("--compare-platform requires --replay with the full series and no --compare")
    if args.ci_smoke:
        if args.compare:
            cli.error("cross-build qualification requires the full series")
        WIDTHS[:] = [1, 2, 2, 1]
    local = args.require_local
    request, expected, contract = corpus()
    if args.compare_platform:
        paths = (args.out, args.compare_platform)
        before = [digest(p) for p in paths]
        records = [replay(p, request, expected, contract, local) for p in paths]
        result = compare(*records, args.compare_platform, platform=True)
        check(before == [digest(p) for p in paths], "platform recordings changed")
        result.update(git_commit=records[0]["git_commit"], dirty=False, seed=SEED, sources=records[0]["sources"],
                      inputs={r["platform"]: sha for r, sha in zip(records, before, strict=True)})
        print(encode(result).decode("ascii"))
        return
    if args.compare:
        prior_hash = digest(args.compare)
        prior = replay(args.compare, request, expected, contract, not local)
    if args.observer:
        check(not args.out.exists() and args.out.parent.is_dir(), "fresh output required")
        exe = args.observer.resolve(strict=True)
        record = dict(git_commit=clean(), dirty=False, run_id=args.out.stem, seed=SEED,
                      input=request, worker_allocator=local, sha256=contract, platform=sys.platform,
                      sources=sources(contract), programs=binaries(exe))
        try:
            raw = subprocess.check_output([exe], cwd=ROOT, input=encode(request), timeout=180,
                                          env={**os.environ, "OPUS_COMPUTE_SLOTS": str(max(WIDTHS))})
            record["batches"] = decode(raw)
            record["summary"] = verify(record["batches"], request, expected, local)
            record["injections"] = controls(record["batches"], request, expected, local)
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
