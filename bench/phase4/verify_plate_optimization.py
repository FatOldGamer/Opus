"""Differential correctness checks for the phase 1 plate regeneration path."""

import argparse
from copy import deepcopy
from dataclasses import replace
from hashlib import sha256
from io import BytesIO
import json
from math import acos, isclose, pi, sqrt
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import patch

from OCP.BRepTools import BRepTools

from phase1 import features, fixtures, model, storage


def require(condition, message):
    if not condition:
        raise AssertionError(message)


def native_digest(stage):
    stream = BytesIO()
    BRepTools.Write_s(stage.shape, stream)
    return sha256(stream.getbuffer()).hexdigest()


def compare(actual, expected, path="shape"):
    """Compare topology and reference identity strictly, measured geometry numerically."""
    if isinstance(expected, dict):
        require(isinstance(actual, dict) and actual.keys() == expected.keys(), f"{path}: unexpected fields")
        for key in expected:
            compare(actual[key], expected[key], f"{path}.{key}")
    elif isinstance(expected, (list, tuple)):
        require(isinstance(actual, (list, tuple)) and len(actual) == len(expected), f"{path}: wrong length")
        for index, (left, right) in enumerate(zip(actual, expected, strict=True)):
            compare(left, right, f"{path}[{index}]")
    elif isinstance(expected, float):
        tolerance = 1e-6 if path in ("shape.volume", "shape.surface_area") else 1e-7
        require(isclose(actual, expected, rel_tol=0, abs_tol=tolerance),
                f"{path}: {actual!r} differs from {expected!r}")
    else:
        require(type(actual) is type(expected) and actual == expected, f"{path}: {actual!r} differs from {expected!r}")


def compare_evaluation(actual, expected, *, prefixes=()):
    require(actual.document == expected.document, "candidate belongs to a different document")
    require(actual.solution == expected.solution, "optimizing changed the resolved sketch")
    require(tuple(actual.features) == tuple(expected.features), "active feature IDs or order changed")
    compare(actual.measure, expected.measure)
    require(actual.measure["valid"] and actual.measure["solids"] == 1, "expected a valid single solid")
    for name in prefixes:
        compare(features.measure(actual.features[name].stage), features.measure(expected.features[name].stage))


def assert_volume(result, volume, label):
    require(isclose(result.measure["volume"], volume, rel_tol=0, abs_tol=1e-6),
            f"{label}: actual volume {result.measure['volume']}, expected {volume}")


def edit_feature(document, index, **values):
    operations = list(document.features)
    operation = operations[index]
    operations[index] = replace(operation, values=tuple(dict(operation.values, **values).items()))
    return replace(document, features=tuple(operations))


def replace_operations(document, *operations):
    return replace(document, features=operations)


def full_plate_volume(width=fixtures.PLATE_WIDTH):
    return width * fixtures.PLATE_HEIGHT * fixtures.PLATE_DEPTH


def hole_volume():
    return pi * fixtures.HOLE_RADIUS**2 * fixtures.PLATE_HEIGHT


def check_baseline(base, before_measure, before_digest):
    require(native_digest(base.stage) == before_digest, "evaluation mutated the shared baseline B-rep")
    require(base.measure == before_measure, "evaluation mutated the shared baseline measurements")


def batched_holes(evaluation):
    return evaluation.stage.ancestry.get("batched_holes", 0)


def sequential(document, **options):
    with patch.object(model, "_defer_plate_hole", return_value=None):
        result = model.evaluate(document, **options)
    require(not batched_holes(result), "the serial control entered the optimized path")
    return result


def verify_warm_late(hole_count, evaluate, base, document):
    prefix_name = tuple(base.features)[-2]
    prefix = base.features[prefix_name].stage
    prefix_digest = native_digest(prefix)
    candidate = evaluate(document, previous=base)
    require(candidate.features[prefix_name].stage is prefix and native_digest(prefix) == prefix_digest,
            "warm late edit lost or mutated its exact predecessor")
    batch = batched_holes(candidate)
    require(batch <= 1, "warm late edit rebuilt an already materialized prefix")
    return {"warm_native_batched_holes": batch,
            "warm_oracle": fixtures.plate_oracle(candidate, hole_count, edited_hole=hole_count - 1)}


