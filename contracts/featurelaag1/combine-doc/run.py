"""Verify the stored multi-body commands and a parameterized part through the product."""

import argparse
from collections import Counter
from copy import deepcopy
from importlib.util import module_from_spec, spec_from_file_location
from math import pi
import os
from pathlib import Path
import re
import subprocess
import sys


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
PREVIOUS = HERE.parent / "multi-body"
# Load the original, unchanged independent grid oracle and all of its tests.
spec = spec_from_file_location("body_checks", PREVIOUS / "run.py")
grid = module_from_spec(spec)
sys.path.insert(0, str(PREVIOUS))
try:
    spec.loader.exec_module(grid)
finally:
    sys.path.pop(0)
check, digest, near = grid.check, grid.digest, grid.near
RULE = ROOT / "bench/audit/criteria/m55-combine-doc.md"
OBSERVER = "product/cli/examples/opus-combine-doc.rs"
SCENARIO_SHA256 = "9f37316888158a2e2132e5fb55a6a5e79565743f4f70799d059e97af715bf871"
EPS = 1e-7


def inputs():
    request, expected, contract = grid.corpus()
    fixture = HERE / "cases.json"
    check(digest(fixture) == SCENARIO_SHA256, "changed scenario")
    request["scenario"] = grid.decode(fixture.read_bytes())
    for item in [RULE, HERE / "run.py", HERE / "contract.md", fixture]:
        contract[item.relative_to(ROOT).as_posix()] = digest(item)
    return request, expected, contract


def swept(feature, edge):
    return dict(name="swept:" + "→".join(edge),
                expected=dict(feature=feature, operation="extrude", role="swept", entities=list(edge)))


def old_doc(case):
    split = []
    for choice in case["split"]:
        face = swept(choice["target"], {"left": "DA", "right": "BC"}[choice["face"]])
        split.append({**choice, "face": face})
    op = {key: case[key] for key in ("targets", "tools", "mode", "keep_tools")}
    command = dict(id="combine", split=split, **op)
    feature = dict(kind="opus.combine", operation_version=1, id="combine", command=command)
    return dict(title="Bodies", parameters=[], profile=[], bodies=case["bodies"],
                sketch=dict(points=[], lines=[], circles=[], constraints=[]), features=[feature])


def storage(disk, row, doc, reused, retained, previous, label, counts):
    check(disk["saved"] is True and disk["file_unchanged"] is True and grid.valid_hash(disk["sha256"]),
          (label, "file modified or not saved"))
    check(grid.encode(disk["reopened"]) == grid.encode(doc), (label, "reopened document"))
    check(disk["previous"] == previous, (label, "wrong base revision"))
    counts["reopened"] += 1
    if row["status"] == "reject":
        check(disk["revision"] == previous and disk["full_code"] == row["code"], (label, "cold rejection"))
        counts["unchanged_after_reject"] += 1
        return
    check(disk["revision"] == previous + 1 and disk["same_document"] is True, (label, "wrong publication"))
    check(disk["reused_sources"] == sorted(reused), (label, "source identity", disk["reused_sources"]))
    check(disk["retained"] == sorted(retained), (label, "untouched bodies"))
    steps = list(range(len(doc["features"])))
    check(disk["full_recomputed"] == steps and disk["full_reused"] == [], (label, "cold trace"))
    check(sorted(disk["recomputed"] + disk["reused"]) == steps, (label, "incremental trace"))
    counts["retained_sources"] += len(disk["reused_sources"])
    counts["retained_outputs"] += len(disk["retained"])


def old_files(batch, request, index, counts):
    cases = request["cases"]
    check(batch["documents"].keys() == cases.keys(), "document coverage")
    for name, case in cases.items():
        prev = case
        revision = 0
        while prev["previous"]:
            prev = cases[prev["previous"]]
            revision += 1
        prior = cases[case["previous"]] if revision else case
        reused = [b["id"] for b in case["bodies"] if b in prior["bodies"]]
        retained = [b["id"] for b in case["bodies"] if b["id"] not in case["targets"]
                    and (case["keep_tools"] or b["id"] not in case["tools"])]
        storage(batch["documents"][name], batch["records"][name], old_doc(case),
                reused, retained, revision, (index, name), counts)


