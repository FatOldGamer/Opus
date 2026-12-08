"""Headless acceptance and timing for the Opus parametric part workbench."""

import argparse
import json
from contextlib import closing
from copy import deepcopy
from dataclasses import asdict, replace
from math import atan2, ceil, degrees, hypot, isclose, pi, sqrt
from pathlib import Path
from shutil import copyfile
import sqlite3
import statistics
from tempfile import TemporaryDirectory
from time import perf_counter_ns

from phase0.model import kernel_identity
from phase0.verify import machine_info, peak_memory

from . import features, fixtures, model, storage
from .sketch import Circle, Constraint, Line, Point, Sketch, rectangle_fixture, solve


LATE_LIMIT_MS = 1000.0
FORMAL_TRIALS = 60
DRAG_STEPS = 60
DRAG_WIDTH_START = 20.0
DRAG_WIDTH_END = 22.0


def require(condition, message):
    if not condition:
        raise AssertionError(message)


def timed(action):
    started = perf_counter_ns()
    result = action()
    return result, (perf_counter_ns() - started) / 1e6


def summary(samples):
    ordered = sorted(samples)
    return {"n": len(ordered), "min_ms": ordered[0], "max_ms": ordered[-1],
            "p50_ms": statistics.median(ordered), "p95_ms": ordered[ceil(.95 * len(ordered)) - 1]}


def evaluation_profile(evaluation, elapsed):
    profile = evaluation.profile
    require([step.name for step in profile[:2]] == ["parameters", "sketch"] and
            profile[-1].name == "validation", "unexpected evaluation instrumentation")
    feature_steps = profile[2:-1]
    recomputed = [step.name for step in feature_steps if not step.reused]
    categories = {
        "parameters_ms": profile[0].elapsed_ms,
        "sketch_ms": profile[1].elapsed_ms,
        "features_recomputed_ms": sum(step.elapsed_ms for step in feature_steps if not step.reused),
        "features_reused_ms": sum(step.elapsed_ms for step in feature_steps if step.reused),
        "validation_ms": profile[-1].elapsed_ms,
    }
    categories["unattributed_ms"] = max(0.0, elapsed - sum(categories.values()))
    return {"wall_ms": elapsed, "recomputed": recomputed, "categories": categories,
            "steps": [asdict(step) for step in profile]}


def plate_case_oracle(label, evaluation, hole_count):
    width = fixtures.PLATE_WIDTH + (1 if label == "early_width" else 0)
    edited_hole = {"early_radius": 0, "late_radius": hole_count - 1}.get(label)
    return fixtures.plate_oracle(evaluation, hole_count, width=width, edited_hole=edited_hole)