def verify_standard(hole_count, evaluate, serial):
    cases = fixtures.plate_cases(hole_count)
    base = evaluate(cases["baseline"])
    expected_base = serial(cases["baseline"])
    compare_evaluation(base, expected_base)
    fixtures.plate_oracle(base, hole_count)
    require(batched_holes(base) == hole_count, "fresh baseline did not make one certified batch")
    before_digest = native_digest(base.stage)
    before_measure = deepcopy(base.measure)
    names = tuple(base.features)
    primitive_stage = base.features[names[0]].stage
    primitive_digest = native_digest(primitive_stage)
    early_reuse = {"early_width": (), "early_radius": names[:1], "late_radius": names[:-1]}
    expected_hole = {"early_width": None, "early_radius": 0, "late_radius": hole_count - 1}
    checked = {}
    for label, reused in early_reuse.items():
        document = cases[label]
        candidate = evaluate(document, previous=base)
        fresh = evaluate(document)
        expected = serial(document)
        compare_evaluation(candidate, expected, prefixes=(names[1], names[-2]))
        compare_evaluation(fresh, expected)
        oracle = fixtures.plate_oracle(candidate, hole_count,
                                      width=fixtures.PLATE_WIDTH + (label == "early_width"),
                                      edited_hole=expected_hole[label])
        for name in reused:
            require(candidate.features[name] is base.features[name], f"{label}: lost reusable feature {name}")
        for name in names[len(reused):]:
            require(candidate.features[name] is not base.features[name], f"{label}: reused stale feature {name}")
        if label.startswith("early"):
            require(batched_holes(candidate) == hole_count, f"{label}: eligible early edit did not batch its holes")
        check_baseline(base, before_measure, before_digest)
        require(native_digest(primitive_stage) == primitive_digest, f"{label}: modified the original extrusion")
        checked[label] = {"reused_feature_count": len(reused), "native_batched_holes": batched_holes(candidate),
                          "fresh_native_batched_holes": batched_holes(fresh), "oracle": oracle}

    checked["late_radius"].update(verify_warm_late(hole_count, evaluate, base, cases["late_radius"]))
    check_baseline(base, before_measure, before_digest)
    unchanged = evaluate(cases["baseline"], previous=base)
    require(unchanged.stage is base.stage, "unchanged document lost its native final stage")
    return checked


def verify_feature_contracts(evaluate, serial):
    base = fixtures.plate(9)
    extrude, first, second, *tail = base.features
    disabled_hole = edit_feature(base, 2, diameter="undefined_while_suppressed").features[2]
    disabled = replace_operations(base, extrude, first, replace(disabled_hole, suppressed=True), *tail)
    reordered = replace_operations(base, extrude, second, first, *tail)
    fillet = model.Feature("Stable fillet", "fillet", (("radius", 2.0),), "top:C→D")
    boundary = replace_operations(base, extrude, first, fillet, second, *tail)
    boundary = replace(boundary, profile=boundary.profile[2:] + boundary.profile[:2])
    overlap = edit_feature(base, 2, x=dict(first.values)["x"], y=21.0)
    blind = edit_feature(base, 2, depth=5.0)
    open_rim = edit_feature(base, 2, x=0.5)
    plan = {
        "disabled": disabled, "reordered": reordered, "fillet_boundary": boundary,
        "overlap": overlap, "blind": blind, "open_rim": open_rim,
    }
    previous = evaluate(base)
    before_digest = native_digest(previous.stage)
    before_measure = deepcopy(previous.measure)
    report = {}
    for label, document in plan.items():
        current = evaluate(document, previous=previous)
        oracle = serial(document)
        prefixes = (second.id,) if label == "reordered" else ()
        compare_evaluation(current, oracle, prefixes=prefixes)
        fresh = evaluate(document)
        compare_evaluation(fresh, oracle, prefixes=prefixes)
        check_baseline(previous, before_measure, before_digest)
        batch = batched_holes(current)
        if label in ("fillet_boundary", "overlap", "blind", "open_rim"):
            require(not batch and not batched_holes(fresh), f"{label}: unsafe input produced a batched final B-rep")
        report[label] = {"active_features": list(current.features), "volume_mm3": current.measure["volume"],
                         "native_batched_holes": batch}
        if label == "disabled":
            require(second.id not in current.features, "a disabled feature produced a native stage")
            assert_volume(current, full_plate_volume() - 8 * hole_volume(), label)
        elif label == "reordered":
            require(tuple(current.features)[1:3] == (second.id, first.id), "feature sequence was not preserved")
            assert_volume(current, full_plate_volume() - 9 * hole_volume(), label)
            prefix_volume = features.measure(current.features[second.id].stage)["volume"]
            require(isclose(prefix_volume, full_plate_volume() - hole_volume(), rel_tol=0, abs_tol=1e-6),
                    "an out-of-order prefix materialized with additional holes")
        elif label == "fillet_boundary":
            anchor = fillet.anchor
            pre = features.measure(current.features[first.id].stage)
            edge, = pre["references"][anchor]
            compare(edge["bounds"], [0.0, 80.0, 12.0, 1200.0, 80.0, 12.0], "named pre-fillet edge")
            require(not current.measure["references"][anchor], "consumed fillet reference rebound to another edge")
            assert_volume(current, full_plate_volume() - 9 * hole_volume() - 1200 * 4 * (1 - pi / 4), label)
        elif label == "overlap":
            radius = fixtures.HOLE_RADIUS
            overlap_area = 2 * radius**2 * acos(1 / (2 * radius)) - sqrt(4 * radius**2 - 1) / 2
            assert_volume(current, full_plate_volume() - 9 * hole_volume() + fixtures.PLATE_HEIGHT * overlap_area, label)
        elif label == "blind":
            assert_volume(current, full_plate_volume() - (8 + 5 / fixtures.PLATE_HEIGHT) * hole_volume(), label)
        elif label == "open_rim":
            radius = fixtures.HOLE_RADIUS
            outside_area = radius**2 * acos(0.5 / radius) - 0.5 * sqrt(radius**2 - 0.25)
            assert_volume(current, full_plate_volume() - 9 * hole_volume() + fixtures.PLATE_HEIGHT * outside_area, label)

    wrong_anchor = replace_operations(base, extrude, first, replace(second, anchor="missing_face"), *tail)
    for run in (evaluate, serial):
        try:
            run(wrong_anchor)
        except model.ModelError as error:
            require(second.id in str(error) and "missing_face" in str(error),
                    f"failure was attributed to the wrong feature or reference: {error}")
        else:
            raise AssertionError("an invalid supporting face was silently rebound")
    report["invalid_anchor"] = {"feature": second.id, "error_reference": "missing_face"}
    return report


