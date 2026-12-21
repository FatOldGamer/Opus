"""Independent multi-edge recording, verification, negative controls and replay."""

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

from oracle import BACK, CASES, FRONT, calculate


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
RULE = ROOT / "bench/audit/criteria/m55-multi-edge.md"
CASES_SHA256 = "d33feebb6c2c3ba8ec72da75c840b200668511c69048e04b276fc6c5875ec862"
OBSERVER = "product/cli/examples/opus-multi-edge.rs"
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


def stock_pin(name):
    if name is None:
        return None
    role, _, segment = name.partition(":")
    if not segment:
        role = "cap_" + role
    entities = segment.split("→") if segment else list("ABCD")
    return dict(name=name, expected=dict(feature="block", operation="extrude", role=role, entities=entities))


def transition_pin(origin, kind):
    feature, edge, role = origin
    lineage = [dict(feature=feature, operation="opus." + kind, owner="opus.occt", version=1)]
    entities = [edge, "block", *stock_pin(edge)["expected"]["entities"]]
    name = f"transition:{len(feature.encode())}:{feature}:{edge}"
    return dict(name=name, expected=dict(feature=feature, operation="edge_finish", role=role,
                                         entities=entities, lineage=lineage))


PINS = ("source_id", "support_id", "ref_id")


def pins(item, edge, target, kind, label):
    check(item.keys() == {"origin", "fragments", *PINS}, (label, "selection fields"))
    check(item["origin"] == target["origin"], (label, "origin"))
    single = len(target["fragments"]) == 1
    result = transition_pin(target["origin"], kind) if single else None
    wanted = stock_pin(edge), stock_pin(target["support"]), result
    for field, pin in zip(PINS, wanted, strict=True):
        raw = item[field]
        if pin is None:
            check(raw is None, (label, field, "expected no binding"))
        else:
            check(isinstance(raw, str) and encode(decode(raw)) == encode(pin), (label, field, "binding"))


def ordered(items, key, axis):
    # Only for comparing measurements within an already identified source.
    # Split pieces lie on opposite sides in X and contacts differ in Z.
    return sorted(items[key], key=lambda part: part["centre_mm"][axis])


def geometry(actual, target, notch, label, maxima):
    length, integral = (1e-6, 5e-4) if notch else (1e-7, 1e-7)
    near(actual["final_mm3"], target["final_mm3"], integral, label, maxima, "final_mm3")
    for edge, wanted in target["finishes"].items():
        item = actual["finishes"][edge]
        loc = (*label, edge)
        check(len(item["fragments"]) == len(wanted["fragments"]), (loc, "fragments"))
        for face, oracle in zip(ordered(item, "fragments", 0), ordered(wanted, "fragments", 0), strict=True):
            check(face.keys() == oracle.keys(), (loc, "fragment fields"))
            if oracle["radius_mm"] is None:
                check(face["radius_mm"] is None, (loc, "expected plane"))
            else:
                near(face["radius_mm"], oracle["radius_mm"], length, loc, maxima, "radius_mm")
            near(face["area_mm2"], oracle["area_mm2"], integral, loc, maxima, "area_mm2")
            near(face["centre_mm"], oracle["centre_mm"], length, loc, maxima, "face_centre_mm")
            check(len(face["lines"]) == 2, (loc, "contact count"))
            for line, axis in zip(ordered(face, "lines", 2), ordered(oracle, "lines", 2), strict=True):
                check(line.keys() == axis.keys(), (loc, "line fields"))
                near(line["length_mm"], axis["length_mm"], length, loc, maxima, "length_mm")
                near(line["centre_mm"], axis["centre_mm"], length, loc, maxima, "line_centre_mm")


def proof(row, target, case, label, counts, maxima):
    check(row["status"] == target["status"], (label, "status"))
    check(row["source_unchanged"] is True, (label, "modified source"))
    check(row["finishes"].keys() == target["finishes"].keys(), (label, "selection"))
    counts[row["status"]] += 1
    if row["status"] == "reject":
        fields = {"status", "code", "edge", "finishes", "source_unchanged", "previous_revision_unchanged"}
        check(row.keys() == fields, (label, "refusal fields"))
        check(row["previous_revision_unchanged"] is True, (label, "modified published revision"))
        check(row["code"] == target["code"], (label, "refusal code", row["code"]))
        check(row["edge"] in target["diagnostic_edges"], (label, "diagnostic edge", row["edge"]))
        return row["code"], row["edge"]
    check(row.keys() == target.keys() | set(HASHES + FLAGS + TOPOLOGY), (label, "observation fields"))
    for key in TOPOLOGY:
        check(type(row[key]) is int and row[key] > 0, (label, key))
    if not case.get("notch") and not label[1].endswith("-corner"):
        n = len(case["edges"])
        check((row["faces"], row["edges"]) == (6 + n, 12 + 3*n), (label, "prism topology"))
    for key in FLAGS:
        check(row[key] is True, (label, key))
    for key in HASHES:
        check(valid_hash(row[key]), (label, key))
    check(row["brep_sha256"] == row["full_sha256"], (label, "incremental shape"))
    check(row["metadata_sha256"] == row["full_metadata_sha256"], (label, "incremental ports"))
    notch = case.get("notch", False)
    geometry(row, target, notch, label, maxima["notch" if notch else "block"])
    bindings = {}
    for edge, wanted in target["finishes"].items():
        item = row["finishes"][edge]
        pins(item, edge, wanted, case["kind"], (*label, edge))
        bindings[edge] = tuple(item[field] for field in PINS)
        counts["sources"] += 1
        counts["supports"] += int(item["support_id"] is not None)
        counts["transitions"] += int(item["ref_id"] is not None)
        counts["fragments"] += len(item["fragments"])
        counts["lines"] += sum(len(face["lines"]) for face in item["fragments"])
    return bindings, *(row[field] for field in HASHES + TOPOLOGY)