def verify_plate(hole_count, *, trials=0):
    cases = fixtures.plate_cases(hole_count)
    base, elapsed = timed(lambda: model.evaluate(cases["baseline"]))
    base_measure = deepcopy(base.measure)
    names = tuple(base.features)
    expected_recomputed = {"early_width": names, "early_radius": names[1:],
                           "late_radius": names[-1:]}
    report = {"holes": hole_count, "modeled_features": len(names), "cases": {
        "baseline": {"full": evaluation_profile(base, elapsed), "measure": base_measure,
                     "oracle": plate_case_oracle("baseline", base, hole_count)}
    }}
    expected_late = None
    for label, document in cases.items():
        if label == "baseline":
            continue
        incremental, elapsed_inc = timed(lambda: model.evaluate(document, previous=base))
        complete, elapsed_full = timed(lambda: model.evaluate(document))
        require(incremental.measure == complete.measure, f"{hole_count}/{label}: measure mismatch")
        require(incremental.solution == complete.solution, f"{hole_count}/{label}: changed sketch solve")
        oracle = plate_case_oracle(label, incremental, hole_count)
        plate_case_oracle(label, complete, hole_count)
        inc_profile = evaluation_profile(incremental, elapsed_inc)
        full_profile = evaluation_profile(complete, elapsed_full)
        require(tuple(inc_profile["recomputed"]) == expected_recomputed[label],
                f"{hole_count}/{label}: unexpected rebuild scope")
        require(tuple(full_profile["recomputed"]) == names, f"{hole_count}/{label}: incomplete full rebuild")
        require(incremental.profile[1].reused == (label != "early_width"),
                f"{hole_count}/{label}: unexpected sketch reuse")
        require(base.measure == base_measure, f"{hole_count}/{label}: baseline measurement changed")
        report["cases"][label] = {"incremental": inc_profile, "full": full_profile, "oracle": oracle,
                                  "measure": deepcopy(complete.measure)}
        if label == "late_radius":
            expected_late = complete.measure
        del incremental, complete

    unchanged = model.evaluate(cases["baseline"], previous=base)
    require(unchanged.stage is base.stage and unchanged.measure == base_measure and
            all(step.reused for step in unchanged.profile[1:]), "unchanged model had a dirty stage")
    report["unchanged_reuses_entire_chain"] = True
    if trials:
        late_document = cases["late_radius"]
        warm = model.evaluate(late_document, previous=base)
        require(warm.measure == expected_late, "late warm-up produced different geometry")
        if hole_count == 150:
            prefix = base.features[names[-2]].stage
            require(base._plate_prefix is None and warm._plate_prefix is not None and warm._plate_prefix[0] is prefix,
                    "the first late edit did not retain its one exact common prefix")
            with features.planned_hole_batches(1) as execution:
                restored = model.evaluate(cases["baseline"], previous=warm)
                edited_again = model.evaluate(late_document, previous=restored)
            require(execution.native_builds == 0 and restored._plate_prefix is warm._plate_prefix and
                    edited_again._plate_prefix is warm._plate_prefix,
                    "consecutive late edits rebuilt or replaced the retained prefix")
            require(restored.measure == base_measure and edited_again.measure == expected_late,
                    "the retained prefix changed geometry or named references on a consecutive late edit")
            report["consecutive_late_edits_reuse_exact_prefix"] = True
        samples, late_step_samples = [], []
        for trial in range(trials):
            replay, elapsed = timed(lambda: model.evaluate(late_document, previous=base))
            require(replay.measure == expected_late, f"late trial {trial + 1}: wrong geometry")
            rebuilt = [step for step in replay.profile[2:-1] if not step.reused]
            require(len(rebuilt) == 1 and rebuilt[0].name == names[-1],
                    f"late trial {trial + 1}: unchanged prefix did not get reused")
            samples.append(elapsed)
            late_step_samples.append(rebuilt[0].elapsed_ms)
        report["late_warm"] = {"wall": summary(samples), "last_feature": summary(late_step_samples),
                               "wall_samples_ms": samples, "last_feature_samples_ms": late_step_samples}
    return report, cases


def verify_rectangles():
    results = []
    for count in (5, 25):
        for coupled in (False, True):
            sketch = rectangle_fixture(count, coupled=coupled)
            result, elapsed = timed(lambda: solve(sketch))
            require(len(sketch.constraints) == 8 * count and result.status == "overconstrained" and
                    result.rank == 8 * count and result.degrees_of_freedom == 0 and
                    result.redundant_equations == count and result.max_residual <= 1e-7,
                    "wrong rectangle rank, residual or redundancy diagnosis")
            reverse = replace(sketch, points=sketch.points[::-1], lines=sketch.lines[::-1],
                              constraints=sketch.constraints[::-1])
            require(solve(reverse) == result, "reordering sketch inputs changed the result")
            origin = 0.0
            for i in range(count):
                width, height = 20 + i % 4, 8 + i % 3
                corners = ((origin, 0), (origin + width, 0), (origin + width, height), (origin, height))
                for corner, (x, y) in zip("abcd", corners, strict=True):
                    sx, sy = result.points[f"r{i:03d}.{corner}"]
                    require(abs(x - sx) <= 1e-6 and abs(y - sy) <= 1e-6, "wrong solved rectangle dimensions")
                origin += width if coupled else 28.0
            results.append({"rectangles": count, "coupled": coupled, "constraints": len(sketch.constraints),
                            "wall_ms": elapsed, **asdict(result)})
    return results