def verify_storage(evaluate, serial):
    cases = fixtures.plate_cases(9)
    with TemporaryDirectory(prefix="opus-plate-optimization-") as directory:
        path = storage.save(cases["early_width"], Path(directory) / "plate.opus")
        saved = path.read_bytes()
        reopened = storage.load(path)
        compare_evaluation(evaluate(reopened), serial(cases["early_width"]))
        require(reopened == cases["early_width"], "disk roundtrip lost parametric feature data")
        require(path.read_bytes() == saved, "loading or rebuilding touched the saved source")
    return {"source_sha256": sha256(saved).hexdigest(), "saved_bytes": len(saved)}


def verify_kernel_fallback(evaluate, serial):
    cases = fixtures.plate_cases(9)
    base = evaluate(cases["baseline"])
    document = cases["early_width"]
    expect = serial(document)
    digest = native_digest(base.stage)
    before = deepcopy(base.measure)
    failure = features.GeometryError("injected batch rejection")
    cut = features.cut_through_holes
    hole = features.hole

    with (
        patch.object(features, "cut_through_holes", side_effect=failure) as batch,
        patch.object(features, "hole", wraps=hole) as individual,
    ):
        fallback = evaluate(document, previous=base)
        require(batch.call_count == 1 and individual.call_count == 9, "batch failure did not replay every hole once")
        require(not batched_holes(fallback), "a rejected batch left a native batch receipt")
        compare_evaluation(fallback, expect)

    failed_id = document.features[4].id
    counts = 0

    def reject_one_hole(*args, **kwargs):
        nonlocal counts
        counts += 1
        if counts == 4:
            raise features.GeometryError("injected hole rejection")
        return hole(*args, **kwargs)

    with (
        patch.object(features, "cut_through_holes", side_effect=failure) as batch,
        patch.object(features, "hole", side_effect=reject_one_hole),
    ):
        try:
            evaluate(document, previous=base)
        except model.ModelError as error:
            require(failed_id in str(error) and "injected hole rejection" in str(error),
                    f"fallback lost original feature attribution: {error}")
            require(batch.call_count == 1 and counts == 4, "fallback did not stop at the first failing feature")
        else:
            raise AssertionError("the failed native replay returned a partially updated body")
    check_baseline(base, before, digest)

    with patch.object(features, "_hole_extent", side_effect=RuntimeError("injected support failure")) as support:
        try:
            evaluate(document, previous=base)
        except model.ModelError as error:
            first_hole = document.features[1].id
            require(str(error).startswith(f"{first_hole}:") and "injected support failure" in str(error),
                    f"support failure lost its feature attribution: {error}")
            require(support.call_count == 2, "failed batch qualification did not retry on the ordinary path")
        else:
            raise AssertionError("the failed support lookup returned a partially updated body")
    check_baseline(base, before, digest)

    with patch.object(features, "cut_through_holes", wraps=cut) as batch:
        recovered = evaluate(document, previous=base)
        require(batch.call_count == 1 and batched_holes(recovered) == 9, "fallback failure poisoned subsequent evaluation")
        compare_evaluation(recovered, expect)
        require(batch.call_count == 1, "measuring the final result forced redundant evaluations")
        prefix = recovered.features[document.features[3].id].stage
        first_read = prefix.shape
        require(batch.call_count == 2 and len(batch.call_args.args[1]) == 3, "a requested prefix did not materialize on demand")
        require(prefix.shape.IsSame(first_read) and batch.call_count == 2, "reading the prefix twice duplicated its B-rep")
    check_baseline(base, before, digest)
    return {"batch_rejection_replayed_holes": 9, "failure_attributed_to": failed_id,
            "support_failure_attributed_to": first_hole,
            "retry_recovered": True, "native_final_builds": 1, "requested_prefix_builds": 1}


