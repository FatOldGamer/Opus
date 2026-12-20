"""Independent face-hole recording, verification, negative controls and replay."""

import argparse
from collections import Counter
from copy import deepcopy
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import re
import runpy
import subprocess
import sys


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
RULE = ROOT / "bench/audit/criteria/m55-face-hole.md"
CORPUS = ROOT / "bench/audit/proposals/m55-face-hole"
SEALED = {
    "cases.json": "6823f7106c645f866f68149d90dd12c755f4136caf45d2d2e0b4726c79c828db",
    "expected.json": "1e2d1af0d377f2aa901f190a6d37c0bba14501c91a4fbea6fabe25fbae9fd4b5",
    "orakel.py": "25e5086a9ea5414a86c24cf7ac8ea5de0c34c73c8f5447a672b79380de44f2ba",
}
OBSERVER = "product/cli/examples/opus-face-hole.rs"
WIDTHS = [1, 2, 4, 8, 8, 4, 2, 1]
HASHES = ("brep_sha256", "metadata_sha256", "full_sha256", "full_metadata_sha256", "lineage_sha256")
TOPOLOGY = ("faces", "edges")
FLAGS = ("source_unchanged", "valid", "saved", "incremental_equal")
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
    check(__debug__, "oracle requires Python assertions")
    for name, sealed in SEALED.items():
        check(digest(CORPUS / name) == sealed, (name, "frozen corpus changed"))
    request = decode((CORPUS / "cases.json").read_bytes())
    request["widths"] = WIDTHS
    expected = decode((CORPUS / "expected.json").read_bytes())
    check(runpy.run_path(str(CORPUS / "orakel.py"))["calculate"]() == expected, "oracle drift")
    files = [CORPUS / name for name in SEALED] + [RULE, HERE / "contract.md", HERE / "run.py"]
    contract = {p.relative_to(ROOT).as_posix(): digest(p) for p in files}
    return request, expected, contract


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


def wall_position(centre, target, curved, eps, label, maxima):
    # A radial hole's wall is symmetric about its axis, but its centroid need
    # not be halfway along the axis. In each case use the *resolved* face.
    check(isinstance(centre, list) and len(centre) == 3 and all(map(number, centre)), (label, "wall centre"))
    start, end, axis = target["entry_mm"], target["end_mm"], target["inward"]
    depth = math.dist(start, end)
    distance = math.fsum((centre[i] - start[i]) * axis[i] for i in range(3))
    check(0 < distance < depth, (label, "wall outside bore"))
    along = distance if curved else depth / 2
    point = [start[i] + along * axis[i] for i in range(3)]
    near(centre, point, eps, label, maxima, "wall_centre_mm")