def _drag_sketch(count, coupled):
    points, lines, constraints = [], [], []
    for index in range(count):
        start_x = 10.0 + 30.0 * index
        a, b, c, d = (f"r{index:03d}.{label}" for label in "abcd")
        bottom, right, top, left = (f"r{index:03d}.{label}" for label in ("bottom", "right", "top", "left"))
        points.extend((Point(a, start_x, 10), Point(b, start_x + DRAG_WIDTH_START, 10),
                       Point(c, start_x + DRAG_WIDTH_START, 20), Point(d, start_x, 20)))
        lines.extend((Line(bottom, a, b), Line(right, b, c), Line(top, c, d), Line(left, d, a)))
        width = (Constraint("equal", (f"r{index - 1:03d}.bottom", bottom)) if coupled and index else
                 Constraint("distance_x", (a, b), DRAG_WIDTH_START))
        constraints.extend((Constraint("horizontal", (bottom,)), Constraint("vertical", (right,)),
                            Constraint("horizontal", (top,)), Constraint("vertical", (left,)),
                            Constraint("position_x", (a,), start_x), Constraint("position_y", (a,), 10),
                            Constraint("distance_y", (a, d), 10), width))
    return Sketch(tuple(points), tuple(lines), constraints=tuple(constraints))


def _check_drag_geometry(result, count, coupled, target):
    require((result.status, result.rank, result.degrees_of_freedom, result.redundant_equations) ==
            ("solved", count * 8, 0, 0) and result.max_residual <= 1e-7,
            "exact sketch drag lost rank or violated a constraint")
    widths = []
    for index in range(count):
        start_x = 10.0 + 30.0 * index
        width = target if coupled or index == 0 else DRAG_WIDTH_START
        corners = ((start_x, 10), (start_x + width, 10), (start_x + width, 20), (start_x, 20))
        for name, (x, y) in zip("abcd", corners, strict=True):
            px, py = result.points[f"r{index:03d}.{name}"]
            require(abs(px - x) <= 1e-6 and abs(py - y) <= 1e-6,
                    f"exact sketch drag displaced rectangle {index} at width {target}")
        widths.append(result.points[f"r{index:03d}.b"][0] - result.points[f"r{index:03d}.a"][0])
    return widths


def verify_exact_drag(counts=(5, 25)):
    """Replay a virtual 60 Hz input path and verify every result before advancing."""
    cases = []
    for count in counts:
        for coupled in (False, True):
            source = _drag_sketch(count, coupled)
            require(len(source.constraints) == 8 * count, "wrong exact sketch constraint count")
            driving_index = next(i for i, constraint in enumerate(source.constraints)
                                 if constraint.kind == "distance_x" and constraint.refs == ("r000.a", "r000.b"))
            driving_width = source.constraints[driving_index]
            result = solve(source)
            _check_drag_geometry(result, count, coupled, DRAG_WIDTH_START)
            events = []
            for step in range(1, DRAG_STEPS + 1):
                timestamp = step / DRAG_STEPS
                target = DRAG_WIDTH_START + (DRAG_WIDTH_END - DRAG_WIDTH_START) * timestamp
                points = tuple(Point(point.id, *result.points[point.id]) for point in source.points)
                constraints = (*source.constraints[:driving_index], replace(driving_width, value=target),
                               *source.constraints[driving_index + 1:])
                edited = replace(source, points=points, constraints=constraints)
                result, elapsed = timed(lambda: solve(edited))
                end_widths = _check_drag_geometry(result, count, coupled, target)
                events.append({"event": step, "timestamp_s": timestamp, "target_width_mm": target,
                               "solve_wall_ms": elapsed, "rank": result.rank, "max_residual": result.max_residual})
            cases.append({"rectangles": count, "coupled": coupled, "constraints": len(source.constraints),
                          "automatically_added_constraints": 0, "final_widths_mm": end_widths,
                          "solve": summary([event["solve_wall_ms"] for event in events]), "events": events})
    return cases