def verify_cancellation(evaluate):
    docs = fixtures.plate_cases(9)
    base = evaluate(docs["baseline"])
    history = model.History()
    opened = history.request(base.document, action="open")
    require(history.accept(opened.revision), "could not publish baseline")
    before_digest = native_digest(base.stage)
    before_measure = deepcopy(base.measure)
    cancelled = Event()
    defer_hole, measure = model._defer_plate_hole, features.measure

    def cancel_after_plan(*args, **kwargs):
        deferred = defer_hole(*args, **kwargs)
        if deferred is not None:
            cancelled.set()
        return deferred

    def cancel_after_measure(stage):
        measured = measure(stage)
        if stage.ancestry.get("batched_holes"):
            require(measured["valid"] and measured["solids"] == 1, "late cancellation did not reach exact validation")
            cancelled.set()
        return measured

    for label, owner, hook, callback in (
        ("after_accepted_plan", model, "_defer_plate_hole", cancel_after_plan),
        ("after_native_validation", features, "measure", cancel_after_measure),
    ):
        cancelled.clear()
        pending = history.request(docs["early_width"])
        with patch.object(owner, hook, side_effect=callback):
            try:
                evaluate(pending.document, previous=base, cancel=cancelled.is_set)
            except model.Cancelled:
                require(cancelled.is_set(), f"{label}: cancelled outside the controlled checkpoint")
            else:
                raise AssertionError(f"{label}: returned a publishable candidate after cancellation")
        history.cancel()
        require(not history.accept(pending.revision) and history.current is base.document,
                f"{label}: aborted revision replaced the current document")
        check_baseline(base, before_measure, before_digest)
    return {"after_accepted_plan": True, "after_native_validation": True, "published_baseline_unchanged": True}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--holes", nargs="+", type=int, default=[30], help="plate sizes for differential replay")
    parser.add_argument("--output", type=Path, help="write evidence to a new JSON file")
    args = parser.parse_args()
    if any(count < 3 for count in args.holes):
        parser.error("each plate needs at least three holes to exercise distinct early and late prefixes")
    evaluate = model.evaluate
    result = {
        "schema": "opus.phase4.plate_optimization_correctness.v1",
        "trials_contain_timings": False,
        "standard_plates": {count: verify_standard(count, evaluate, sequential) for count in args.holes},
        "feature_contracts": verify_feature_contracts(evaluate, sequential),
        "native_fallback": verify_kernel_fallback(evaluate, sequential),
        "cancellation": verify_cancellation(evaluate),
        "storage": verify_storage(evaluate, sequential),
    }
    rendered = json.dumps(result, indent=2, ensure_ascii=False, allow_nan=False)
    if args.output is not None:
        with args.output.open("x", encoding="utf-8") as output:
            output.write(rendered + "\n")
    print(rendered)


if __name__ == "__main__":
    main()
