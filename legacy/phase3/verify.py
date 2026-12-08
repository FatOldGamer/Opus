"""Reproduce native associative-drawing and export-ready acceptance runs."""

import argparse
from dataclasses import replace
from hashlib import file_digest, sha256
import json
from math import ceil, isclose, pi
from pathlib import Path
import re
from shutil import copyfile
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter_ns
from zipfile import ZipFile

from phase0.model import kernel_identity
from phase0.verify import machine_info, peak_memory
from phase2 import fixtures as assembly_fixtures
from phase2.model import Assembly
from phase2.storage import create

from . import fixtures, workbench
from .vault import Vault


TRIALS = 60
MEDIUM_LIMIT_MS = 2_000.0
LARGE_LIMIT_MS = 60_000.0


def require(condition, message):
    if not condition:
        raise AssertionError(message)


def timed(action):
    now = perf_counter_ns()
    value = action()
    return value, (perf_counter_ns() - now) / 1e6


def checksum(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def digest(payload):
    return sha256(payload).hexdigest()


def summary(samples):
    ordered = sorted(samples)
    return {"n": len(ordered), "min_ms": ordered[0], "max_ms": ordered[-1],
            "p50_ms": median(ordered), "p95_ms": ordered[ceil(.95 * len(ordered)) - 1], "raw_ms": samples}


def close(actual, expected):
    return isclose(actual, expected, abs_tol=1e-6, rel_tol=0)


def prepare(vault, revision, plan, *, previous=None):
    return timed(lambda: workbench.prepare(vault, revision, plan, previous=previous, with_step=False))


def measurements(prepared, elapsed):
    drawing = prepared.drawing
    return {"wall_ms": elapsed, **prepared.timings, "profile": drawing.profile,
            "recomputed_views": drawing.recomputed_views, "reused_views": drawing.reused_views,
            "reused_dimensions": drawing.reused_dimensions,
            "artifacts": {name: {"sha256": digest(content), "bytes": len(content)}
                          for name, content in prepared.files.items()}}


def assert_package(prepared, revision, expected_sheets):
    require(prepared.revision.id == prepared.drawing.revision == revision.id,
            "drawing is not tied to its pinned source")
    actual_sheets = tuple(sheet.id for sheet in prepared.sheets)
    require(actual_sheets == expected_sheets and all(sheet.revision == f"R{revision.id}" for sheet in prepared.sheets),
            "sheets report different source revisions")
    required = {"drawing-plan.json", "drawing-data.json", "bom.json", "drawing.pdf"} | {
        f"dxf/{sheet}.dxf" for sheet in expected_sheets}
    require(set(prepared.files) == required, "drawing artifact inventory has omissions or unwanted STEP")
    pdf = prepared.files["drawing.pdf"]
    require(pdf.startswith(b"%PDF-") and len(re.findall(rb"/Type /Page\b", pdf)) == len(expected_sheets),
            "PDF contains the wrong page tree")
    for sheet in expected_sheets:
        dxf = prepared.files[f"dxf/{sheet}.dxf"]
        require(b"$INSUNITS" in dxf and b"LWPOLYLINE" in dxf and dxf.rstrip().endswith(b"EOF"),
                f"sheet {sheet} is not a complete millimetre vector DXF")
    bom = json.loads(prepared.files["bom.json"])
    require(bom["source_revision"] == revision.id and set(bom["sheets"]) == set(expected_sheets),
            "BOM is not tied to the same source and sheets")
    for sheet in expected_sheets:
        require(sum(row["quantity"] for row in bom["sheets"][sheet]) == 10,
                "each module drawing must account for ten actual occurrences")
    json_drawing = json.loads(prepared.files["drawing-data.json"])
    require(json_drawing["revision"] == revision.id and set(json_drawing["views"]) == set(prepared.drawing.views),
            "vector data and package source revision differ")
    return bom


def assert_equivalent(actual, fresh):
    require(actual.drawing.views == fresh.drawing.views and actual.drawing.dimensions == fresh.drawing.dimensions and
            actual.sheets == fresh.sheets, "incrementele tekening verschilt van verse volledige evaluatie")
    keys = set(actual.files) - {"drawing-data.json"}
    require(keys == set(fresh.files) - {"drawing-data.json"} and
            all(actual.files[key] == fresh.files[key] for key in keys),
            "incrementele PDF/DXF/BOM verschillen van verse volledige evaluatie")


def edit_slider(original, destination, occurrence):
    copyfile(original, destination)
    with Assembly(destination) as assembly:
        before = assembly.occurrences[occurrence].pose.translation
        edit = assembly.edit_joint(occurrence, 7)
        after = assembly.occurrences[occurrence].pose.translation
        require(after == (before[0] + 2, *before[1:]) and [item.id for item in edit.changed] == [occurrence],
                "fixture produced a global or geometrically wrong slide update")
        assembly.save()


def check_analytical(prepared, offset):
    drawing = prepared.drawing
    dimension = drawing.dimensions["a01-sled-x"]
    require(dimension.value == 40 + offset and dimension.label == str(40 + offset),
            "wrong associative top dimension")
    require(dimension.first == (20, 190) and dimension.second == (60 + offset, 250),
            "dimension witness does not project to the analysed top-view location")
    require((prepared.sheets[0].width_mm, prepared.sheets[0].height_mm) == (297, 420),
            "analytical sheet is not A3 portrait")
    top = drawing.views["a01-top"]
    x, y = zip(*(point for line in top.lines for point in line.points))
    require((min(x), max(x), min(y), max(y)) == (20, 220, 190, 310),
            "analytical top view does not have the actual plate footprint")
    require({line.kind for line in top.lines} == {"visible", "hidden"},
            "exact top HLR did not expose the expected visible and hidden strokes")
    cut = drawing.views["a01-section"]
    segment = ((60 + offset, 142), (60 + offset, 152))
    require(any(line.kind == "section" and line.points in (segment, segment[::-1]) for line in cut.lines),
            "the section did not cut through the actual sled at y=60")
    require(drawing.views["a01-front"].origin[1] > top.origin[1],
            "highest first-angle front view is expected above the top view")
    return {"dimension_mm": dimension.value, "section_sled_left_stroke_mm": segment,
            "line_counts": {name: len(view.lines) for name, view in drawing.views.items()}}


def verify_analytical(vault, path, directory):
    updated = directory / "analytic-slide.opusasm"
    with Assembly(path) as assembly:
        plan = fixtures.analytic_plan(assembly)
    original = vault.pin(path, "analytical")
    base, before_ms = prepare(vault, original, plan)
    before_oracle = check_analytical(base, 5)
    original_bom = assert_package(base, original, ("a01",))
    edit_slider(path, updated, assembly_fixtures.FIRST_SLED)
    target = vault.pin(updated, "analytical", expected=original.id)
    edited, after_ms = prepare(vault, target, plan, previous=base.drawing)
    edited_oracle = check_analytical(edited, 7)
    edited_bom = assert_package(edited, target, ("a01",))
    require(original_bom["sheets"] == edited_bom["sheets"], "slider movement changed the module BOM")
    require(len(edited.drawing.recomputed_views) == 3 and not edited.drawing.reused_dimensions,
            "local edit did not invalidate all three affected projections and the witness")
    fresh, _ = prepare(vault, target, plan)
    assert_equivalent(edited, fresh)
    again, _ = prepare(vault, original, plan)
    assert_equivalent(base, again)
    return {"baseline": measurements(base, before_ms), "update": measurements(edited, after_ms),
            "baseline_oracle": before_oracle, "update_oracle": edited_oracle,
            "full_equivalent": True, "old_revision_reproducible": True}


def _view_ids(prepared):
    return tuple(prepared.drawing.views)


def _trial(prepared, elapsed):
    profile = prepared.drawing.profile
    return {"wall_ms": elapsed, **prepared.timings, "hlr_calls": profile["hlr_calls"],
            "calculated_views": len(prepared.drawing.recomputed_views), "reused_views": len(prepared.drawing.reused_views)}


def verify_medium(vault, path, directory, trials, small):
    edited_path = directory / "medium-local.opusasm"
    outside_path = directory / "medium-outside.opusasm"
    with Assembly(path) as assembly:
        modules = sorted(assembly.grounded)
        plan = fixtures.scoped_plan(assembly, modules[:2 if small else 5])
    previous_revision = vault.pin(path, "medium")
    baseline, baseline_ms = prepare(vault, previous_revision, plan)
    ids = tuple(sheet.id for sheet in plan.sheets)
    before_bom = assert_package(baseline, previous_revision, ids)

    edit_slider(path, edited_path, assembly_fixtures.FIRST_SLED)
    edited_revision = vault.pin(edited_path, "medium", expected=previous_revision.id)
    changed, changed_ms = prepare(vault, edited_revision, plan, previous=baseline.drawing)
    require(changed.drawing.dimensions["s01-sled-x"].value == 47 and
            all(value.value == 45 for key, value in changed.drawing.dimensions.items() if key != "s01-sled-x"),
            "local edit modified dimensions outside the foreground module")
    first_views = tuple(view.id for view in plan.sheets[0].views)
    require(changed.drawing.recomputed_views == first_views and len(changed.drawing.reused_views) == 6 * (len(ids) - 1),
            "the full batch recalculated a view outside the edited module")
    require(assert_package(changed, edited_revision, ids)["sheets"] == before_bom["sheets"],
            "local motion changed the BOM")
    fresh, _ = prepare(vault, edited_revision, plan)
    assert_equivalent(changed, fresh)

    outside_occurrence = f"{modules[-1]}:sled"
    edit_slider(path, outside_path, outside_occurrence)
    outside_revision = vault.pin(outside_path, "medium-outside")
    outside, outside_ms = prepare(vault, outside_revision, plan, previous=baseline.drawing)
    require(not outside.drawing.recomputed_views and outside.drawing.views == baseline.drawing.views and
            outside.drawing.dimensions == baseline.drawing.dimensions and outside.drawing.profile["hlr_calls"] == 0,
            "out-of-scope edit touched exact graphics or dimensions")
    assert_package(outside, outside_revision, ids)

    title_plan = replace(plan, sheets=(replace(plan.sheets[0], title="Nieuwe omschrijving"), *plan.sheets[1:]))
    title, title_ms = prepare(vault, edited_revision, title_plan, previous=changed.drawing)
    require(not title.drawing.recomputed_views and title.drawing.views == changed.drawing.views and
            title.drawing.dimensions == changed.drawing.dimensions and title.files["drawing.pdf"] != changed.files["drawing.pdf"],
            "text-only edit did not retain exact view and dimension objects")

    foreground = replace(plan, sheets=(plan.sheets[0],))
    preview, preview_ms = timed(lambda: workbench.preview(vault, edited_revision, foreground))
    require(len(preview) == 1 and preview[0].revision == f"R{edited_revision.id} preview" and
            len(preview[0].lines) == 60 and not preview[0].dimensions,
            "foreground preview is not a provisional six-view bounding-box result")
    warm, _ = prepare(vault, edited_revision, foreground, previous=baseline.drawing)
    assert_package(warm, edited_revision, ids[:1])
    raw = []
    for _ in range(trials):
        trial, elapsed = prepare(vault, edited_revision, foreground, previous=baseline.drawing)
        require(trial.drawing.recomputed_views == first_views and
                trial.drawing.views == warm.drawing.views and trial.drawing.dimensions == warm.drawing.dimensions,
                "medium timed trial produced an inconsistent foreground sheet")
        require(trial.files["drawing.pdf"] == warm.files["drawing.pdf"], "foreground PDF was not reproducible")
        raw.append(_trial(trial, elapsed))
    return {"sheets": len(ids), "views": len(_view_ids(baseline)), "baseline": measurements(baseline, baseline_ms),
            "all_sheets_update": measurements(changed, changed_ms), "outside_update": measurements(outside, outside_ms),
            "text_update": measurements(title, title_ms), "outside_occurrence": outside_occurrence,
            "foreground_preview": {"wall_ms": preview_ms, "bounds_only": True, "exact_dimensions": False},
            "foreground_timing": summary([item["wall_ms"] for item in raw]), "foreground_raw": raw,
            "full_equivalent": True}


def verify_large(vault, source, directory, trials, small):
    target = directory / "large-shared-bolt.opusasm"
    copyfile(source, target)
    with Assembly(source) as assembly:
        if not small:
            require(len(assembly.occurrences) == 50_000 and len(assembly.definitions) == 5_000,
                    "large drawing performance must use the actual large prepared assembly")
        affected = fixtures.bolt_modules(assembly)
        require(len(affected) == (10 if small else 20), "shared bolt occurs in the wrong number of modules")
        plan = fixtures.scoped_plan(assembly, affected[:2] if small else affected)
        occurrence = next(item.id for item in assembly.occurrences.values()
                          if item.definition_id == fixtures.SHARED_BOLT)
        before = assembly.measure(occurrence)
    previous_revision = vault.pin(source, "large")
    baseline, baseline_ms = prepare(vault, previous_revision, plan)
    ids = tuple(sheet.id for sheet in plan.sheets)
    original_bom = assert_package(baseline, previous_revision, ids)

    old, replacement, observed = fixtures.edit_bolt_definition(target)
    require(observed == affected and old.bounds == replacement.bounds,
            "bore change must keep the proof of widespread unchanged projected bounds")
    with Assembly(target) as edited:
        after = edited.measure(occurrence)
    require(close(after["volume_mm3"] - before["volume_mm3"],
                  -6 * pi * (replacement.bore_radius ** 2 - old.bore_radius ** 2)) and
            before["world_bounds_mm"] == after["world_bounds_mm"], "unexpected exact bore geometry")
    revision = vault.pin(target, "large", expected=previous_revision.id)
    computed, elapsed = prepare(vault, revision, plan, previous=baseline.drawing)
    preceding = _view_ids(baseline)
    require(computed.drawing.recomputed_views == preceding and not computed.drawing.reused_views and
            len(computed.drawing.reused_dimensions) == len(ids),
            "shared geometry did not invalidate all scoped views, or changed unrelated witnesses")
    require(all(dimension.value == 45 for dimension in computed.drawing.dimensions.values()),
            "a bolt bore change moved the associated sled dimensions")
    require(any(computed.drawing.views[key].lines != baseline.drawing.views[key].lines for key in preceding),
            "shared bore edit made no exact difference to any view")
    require(assert_package(computed, revision, ids)["sheets"] == original_bom["sheets"],
            "the bore edit changed an unrelated BOM quantity")
    fresh, _ = prepare(vault, revision, plan)
    assert_equivalent(computed, fresh)
    del fresh

    raw = []
    zip_path = directory / "verified-large-drawing.zip"
    for index in range(trials):
        started = perf_counter_ns()
        replay, wall = prepare(vault, revision, plan, previous=baseline.drawing)
        name = f"verified-large-drawing-{index + 1:03d}"
        manifest, publish_ms = timed(lambda: vault.publish(name, revision, replay.files, profile="drawing"))
        _, zip_ms = timed(lambda: vault.export_zip(name, zip_path))
        release_ms = (perf_counter_ns() - started) / 1e6
        require(replay.drawing.recomputed_views == preceding and replay.drawing.views == computed.drawing.views and
                replay.drawing.dimensions == computed.drawing.dimensions,
                "large timed trial did not generate the same complete drawing")
        require(replay.files["drawing.pdf"] == computed.files["drawing.pdf"] and
                replay.files["bom.json"] == computed.files["bom.json"], "large PDF or BOM not reproducible")
        require(manifest["source"]["revision"] == revision.id, "trial published a different source revision")
        raw.append({**_trial(replay, wall), "release_name": name, "publish_ms": publish_ms, "zip_ms": zip_ms,
                    "prepare_publish_zip_ms": release_ms})
    with ZipFile(zip_path) as archive:
        require(archive.testzip() is None and set(archive.namelist()) == {*replay.files, "manifest.json"},
                "ZIP did not include every valid release artifact")
        stored = json.loads(archive.read("manifest.json"))
        require(stored == manifest and stored["source"]["revision"] == revision.id and
                stored["source"]["sha256"] == revision.digest and
                all(info["source_revision"] == revision.id for info in stored["files"].values()),
                "ZIP and vault disagree on the source revision")
        for filename, metadata in stored["files"].items():
            data = archive.read(filename)
            require(data == replay.files[filename] and len(data) == metadata["bytes"] and
                    digest(data) == metadata["sha256"], f"invalid release checksum for {filename}")
    return {"sheets": len(ids), "views": len(preceding), "affected_modules": affected,
            "affected_definition": fixtures.SHARED_BOLT, "bore_before_mm": old.bore_radius,
            "bore_after_mm": replacement.bore_radius, "positions_retained": True,
            "baseline": measurements(baseline, baseline_ms), "first_export_ready": measurements(computed, elapsed),
            "timing": summary([item["prepare_publish_zip_ms"] for item in raw]),
            "prepare_timing": summary([item["wall_ms"] for item in raw]), "raw": raw, "with_step": False,
            "publication": {"publish_ms": publish_ms, "zip_ms": zip_ms,
                            "last_prepare_publish_zip_ms": raw[-1]["prepare_publish_zip_ms"],
                            "sample_count": trials, "zip_bytes": zip_path.stat().st_size,
                            "manifest": manifest, "checksum": checksum(zip_path)},
            "full_equivalent": True}


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fixtures", type=Path, default=Path(__file__).parents[1] / "phase2" / ".fixtures")
    parser.add_argument("--trials", type=int, help="export-ready iterations per medium and large timing series")
    parser.add_argument("--quick", action="store_true", help="functional smoke using a small source for every case")
    parser.add_argument("--output", type=Path, help="write the complete JSON timing report")
    parser.add_argument("--json", action="store_true", help="emit the complete JSON report on stdout")
    args = parser.parse_args()
    args.trials = args.trials if args.trials is not None else (1 if args.quick else TRIALS)
    if args.trials < (1 if args.quick else TRIALS):
        parser.error(f"Run at least {TRIALS} repetitions outside --quick")
    return args


def execute(args):
    names = ("small",) if args.quick else ("small", "medium", "large")
    paths = {name: (args.fixtures / f"{name}.opusasm").resolve() for name in ("small", "medium", "large")}
    if args.output is not None and args.output.resolve() in paths.values():
        raise ValueError("Report output must not replace a prepared source model")
    with TemporaryDirectory(prefix="opus-phase3-verify-") as temporary:
        directory = Path(temporary)
        if args.quick and not paths["small"].is_file():
            paths["small"] = create(directory / "small.opusasm", assembly_fixtures.assembly("small"))
        before = {name: checksum(paths[name]) for name in names}
        vault = Vault(directory / "verify.opusvault")
        mode = "quick" if args.quick else "acceptance"
        sizes = ("small", "small") if args.quick else ("medium", "large")
        report = {"mode": mode, "environment": machine_info(), "kernel": kernel_identity(),
                  "prepared_assembly_sha256": before,
                  "analytic": verify_analytical(vault, paths["small"], directory),
                  "medium": verify_medium(vault, paths[sizes[0]], directory, args.trials, args.quick),
                  "large": verify_large(vault, paths[sizes[1]], directory, args.trials, args.quick)}
        after = {name: checksum(paths[name]) for name in names}
        require(after == before, "benchmark changed a source assembly")
        report["source_fixtures_unchanged"] = True
        report["process_memory"] = peak_memory()
    report["timing_gates"] = {}
    for name, value, limit in (("medium_foreground", report["medium"]["foreground_timing"]["p95_ms"], MEDIUM_LIMIT_MS),
                               ("large_export_ready", report["large"]["timing"]["p95_ms"], LARGE_LIMIT_MS)):
        report["timing_gates"][name] = {"p95_ms": value, "limit_ms": limit,
                                        "passed": None if args.quick else value <= limit}
    report["timing_scope"] = ("Pinned model materialization, exact scoped projections, dimensions, BOM, PDF and DXF; "
                              "STEP omitted. Each large gate sample includes atomic publication under a unique "
                              "release name and fsynced ZIP export. Harness verification follows the clock.")
    return report


def main():
    args = parse_args()
    results = execute(args)
    raw = json.dumps(results, allow_nan=False, indent=2)
    if args.output is not None:
        args.output.write_text(raw + "\n", encoding="utf-8")
    if args.json:
        print(raw)
    else:
        medium = results["timing_gates"]["medium_foreground"]
        large = results["timing_gates"]["large_export_ready"]
        print(f"{results['mode']}: {args.trials} trials per timing series")
        print(f"Medium one sheet p95 {medium['p95_ms']:.2f} ms; large exact to release ZIP p95 {large['p95_ms']:.2f} ms")
        print("Associative dimensions, exact section, scoped reuse, full replay and atomic ZIP passed")
    return 1 if any(gate["passed"] is False for gate in results["timing_gates"].values()) else 0


if __name__ == "__main__":
    raise SystemExit(main())