def verify_diagnostics():
    def named(solution, code):
        return {item.constraint_ids for item in solution.diagnostics if item.code == code}

    points = (Point("a", -1, 0), Point("b", 1, 0), Point("p", 0, 0))
    fix = (Constraint("fix", ("a",)), Constraint("fix", ("b",)))
    first = Constraint("distance", ("a", "p"), 1, "Linker straal")
    second = Constraint("distance", ("b", "p"), 1, "Rechter straal")
    tangent = Sketch(points, constraints=(*fix, first, second))
    singular = solve(tangent)
    require((singular.status, singular.rank, singular.degrees_of_freedom) == ("underconstrained", 5, 1),
            "wrong rank at exactly tangent distance constraints")
    require(named(singular, "rank_dependency") and not named(singular, "redundant"),
            "a tangent singularity was classified as a removable constraint")
    rival = Constraint("distance", ("p", "a"), 2, "Tegengestelde maat")
    contradictory = replace(tangent, constraints=(*fix, first, rival))
    conflict = solve(contradictory)
    require(conflict.status == "inconsistent" and isclose(conflict.max_residual, .5, abs_tol=1e-8),
            "incompatible dimensions were accepted")
    require(named(conflict, "conflict") == {("Linker straal", "Tegengestelde maat")} and
            not named(conflict, "redundant"), "conflicting targets were not distinguished from duplicates")
    require(solve(replace(contradictory, constraints=contradictory.constraints[::-1])) == conflict,
            "constraint order changed the named conflict evidence")

    anchor = Constraint("fix", ("p",), (1, 0), "Anker")
    check = Constraint("position_x", ("p",), 1, "Controlemaat X")
    fixed = Sketch((Point("p", 1, 0), Point("q", 9, 8)), constraints=(
        anchor, check, Constraint("fix", ("q",), (5, 4), "Onafhankelijk anker"),
    ))
    duplicate = solve(fixed)
    require(duplicate.status == "overconstrained" and duplicate.redundant_equations == 1 and
            named(duplicate, "redundant") == {("Anker", "Controlemaat X")} and
            not named(duplicate, "conflict"), "same scalar equation was not identified across constraint kinds")
    require(len(duplicate.islands) == 4 and all(island.variables == island.rank == 1 for island in duplicate.islands),
            "independent axes and points were not decomposed into their numerical islands")
    split = solve(replace(fixed, constraints=(anchor, replace(check, value=2), fixed.constraints[2])))
    require(split.status == "inconsistent" and named(split, "conflict") == {("Anker", "Controlemaat X")} and
            split.points["q"] == duplicate.points["q"] and
            sum(island.status == "inconsistent" for island in split.islands) == 1,
            "a conflict contaminated an independent sketch island")
    compatible = solve(replace(fixed, constraints=(anchor, replace(check, value=1 + 1.5e-7), fixed.constraints[2])))
    require(compatible.status == "overconstrained" and not named(compatible, "conflict") and
            not named(compatible, "redundant"), "near targets within tolerance were declared identical or incompatible")
    ambiguous = solve(replace(fixed, constraints=(anchor, fixed.constraints[2],
                                                 Constraint("distance", ("p", "q"), 8, "Verbinding"))))
    require(ambiguous.status in ("inconsistent", "nonconvergent") and not named(ambiguous, "conflict") and
            ("Verbinding",) in named(ambiguous, "unsatisfied"),
            "a multi-constraint numerical failure was presented as a proven direct contradiction")

    document = model.new_document()
    require(all("id" not in item for item in document.data()["sketch"]["constraints"]),
            "adding constraint IDs changed serialized legacy sketches")
    constraints = document.sketch.constraints
    labelled = replace(document, sketch=replace(document.sketch, constraints=(
        replace(constraints[0], id="Oorsprong A"), *constraints[1:],
        Constraint("position_x", ("A",), 1, "Verschuiving A"),
    )))
    require(model.Document.from_data(labelled.data()) == labelled, "a user-assigned constraint ID did not roundtrip")
    try:
        model.evaluate(labelled)
    except model.ModelError as error:
        require("Oorsprong A" in str(error) and "Verschuiving A" in str(error),
                "the production model error lost the conflicting constraint IDs")
    else:
        raise AssertionError("the production model accepted a contradictory sketch")

    near_r = 1.0000001
    near = replace(tangent, constraints=(*fix, replace(first, value=near_r), replace(second, value=near_r)))
    near_results = {}
    for sign in (-1, 1):
        branch = solve(replace(near, points=(*points[:2], Point("p", 0, sign * .002))), tolerance=1e-12)
        expected = sign * sqrt(near_r ** 2 - 1)
        require(branch.status == "solved" and isclose(branch.points["p"][1], expected, abs_tol=1e-8),
                "near-tangent solve switched sides")
        near_results[sign] = asdict(branch)

    arc = Sketch(
        (Point("a", 0, 0), Point("b", 5, .1), Point("c", 1.5, 1.8), Point("d", 2, 1)),
        (Line("floor", "a", "b"), Line("slant", "a", "d")),
        (Circle("ring", "c", 1.4),),
        (Constraint("fix", ("a",)), Constraint("horizontal", ("floor",)),
         Constraint("length", ("floor",), 5), Constraint("distance_x", ("a", "c"), 2),
         Constraint("tangent", ("floor", "ring")), Constraint("radius", ("ring",), 2),
         Constraint("angle", ("floor", "slant"), 45), Constraint("length", ("slant",), 3)),
    )
    solved_arc = solve(arc)
    x, y = solved_arc.points["d"]
    require(solved_arc.status == "solved" and isclose(solved_arc.points["c"][1], 2, abs_tol=1e-7) and
            isclose(hypot(x, y), 3, abs_tol=1e-7) and isclose(degrees(atan2(y, x)), 45, abs_tol=1e-5),
            "circle tangent or angle constraint has the wrong geometric solution")
    return {"singular": asdict(singular), "conflict": asdict(conflict), "redundant": asdict(duplicate),
            "isolated_conflict": asdict(split), "tolerance_compatibility": asdict(compatible),
            "unproven_conflict": asdict(ambiguous), "persistent_ids_and_production_error": True,
            "near_tangent_branches": near_results, "line_circle_angle": asdict(solved_arc)}