def proof(row, target, curved, label, counts, maxima):
    check(row["status"] == target["status"], (label, "status"))
    check(row["source_unchanged"] is True, (label, "modified source"))
    check(row["holes"].keys() == target["holes"].keys(), (label, "centre ids"))
    counts[row["status"]] += 1
    if row["status"] == "reject":
        check(row.keys() == target.keys() | {"source_unchanged", "code"}, (label, "refusal fields"))
        check(row["previous_revision_unchanged"] is True, (label, "modified published revision"))
        check(isinstance(row["code"], str) and row["code"].strip(), (label, "missing refusal code"))
        return row["code"]
    check(row.keys() == target.keys() | set(HASHES + FLAGS + TOPOLOGY), (label, "observation fields"))
    for key in TOPOLOGY:
        check(type(row[key]) is int and row[key] > 0, (label, key))
    for key in FLAGS:
        check(row[key] is True, (label, key))
    for key in HASHES:
        check(valid_hash(row[key]), (label, key))
    check(row["brep_sha256"] == row["full_sha256"], (label, "incremental shape"))
    check(row["metadata_sha256"] == row["full_metadata_sha256"], (label, "incremental ports"))
    length, integral = (1e-6, 5e-4) if curved else (1e-7, 1e-7)
    near(row["final_mm3"], target["final_mm3"], integral, label, maxima, "final_mm3")
    bindings = {}
    for key, wanted in target["holes"].items():
        hole = row["holes"][key]
        item = (*label, key)
        check(hole.keys() == wanted.keys(), (item, "hole fields"))
        for field in ("entry_mm", "end_mm", "inward", "removed_mm3"):
            eps = {"inward": 1e-10, "removed_mm3": integral}.get(field, length)
            near(hole[field], wanted[field], eps, item, maxima, field)
        for role in ("wall", "floor"):
            face, oracle = hole[role], wanted[role]
            loc = (*item, role)
            if oracle is None:
                check(face is None, (loc, "through hole has a floor"))
                continue
            check(isinstance(face, dict) and face.keys() == oracle.keys() | {"ref_id", "resolved", "centre_mm"},
                  (loc, "face fields"))
            check(face["identity"] == oracle["identity"] and face["resolved"] is True, (loc, "binding"))
            ref = face["ref_id"]
            check(isinstance(ref, str) and ref.strip() and ref not in bindings.values(), (loc, "ref_id"))
            bindings[key, role] = ref
            near(face["area_mm2"], oracle["area_mm2"], integral, loc, maxima, role + "_area_mm2")
            if role == "wall":
                wall_position(face["centre_mm"], wanted, curved, length, loc, maxima)
            else:
                near(face["centre_mm"], oracle["centre_mm"], length, loc, maxima, "floor_centre_mm")
            counts[role] += 1
    return row["brep_sha256"], row["metadata_sha256"], bindings, row["lineage_sha256"], row["faces"], row["edges"]


def verify(batches, request, expected, local):
    check(isinstance(batches, list) and len(batches) == len(WIDTHS), "pool count")
    reference = {}
    counts = Counter()
    maxima = {"planar": {}, "radial": {}}
    for index, (width, batch) in enumerate(zip(WIDTHS, batches, strict=True)):
        check(type(batch["workers"]) is int and batch["workers"] == width
              and batch["worker_allocator"] is local, (index, "pool or allocator"))
        records = batch["records"]
        check(records.keys() == expected.keys(), (index, "cases"))
        results = {}
        for name, oracle in expected.items():
            curved = request["cases"][name]["support"] == "mantle"
            errors = maxima["radial" if curved else "planar"]
            results[name] = proof(records[name], oracle, curved, (index, name), counts, errors)
        initial = results["two-front"]
        for edited in ("two-front-reordered", "two-front-moved"):
            check(results[edited][2] == initial[2], (index, edited, "lost or swapped persistent reference"))
            counts["retained_references"] += len(initial[2])
        check(results["two-front-moved"][0] != results["two-front-reordered"][0], (index, "stale body"))
        if index:
            for name, value in results.items():
                check(value == reference[name], (index, name, "different from one worker"))
                if records[name]["status"] == "publish":
                    counts["matched_to_one_worker"] += 1
        else:
            reference = results
    return dict(pools=len(batches), states=counts["publish"] + counts["reject"],
                statuses={k: counts[k] for k in ("publish", "reject")},
                walls=counts["wall"], floors=counts["floor"],
                retained_references=counts["retained_references"],
                matched_to_one_worker=counts["matched_to_one_worker"], max_abs_error=maxima)