def expected_bodies(width, slot, drilled):
    # First moments of a positive prism minus a through-prism and a blind cylinder.
    stock, notch, bore = width * 30 * 10, slot * 10 * 10, 16 * pi if drilled else 0
    volume = stock - notch - bore
    x = (stock * width / 2 - notch * (20 + slot / 2) - bore * 8) / volume
    y = (stock * 15 - notch * 15 - bore * 2) / volume

    def body(key, v, box, centre):
        return dict(origin=key, solids=1, bounds_mm=box, volume_mm3=v, centroid_mm=centre)

    return dict(
        base=body("base", volume, [0, 0, 0, width, 30, 10], [x, y, 5]),
        tool=body("tool", slot * 10 * 12, [20, 10, -1, 20 + slot, 20, 11], [20 + slot / 2, 15, 5]),
        spare=body("spare", 125, [60, 0, 0, 65, 5, 5], [62.5, 2.5, 2.5]),
    )


def bore_pin(role):
    origin = dict(feature="bore", operation="face_hole", role="bore_" + role, entities=["p"],
                  lineage=[dict(feature="bore", operation="opus.face-hole", version=1, owner="opus.occt")])
    return dict(name=f"bore:4:bore:{role}:p", expected=origin)


def references(actual, width, label, counts, maxima):
    a = 10 * width - 4 * pi
    centre_x = (10 * width * width / 2 - 4 * pi * 8) / a
    wanted = {
        "support": (swept("base", "AB"), [4, a, centre_x, 0, 5]),
        "wall": (bore_pin("wall"), [4, 16 * pi, 8, 2, 5]),
        "floor": (bore_pin("floor"), [4, 4 * pi, 8, 4, 5]),
    }
    faces = actual["faces"]
    check(faces.keys() == wanted.keys(), (label, "faces"))
    seen = set()
    for role, (pin, witness) in wanted.items():
        face = faces[role]
        check(face["pin"] == pin and face["status"] == "resolved", (label, role, "pin", face["pin"]))
        check(len(face["indices"]) == 1, (label, role, "membership"))
        key, orientation = face["indices"][0]
        check(key > 0 and key not in seen and orientation in (0, 1), (label, role, "member"))
        seen.add(key)
        near(face["witness"], [witness], EPS, (label, role), maxima, role + "_witness")
        counts["resolved_faces"] += 1
    bores = actual["bores"]
    check(len(bores) == 1 and bores[0][0] == "p", (label, "bore ID"))
    for key, value in dict(entry=[8, 0, 5], axis=[0, 1, 0], end=[8, 4, 5], removed=16 * pi).items():
        near(bores[0][1][key], value, EPS, label, maxima, key)
    counts["bores"] += 1


def restored(row, now, original, label):
    check(row["revision"] == now and row["original_revision"] == original
          and all(row[k] is True for k in ("same_snapshot", "same_document", "same_bodies")),
          (label, "history or revision"))


def inspect(series, input_case, index, counts, maxima):
    rows = series["states"]
    doc = deepcopy(input_case["source"])
    doc["features"] = [input_case["combine"]]
    all_ids = {"base", "tool", "spare"}
    retained = {"spare", "tool"}
    change = [None, None, "base", "tool"]
    dims = [(44, 4), (44, 4), (50, 4), (50, 8)]
    for i, (state, (width, slot)) in enumerate(zip(rows, dims, strict=True)):
        label = (index, "edits", i)
        if i == 1:
            doc["features"].append(dict(input_case["hole"], support=swept("base", "AB")))
        doc["parameters"] = [["W", f"{width} mm"], ["S", f"{slot} mm"]]
        row, disk = state["row"], state["disk"]
        target = dict(status="publish", bodies=expected_bodies(width, slot, i != 0))
        grid.proof(row, target, input_case["combine"]["command"], label, counts, maxima)
        storage(disk, row, doc, all_ids - {change[i]}, retained, i, label, counts)
        if i:
            references(state["references"], width, label, counts, maxima)
            prior = rows[i-1]["row"]["bodies"]
            for key, body in row["bodies"].items():
                changed = key in ("base", change[i])
                check((body["brep_sha256"] != prior[key]["brep_sha256"]) == changed,
                      (label, key, "missing or unexpected shape change"))
        if change[i]:
            check(disk["recomputed"] == [0, 1] and not disk["reused"], (label, "stale feature"))
            counts["change_" + change[i]] += 1
    restored(series["undo"], 5, 3, (index, "undo"))
    restored(series["redo"], 6, 4, (index, "redo"))
    bookmarks = series["bookmarks"]
    check(bookmarks["same_document"] is True and bookmarks["same_bodies"] is True
          and grid.valid_hash(bookmarks["sha256"]), (index, "bookmarks"))
    references(bookmarks["references"], 50, (index, "bookmarks"), counts, maxima)
    check(bookmarks["references"] == rows[-1]["references"], (index, "changed bookmarks"))
    counts["undo_redo"] += 1
    counts["reopened_bookmarks"] += 1
    refusal = series["refusal"]
    doc["features"][0] = deepcopy(doc["features"][0])
    doc["features"][0]["command"]["targets"] = [input_case["unknown_target"]]
    grid.proof(refusal["row"], dict(status="reject", bodies={}, code="invalid_selection"),
               {}, (index, "unknown target"), counts, maxima)
    storage(refusal["disk"], refusal["row"], doc, [], [], 6, (index, "unknown target"), counts)
    restored(refusal["restored"], 6, 4, (index, "refusal"))