def verify_storage(document, hole_count, expected_measure):
    with TemporaryDirectory(prefix="opus-phase1-") as directory:
        path = Path(directory) / "plate.opus"
        corrupt = Path(directory) / "corrupt.opus"
        storage.save(document, path)
        original_bytes = path.read_bytes()
        reloaded = storage.load(path)
        require(reloaded == document and path.read_bytes() == original_bytes, "source document roundtrip changed data")
        rebuilt, elapsed = timed(lambda: model.evaluate(reloaded))
        require(rebuilt.measure == expected_measure, "reopened document has a different exact measurement")
        require(not any(step.reused for step in rebuilt.profile), "fresh re-open reused a native stage")
        oracle = plate_case_oracle("late_radius", rebuilt, hole_count)
        copyfile(path, corrupt)
        with closing(sqlite3.connect(corrupt)) as database, database:
            database.execute("UPDATE part SET sha256 = ?", ("0" * 64,))
        corrupt_bytes = corrupt.read_bytes()
        try:
            storage.load(corrupt)
        except model.ModelError as error:
            require("beschadigd" in str(error), "corrupt file was rejected for a different reason")
        else:
            raise AssertionError("corrupt SQLite payload digest was accepted")
        require(corrupt.read_bytes() == corrupt_bytes and path.read_bytes() == original_bytes,
                "read-only load changed a source file")
    return {"document_equal": True, "measure_equal": True, "digest_rejected": True,
            "both_files_unchanged_by_load": True,
            "fresh_rebuild": evaluation_profile(rebuilt, elapsed), "oracle": oracle}