def retained(records, request, label, counts):
    for name, case in request["cases"].items():
        later = records[name]
        if "prior" not in case or later["status"] != "publish":
            continue
        earlier = records[case["prior"]]
        for edge, item in later["finishes"].items():
            before = earlier["finishes"][edge]
            for key in ("source_id", "ref_id"):
                if item[key] is not None:
                    check(item[key] == before[key], (label, name, edge, key, "changed binding"))
                    counts["retained_references"] += 1
        if not name.endswith("-reordered"):
            check(later["brep_sha256"] != earlier["brep_sha256"], (label, name, "stale body"))


def verify(batches, request, expected, local):
    check(isinstance(batches, list) and len(batches) == len(WIDTHS), "pool count")
    reference = {}
    counts = Counter()
    maxima = {"block": {}, "notch": {}}
    for index, (width, batch) in enumerate(zip(WIDTHS, batches, strict=True)):
        check(type(batch["workers"]) is int and batch["workers"] == width
              and batch["worker_allocator"] is local, (index, "pool or allocator"))
        records = batch["records"]
        check(records.keys() == expected.keys(), (index, "cases"))
        results = {}
        for name, target in expected.items():
            case = request["cases"][name]
            results[name] = proof(records[name], target, case, (index, name), counts, maxima)
        retained(records, request, index, counts)
        if index:
            for name, value in results.items():
                check(value == reference[name], (index, name, "different from one worker"))
                if records[name]["status"] == "publish":
                    counts["matched_to_one_worker"] += 1
        else:
            reference = results
    states = counts.pop("publish"), counts.pop("reject")
    return dict(pools=len(batches), states=sum(states), statuses=dict(publish=states[0], reject=states[1]),
                max_abs_error=maxima, **counts)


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

    case = "fillet-pair"
    path = (case, "finishes", FRONT)
    face = (*path, "fragments", 0)
    for flag in FLAGS:
        replace(flag, False, case, flag)
    replace("radius", 3, *face, "radius_mm")
    replace("rounded_chamfer", 2, "chamfer-pair", "finishes", BACK, "fragments", 0, "radius_mm")
    replace("contact_length", 39, *face, "lines", 0, "length_mm")
    replace("contact_position", [20, 2, 8], *face, "lines", 1, "centre_mm")
    replace("transition_area", 80, *face, "area_mm2")
    replace("transition_centre", [20, 1, 9], *face, "centre_mm")
    replace("wrong_origin", ["finish", BACK, "transition"], *path, "origin")
    replace("lost_pin", None, *path, "ref_id")
    replace("corner_double_count", 9600 - 64 * 2, "chamfer-corner", "final_mm3")
    reject = "reject-chamfer-support"
    replace("wrong_decision", "publish", reject, "status")
    replace("wrong_code", "feature.fillet.refused", reject, "code")
    replace("wrong_edge", FRONT, reject, "edge")
    replace("lost_revision", False, reject, "previous_revision_unchanged")
    replace("partial", {FRONT: {}}, reject, "finishes")

    def exchange(records, field):
        a, b = (records["fillet-reordered"]["finishes"][edge] for edge in (FRONT, BACK))
        a[field], b[field] = b[field], a[field]

    for key in ("source_id", "ref_id", "fragments"):
        detect("swapped_" + key, lambda r: exchange(r, key))

    def wrong_side(records, field):
        # The two choices give exactly the same volume.
        item = records["chamfer-from-wall"]["finishes"][FRONT]
        item[field] = records["chamfer-from-cap"]["finishes"][FRONT][field]

    detect("other_support", lambda r: wrong_side(r, "support_id"))
    detect("other_setbacks", lambda r: wrong_side(r, "fragments"))

    def fragments(records):
        return records["fillet-notch"]["finishes"][FRONT]["fragments"]

    detect("missing_fragment", lambda r: fragments(r).pop())
    detect("extra_fragment", lambda r: fragments(r).append(fragments(r)[0]))
    detect("missing_contact", lambda r: fragments(r)[0]["lines"].pop())

    def flip(records, *keys):
        row = records[case]
        for key in keys:
            old = row[key]
            row[key] = ("1" if old[0] == "0" else "0") + old[1:]

    detect("incremental_shape", lambda r: flip(r, "full_sha256"))
    detect("incremental_ports", lambda r: flip(r, "full_metadata_sha256"))
    detect("pool_shape", lambda r: flip(r, "brep_sha256", "full_sha256"), last_only=True)
    detect("pool_ports", lambda r: flip(r, "metadata_sha256", "full_metadata_sha256"), last_only=True)
    detect("pool_lineage", lambda r: flip(r, "lineage_sha256"), last_only=True)
    detect("pool_faces", lambda r: r["fillet-corner"].update(faces=1), last_only=True)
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
    maxima = {"block": {}, "notch": {}}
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
                notch = record["input"]["cases"][name].get("notch", False)
                geometry(a, b, notch, (name,), maxima["notch" if notch else "block"])
                for edge, item in a["finishes"].items():
                    for field in PINS:
                        check(item[field] == b["finishes"][edge][field],
                              (name, edge, field, "cross-build references"))
                        bindings += int(item[field] is not None)
                paired += 1
            else:
                check((a["code"], a["edge"]) == (b["code"], b["edge"]), (name, "refusal"))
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