def verify(batches, request, expected, local):
    original = grid.verify(batches, request, expected, local)
    files, extras, maxima = Counter(), Counter(), {}
    for i, batch in enumerate(batches):
        old_files(batch, request, i, files)
        inspect(batch["scenario"], request["scenario"], i, extras, maxima)
        for j, state in enumerate(batch["scenario"]["states"]):
            first = batches[0]["scenario"]["states"][j]["row"]["bodies"]
            for key, body in state["row"]["bodies"].items():
                check(all(first[key][k] == body[k] for k in grid.TOPOLOGY + grid.HASHES + ("origin",)),
                      (i, j, key, "worker inconsistency"))
    return dict(original=original, documents=files, scenario=extras, max_abs_error=maxima)


def controls(batches, request, expected, local):
    events = grid.controls(batches, request, expected, local)

    def corruption(key, value, *path):
        trial = deepcopy(batches[-1])
        row = trial
        for field in path[:-1]:
            row = row[field]
        row[path[-1]] = value
        try:
            old_files(trial, request, 0, Counter())
            inspect(trial["scenario"], request["scenario"], 0, Counter(), {})
        except ValueError as exc:
            events[key] = str(exc)
        else:
            raise ValueError(f"undetected {key}")

    corruption("command", "cut", "documents", "union-cubes", "reopened", "features", 0, "command", "mode")
    corruption("file", False, "documents", "split-pair", "file_unchanged")
    corruption("cold_refusal", "invalid_selection", "documents", "reject-last-target", "full_code")
    states = ("scenario", "states")
    corruption("tool_rebuilt", ["spare"], *states, 2, "disk", "reused_sources")
    corruption("stale_step", [1], *states, 3, "disk", "recomputed")
    corruption("wrong_volume", 0, *states, 2, "row", "bodies", "base", "volume_mm3")
    corruption("wrong_bookmark", "tool", "scenario", "bookmarks", "references",
               "faces", "support", "pin", "expected", "feature")
    corruption("floor_y", 8, *states, 3, "references", "faces", "floor", "witness", 0, 3)
    corruption("lost_wall", "missing", *states, 2, "references", "faces", "wall", "status")
    corruption("undo", False, "scenario", "undo", "same_snapshot")
    corruption("redo", False, "scenario", "redo", "same_document")
    corruption("damaged_by_rejection", False, "scenario", "refusal", "restored", "same_bodies")
    return events


def replay(path, request, expected, contract):
    record = grid.decode(path.read_bytes())
    check("failure" not in record and record["dirty"] is False and record["seed"] == grid.SEED
          and record["platform"] in ("linux", "win32") and record["sha256"] == contract
          and grid.encode(record["input"]) == grid.encode(request), "record metadata")
    check(re.fullmatch("[0-9a-f]{40,64}", record["git_commit"]) and record["run_id"]
          and set(record["programs"]) == {"kernel", "worker", "observer"}
          and all(grid.valid_hash(h) for h in record["programs"].values()), "build identity")
    check(record["sources"].items() >= contract.items() and OBSERVER in record["sources"]
          and all(grid.valid_hash(h) for h in record["sources"].values()), "source identity")
    local = record["worker_allocator"]
    check(type(local) is bool, "allocator")
    batches = record["batches"]
    check(record["summary"] == verify(batches, request, expected, local), "summary")
    check(record["injections"] == controls(batches, request, expected, local), "negative controls")
    return record