def verify_semantic_anchor():
    from OCP.BRepAdaptor import BRepAdaptor_Surface
    from OCP.GeomAbs import GeomAbs_Cylinder
    from OCP.TopAbs import TopAbs_FACE
    from OCP.TopExp import TopExp_Explorer
    from OCP.TopoDS import TopoDS

    from .features import measure

    document = model.new_document()
    anchor = "top:C→D"
    fillet = replace(document.features[-1], anchor=anchor)
    document = replace(document, features=(*document.features[:-1], fillet))
    reordered = replace(document, profile=document.profile[2:] + document.profile[:2])
    original = model.evaluate(document)
    fresh = model.evaluate(reordered)
    incremental = model.evaluate(reordered, previous=original)
    require(incremental.measure == fresh.measure == original.measure,
            "cyclic profile order changed a named-edge fillet")
    expected_volume = 120 * 72 * 12 - pi * 8 ** 2 * 12 - 120 * 4 ** 2 * (1 - pi / 4)
    for result in (original, fresh, incremental):
        before = measure(result.features[document.features[-2].id].stage)
        edges = before["references"][anchor]
        require(len(edges) == 1 and edges[0]["bounds"] == [0.0, 72.0, 12.0, 120.0, 72.0, 12.0],
                "semantic anchor did not resolve to the rear top edge")
        require(result.measure["references"][anchor] == [] and
                isclose(result.measure["volume"], expected_volume, rel_tol=0, abs_tol=1e-6),
                "referenced edge is not correctly consumed by the fillet")

        cylinders = []
        faces = TopExp_Explorer(result.stage.shape, TopAbs_FACE)
        while faces.More():
            surface = BRepAdaptor_Surface(TopoDS.Face(faces.Current()))
            if (surface.GetType() == GeomAbs_Cylinder and
                    isclose(surface.Cylinder().Radius(), 4, abs_tol=1e-8)):
                cylinder = surface.Cylinder()
                cylinders.append((abs(cylinder.Axis().Direction().X()),
                                  cylinder.Location().Y(), cylinder.Location().Z()))
            faces.Next()
        require(len(cylinders) == 1 and all(isclose(actual, expected, abs_tol=1e-8) for actual, expected
                                            in zip(cylinders[0], (1, 68, 8), strict=True)),
                "radius-four fillet lacks the expected longitudinal cylinder axis")
    return {"anchor": anchor, "initial_profile": document.profile, "cyclic_profile": reordered.profile,
            "edge_bounds": edges[0]["bounds"], "fillet_axis_direction_abs_x_and_yz": cylinders[0],
            "full_equals_incremental": True, "consumed_anchor": True}