def controls(batches, request, expected, local):
    """Repeat semantic corruptions in every pool so pool comparison cannot catch them."""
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

    case = "radial-wide-blind"
    path = (case, "holes", "p")
    for flag in FLAGS:
        replace(flag, False, case, flag)
    for field in ("entry_mm", "end_mm", "inward"):
        replace(field, 3, *path, field, 0)
    replace("flat_radial_volume", 25 * math.pi * 5, *path, "removed_mm3")
    replace("final_mm3", 0, case, "final_mm3")
    replace("wall_area", 2 * math.pi * 5 * 5, *path, "wall", "area_mm2")
    replace("floor_area", 0, *path, "floor", "area_mm2")
    replace("floor_centre", [0, 0, 0], *path, "floor", "centre_mm")
    replace("wrong_role", ["bore", "p", "floor"], *path, "wall", "identity")
    replace("unresolved", False, *path, "wall", "resolved")
    replace("extra_floor", {}, "radial-through", "holes", "p", "floor")
    replace("missing_floor", None, *path, "floor")
    replace("status", "publish", "reject-missing", "status")
    replace("publication", False, "reject-partial", "previous_revision_unchanged")
    replace("partial", {"a": {}}, "reject-partial", "holes")

    def exchange(records, case_id, role, field):
        a, b = (records[case_id]["holes"][point][role] for point in "ab")
        a[field], b[field] = b[field], a[field]

    detect("same_area_wrong_wall", lambda r: exchange(r, "two-front-moved", "wall", "centre_mm"))
    detect("swapped_wall", lambda r: exchange(r, "two-front-reordered", "wall", "ref_id"))
    detect("swapped_floor", lambda r: exchange(r, "two-front-moved", "floor", "ref_id"))

    def flip(records, *keys):
        row = records["front-through"]
        for key in keys:
            old = row[key]
            row[key] = ("1" if old[0] == "0" else "0") + old[1:]

    detect("incremental_shape", lambda r: flip(r, "full_sha256"))
    detect("incremental_ports", lambda r: flip(r, "full_metadata_sha256"))
    detect("pool_shape", lambda r: flip(r, "brep_sha256", "full_sha256"), last_only=True)
    detect("pool_ports", lambda r: flip(r, "metadata_sha256", "full_metadata_sha256"), last_only=True)
    detect("pool_lineage", lambda r: flip(r, "lineage_sha256"), last_only=True)
    detect("pool_faces", lambda r: r["front-through"].update(faces=1), last_only=True)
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


def compare_geometry(a, b, curved, name, maxima):
    length, integral = (1e-6, 5e-4) if curved else (1e-7, 1e-7)
    near(a["final_mm3"], b["final_mm3"], integral, name, maxima, "final_mm3")
    for point, hole in a["holes"].items():
        other = b["holes"][point]
        for field in ("entry_mm", "end_mm", "inward", "removed_mm3"):
            eps = {"inward": 1e-10, "removed_mm3": integral}.get(field, length)
            near(hole[field], other[field], eps, (name, point), maxima, field)
        for role in ("wall", "floor"):
            if hole[role] is not None:
                for key, eps in (("centre_mm", length), ("area_mm2", integral)):
                    near(hole[role][key], other[role][key], eps, (name, point), maxima, role + "_" + key)


def compare(record, previous, path, *, platform=False):
    check((record["worker_allocator"] is previous["worker_allocator"]) == platform
          and (record["platform"] != previous["platform"]) == platform
          and record["programs"]["kernel"] != previous["programs"]["kernel"]
          and record["git_commit"] == previous["git_commit"] and record["sources"] == previous["sources"]
          and record["input"] == previous["input"], "cross-build conditions")
    paired = rejected = bindings = 0
    maxima = {"planar": {}, "radial": {}}
    differences = {"brep_sha256": [], "metadata_sha256": []}
    for batch, other in zip(record["batches"], previous["batches"], strict=True):
        for name, a in batch["records"].items():
            b = other["records"][name]
            check(a["status"] == b["status"], (name, "different decisions"))
            if a["status"] == "publish":
                check(all(a[k] == b[k] for k in TOPOLOGY + ("lineage_sha256",)), (name, "topology"))
                for field in differences:
                    if a[field] != b[field]:
                        check(platform, (name, "cross-build", field))
                        differences[field].append(name)
                curved = record["input"]["cases"][name]["support"] == "mantle"
                compare_geometry(a, b, curved, name, maxima["radial" if curved else "planar"])
                for point, hole in a["holes"].items():
                    for role in ("wall", "floor"):
                        if hole[role] is not None:
                            check(hole[role]["ref_id"] == b["holes"][point][role]["ref_id"],
                                  (name, point, role, "cross-build references"))
                            bindings += 1
                paired += 1
            else:
                check(a["code"] == b["code"], (name, "different refusal codes"))
                rejected += 1
    return dict(sha256=digest(path), paired_shapes=paired, paired_refusals=rejected, paired_bindings=bindings,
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