def compare(first, other, path):
    platform = first["platform"] != other["platform"]
    report = grid.compare(first, other, path, platform=platform)
    differences = Counter()
    maxima = {}
    count = 0
    for i, (a, b) in enumerate(zip(first["batches"], other["batches"], strict=True)):
        for j, (s, t) in enumerate(zip(a["scenario"]["states"], b["scenario"]["states"], strict=True)):
            check(s["disk"]["reopened"] == t["disk"]["reopened"], (i, j, "saved document mismatch"))
            for key, body in s["row"]["bodies"].items():
                prior = t["row"]["bodies"][key]
                check(all(body[k] == prior[k] for k in grid.TOPOLOGY + ("lineage_sha256",)),
                      (i, j, key, "changed topology"))
                for name in ("brep_sha256", "metadata_sha256"):
                    if prior[name] != body[name]:
                        check(platform, (i, j, key, "cross-build", name))
                        differences[f"{j}/{key}/{name}"] += 1
                grid.geometry(body, prior, (i, j, key), maxima)
                count += 1
            if j:
                for key, face in s["references"]["faces"].items():
                    prev = t["references"]["faces"][key]
                    near(face["witness"], prev["witness"], EPS, (i, j, key), maxima, key)
                    check(face["pin"] == prev["pin"], (i, j, key, "changed binding"))
    report["scenario"] = dict(paired_bodies=count, digest_differences=differences, max_abs_error=maxima)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("out", type=Path)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--observer", type=Path)
    mode.add_argument("--replay", action="store_true")
    parser.add_argument("--compare", type=Path)
    parser.add_argument("--ci", action="store_true")
    args = parser.parse_args()
    if args.compare and (not args.replay or args.ci):
        parser.error("--compare requires --replay with the complete series")
    if args.ci:
        grid.WIDTHS[:] = [1, 2, 2, 1]
    request, expected, contract = inputs()
    if args.observer:
        check(not args.out.exists() and args.out.parent.is_dir(), "fresh output required")
        exe = args.observer.resolve(strict=True)
        record = dict(git_commit=grid.clean(), dirty=False, run_id=args.out.stem, seed=grid.SEED,
                      platform=sys.platform, input=request, sha256=contract, sources=grid.sources(contract),
                      programs=grid.binaries(exe))
        try:
            raw = subprocess.check_output([exe], cwd=ROOT, input=grid.encode(request), timeout=180,
                                          env={**os.environ, "OPUS_COMPUTE_SLOTS": str(max(grid.WIDTHS))})
            batches = record["batches"] = grid.decode(raw)
            local = record["worker_allocator"] = batches[0]["worker_allocator"]
            record["summary"] = verify(batches, request, expected, local)
            record["injections"] = controls(batches, request, expected, local)
            check(grid.clean() == record["git_commit"] and grid.sources(contract) == record["sources"]
                  and grid.binaries(exe) == record["programs"], "inputs changed")
        except Exception as exc:
            record["failure"] = str(exc)
            raise
        finally:
            with args.out.open("xb") as stream:
                stream.write(grid.encode(record) + b"\n")
    signature = digest(args.out)
    saved = replay(args.out, request, expected, contract)
    if args.compare:
        other_hash = digest(args.compare)
        other = replay(args.compare, request, expected, contract)
        report = compare(saved, other, args.compare)
        check(other_hash == digest(args.compare) and signature == digest(args.out), "changed recordings")
        report.update(git_commit=saved["git_commit"], dirty=False, sources=saved["sources"], seed=grid.SEED,
                      inputs=[signature, other_hash])
        print(grid.encode(report).decode("ascii"))
        return
    print(saved["summary"], "injections", len(saved["injections"]), args.out, signature)


if __name__ == "__main__":
    main()