def verify_history(cases):
    original, first, second = (cases[label] for label in ("baseline", "early_width", "late_radius"))
    history = model.History()
    opened = history.request(original, action="open")
    require(history.accept(opened.revision), "cannot open verified source document")
    stale = history.request(first)
    pending = history.request(second)
    require(not history.accept(stale.revision) and history.current == original, "stale result was published")
    history.cancel()
    require(not history.accept(pending.revision) and history.current == original, "cancelled result was published")

    checkpoints = 0

    def cancel_calculation():
        nonlocal checkpoints
        checkpoints += 1
        return checkpoints >= 4

    try:
        model.evaluate(first, cancel=cancel_calculation)
    except model.Cancelled:
        require(checkpoints == 4, "evaluation was not cancelled at the controlled checkpoint")
    else:
        raise AssertionError("model.evaluate ignored cancellation")
    require(history.current == original, "aborted candidate replaced the authoritative document")

    edit = history.request(second)
    require(history.accept(edit.revision) and history.current == second and history.can_undo, "edit did not commit")
    cursor = history.cursor
    no_change = history.request(second)
    require(history.accept(no_change.revision) and history.cursor == cursor, "no-op created a history entry")
    undo = history.request(action="undo")
    require(history.accept(undo.revision) and history.current == original and history.can_redo, "undo failed")
    redo = history.request(action="redo")
    require(history.accept(redo.revision) and history.current == second, "redo failed")
    undo = history.request(action="undo")
    require(history.accept(undo.revision), "could not undo before branching")
    branch = history.request(first)
    require(history.accept(branch.revision) and history.current == first and not history.can_redo,
            "an edit after undo left stale redo history")
    return {"stale_rejected": True, "cancellation_preserves_current": True,
            "cancelled_at_checkpoint": checkpoints, "no_op_preserves_cursor": True,
            "undo_redo_and_branch": True}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--quick", action="store_true", help="5 and 12 holes, no acceptance timing claim")
    parser.add_argument("--trials", type=int, help=f"warm late repetitions (acceptance minimum {FORMAL_TRIALS})")
    parser.add_argument("--json", action="store_true", help="emit complete JSON with raw samples and profiles")
    parser.add_argument("--sketch-only", action="store_true", help="emit JSON for sketch acceptance only")
    parser.add_argument("--rectangles", type=int, nargs="+", choices=(5, 25, 100),
                        help="sizes for --sketch-only (default 5 and 25)")
    args = parser.parse_args()
    if args.rectangles is not None and not args.sketch_only:
        parser.error("--rectangles requires --sketch-only")
    if args.sketch_only:
        results = {"mode": "sketch-only", "environment": machine_info(),
                   "sketch_rectangles": verify_rectangles(), "sketch_diagnostics": verify_diagnostics(),
                   "exact_sketch_drag": verify_exact_drag(args.rectangles or (5, 25))}
        print(json.dumps(results, allow_nan=False, indent=2))
        return 0
    samples = args.trials if args.trials is not None else (3 if args.quick else FORMAL_TRIALS)
    if samples < (1 if args.quick else FORMAL_TRIALS):
        parser.error(f"provide at least {1 if args.quick else FORMAL_TRIALS} trials")

    small_size, medium_size = (5, 12) if args.quick else (30, 150)
    results = {"mode": "quick" if args.quick else "acceptance", "environment": machine_info(),
               "kernel": kernel_identity(), "features": fixtures.feature_smoke(),
               "semantic_anchor": verify_semantic_anchor(),
               "sketch_rectangles": verify_rectangles(), "sketch_diagnostics": verify_diagnostics(),
               "exact_sketch_drag": verify_exact_drag()}
    results["plate_small"], small_cases = verify_plate(small_size)
    small_late = results["plate_small"]["cases"]["late_radius"]
    results["storage"] = verify_storage(small_cases["late_radius"], small_size, small_late["measure"])
    results["history"] = verify_history(small_cases)
    results["plate_medium"], _ = verify_plate(medium_size, trials=samples)
    p95 = results["plate_medium"]["late_warm"]["wall"]["p95_ms"]
    passed = p95 <= LATE_LIMIT_MS
    results["medium_late_gate"] = {"verified": not args.quick, "passed": None if args.quick else passed,
                                   "p95_ms": p95, "limit_ms": LATE_LIMIT_MS}
    results["memory"] = peak_memory()
    if args.json:
        print(json.dumps(results, allow_nan=False, indent=2))
    else:
        print(f"Correctness passed for {small_size}/{medium_size} holes, six core features and sketch fixtures")
        print(f"Late edit: {samples} warm repetitions, p95 {p95:.2f} ms, "
              f"acceptance {'not evaluated' if args.quick else ('passed' if passed else 'failed')}")
        for name in ("plate_small", "plate_medium"):
            for label in ("early_width", "early_radius", "late_radius"):
                case = results[name]["cases"][label]
                print(f"{name} {label}: incremental {case['incremental']['wall_ms']:.2f} ms, "
                      f"full {case['full']['wall_ms']:.2f} ms")
        print("Storage roundtrip, corrupt digest, cancellation, stale result, undo/redo and history branch passed")
    return 0 if args.quick or passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
