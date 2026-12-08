"""Exact-operation adapter using the Opus model, assembly and drawing entry points."""

from contextlib import ExitStack, contextmanager
from dataclasses import asdict
from hashlib import sha256
from pathlib import Path
from shutil import copyfile
from tempfile import TemporaryDirectory
from threading import Event, Thread
from time import perf_counter_ns

from phase0.verify import peak_memory
from .contracts import ASSEMBLY, DRAWING, PLATE, SIMPLE, SMALL_PLATE, canonical_json


class OperationTimeout(TimeoutError):
    def __init__(self, timeout_ms, elapsed_ms):
        super().__init__(f"Opus exceeded {timeout_ms} ms")
        self.elapsed_ms = elapsed_ms


def _timed(operation, timeout_ms, *, gate=None):
    start = perf_counter_ns() if gate is None else gate()
    deadline = start + timeout_ms * 1_000_000

    def cancelled():
        return perf_counter_ns() >= deadline

    try:
        outcome = operation(cancelled)
    except Exception as error:
        if cancelled():
            raise OperationTimeout(timeout_ms, (perf_counter_ns() - start) / 1_000_000) from error
        raise
    elapsed = (perf_counter_ns() - start) / 1_000_000
    if elapsed >= timeout_ms:
        raise OperationTimeout(timeout_ms, elapsed)
    return outcome, elapsed


@contextmanager
def _action_memory():
    from phase2.metrics import ProcessMemory

    memory = ProcessMemory()
    stop = Event()
    failure = []

    def poll():
        try:
            while not stop.wait(.005):
                memory.sample()
        except OSError as error:
            failure.append(error)

    try:
        memory.sample()
        worker = Thread(target=poll, name="opus-peak-private-bytes")
        worker.start()
        try:
            yield memory
        finally:
            stop.set()
            worker.join()
            memory.sample()
            if failure:
                memory.maximum = None
    finally:
        memory.close()


def _returned(value, elapsed, diagnostics=None, *, sample=None):
    if sample is None:
        memory = peak_memory()
        metrics = {"peak_private_bytes": memory["peak_private_commit_bytes"] if memory else None,
                   "memory_scope": "Python/OCCT process lifetime peak private commit including setup and oracle"}
    else:
        metrics = {"peak_private_bytes": sample.maximum, "memory_sample_count": sample.samples,
                   "memory_scope": "OS private commit sampled immediately before, during and after exact update"}
    return {"duration_ms": elapsed, "evidence": value, "diagnostics": diagnostics or {}, **metrics}


@contextmanager
def _plate(count, sample_memory):
    from phase1.fixtures import plate, plate_oracle
    from phase1.model import evaluate, update_parameter

    document = plate(count)
    baseline = evaluate(document)
    plate_oracle(baseline, count)

    def run(timeout_ms):
        def edit(cancel):
            edited = update_parameter(document, "breedte", "1201 mm")
            return evaluate(edited, previous=baseline, cancel=cancel)

        memory = None
        if sample_memory:
            with _action_memory() as memory:
                changed, elapsed = _timed(edit, timeout_ms)
        else:
            changed, elapsed = _timed(edit, timeout_ms)
        oracle = plate_oracle(changed, count, width=1201)
        evidence = {"native_parametric": True,
                    "before": {"length_mm": baseline.measure["bounds"][3],
                               "cut_features": len(baseline.document.features) - 1,
                               "volume_mm3": baseline.measure["volume"]},
                    "after": {"length_mm": changed.measure["bounds"][3],
                              "cut_features": len(changed.document.features) - 1,
                              "volume_mm3": changed.measure["volume"],
                              "bounds_mm": changed.measure["bounds"], "holes_mm": oracle["holes_mm"]}}
        return _returned(evidence, elapsed, {"operation_steps": [asdict(step) for step in changed.profile],
                                            "batched_holes": changed.stage.ancestry.get("batched_holes", 0)},
                         sample=memory)

    yield run


@contextmanager
def _assembly(source, sample_memory, parallel, action_gate):
    from phase2.fixtures import FIRST_SLED
    from phase2.model import Assembly

    def run(timeout_ms):
        with Assembly(source, parallel=parallel) as assembly:
            before = {name: item.pose for name, item in assembly.occurrences.items()}
            offset = assembly.joint_for(FIRST_SLED).value
            definition = assembly.occurrences[FIRST_SLED].definition_id
            if assembly.exact_resident or assembly.resident(definition):
                raise ValueError("Opus heeft vóór de eerste edit al een exacte definitie geladen")
            edit = lambda cancel: assembly.edit_joint(FIRST_SLED, 7, cancel=cancel)
            if sample_memory:
                with _action_memory() as memory:
                    _, elapsed = _timed(edit, timeout_ms, gate=action_gate)
            else:
                _, elapsed = _timed(edit, timeout_ms, gate=action_gate)
                memory = None
            measured = assembly.measure(FIRST_SLED)
            changed = sorted(name for name, item in assembly.occurrences.items() if item.pose != before[name])
            evidence = {
                "native_joint": True, "occurrences": len(assembly.occurrences),
                "unique_definitions": len(assembly.definitions), "modules": len(assembly.grounded),
                "before": {"target_exact_state": "deferred", "offset_mm": offset,
                           "translation_mm": before[FIRST_SLED].translation},
                "after": {"offset_mm": assembly.joint_for(FIRST_SLED).value,
                          "translation_mm": assembly.occurrences[FIRST_SLED].pose.translation,
                          "volume_mm3": measured["volume_mm3"], "world_bounds_mm": measured["world_bounds_mm"],
                          "changed_occurrences": changed},
            }
            return _returned(evidence, elapsed, {"exact_definitions_for_edit": assembly.exact_resident,
                                                  "planner": assembly.planner_profile},
                             sample=memory)

    yield run


def _exact_view(view, sheet_lines, scope):
    lines = {"visible": [], "hidden": [], "section": []}
    for line in sheet_lines:
        lines[line.kind].append([[(point[axis] - view.origin[axis]) / view.scale for axis in range(2)]
                                 for point in line.points])
    section = None
    if view.section:
        center = (100, 60, 16)
        section = {"point": [view.section.point[i] - view.model_origin[i] + center[i] for i in range(3)],
                   "normal": view.section.normal}
    return {"direction": view.direction, "up": view.up, "section": section, "scale": view.scale,
            "scope": scope, "status": "exact", "polylines": lines}


def _balloon_targets(assembly, plan):
    """Capture model-space witnesses before the registered bore edit, which preserves placements and bounds."""
    targets = {}
    for sheet in plan.sheets:
        for request in sheet.balloons:
            occurrence = assembly.occurrences[request.occurrence]
            definition = assembly.definitions[occurrence.definition_id]
            bounds = definition.bounds
            center = tuple((lo + hi) / 2 for lo, hi in zip(bounds[:3], bounds[3:], strict=True))
            targets[occurrence.id] = definition.id, occurrence.pose.point(center)
    return targets


def _export_sheets_sha256(sheets):
    return sha256(canonical_json([asdict(sheet) for sheet in sheets]).encode("utf-8")).hexdigest()


def _export_views(sheet, specification, drawing):
    views = {}
    bounds = {}
    offset = 0
    for view, label in zip(specification.views, sheet.view_labels, strict=True):
        result = drawing.views[view.id]
        sheet_lines = sheet.lines[offset:offset + len(result.lines)]
        if sheet_lines != result.lines:
            raise ValueError(f"Exportlijnen wijken af voor aanzicht {view.id} op blad {sheet.id}")
        offset += len(sheet_lines)
        views[view.id] = _exact_view(view, sheet_lines, result.scope)
        position = (view.origin[0], view.origin[1] - 4)
        if sheet_lines:
            xs, ys = zip(*(point for line in sheet_lines for point in line.points))
            bounds[view.id] = (min(xs), min(ys), max(xs), max(ys))
            left, _, _, top = bounds[view.id]
            position = (left, min(sheet.height_mm - 12, top + 4))
        if (label.text, label.scale, label.position) != (view.id.rsplit("-", 1)[-1], view.scale, position):
            raise ValueError(f"Aanzichtbijschrift wijkt af voor {view.id} op exportblad {sheet.id}")
    if offset != len(sheet.lines) or sheet.view_bounds != bounds:
        raise ValueError(f"Onverwachte lijnen of maatkaders op exportblad {sheet.id}")
    return views


def _drawing_witness(prepared, plan, targets):
    """Read the actual PDF/DXF sheet inputs after verifying their binding to the model and the plan."""
    from phase3.drawing import project

    drawing = prepared.drawing
    views = {}
    dimensions = {}
    quantities = {}
    balloons = {}
    for sheet, specification in zip(prepared.sheets, plan.sheets, strict=True):
        if ((sheet.id, sheet.title, sheet.width_mm, sheet.height_mm, sheet.bom_top_left)
                != (specification.id, specification.title, specification.width_mm,
                    specification.height_mm, specification.bom_top_left)
                or sheet.revision != f"R{prepared.revision.id}"):
            raise ValueError(f"Exportblad wijkt af van het tekenplan of de revisie: {specification.id}")
        views.update(_export_views(sheet, specification, drawing))
        by_id = {view.id: view for view in specification.views}
        for request, actual in zip(specification.dimensions, sheet.dimensions, strict=True):
            if actual != drawing.dimensions[request.id] or actual.view_id != request.view_id:
                raise ValueError(f"Maatgetuigen wijken af voor maat {request.id} op exportblad {sheet.id}")
            dimensions[actual.id] = actual.value

        parts = {row.item: row.part_number for row in sheet.bom}
        quantities[sheet.id] = {row.part_number: row.quantity for row in sheet.bom}
        if len(parts) != len(sheet.bom) or len(quantities[sheet.id]) != len(sheet.bom):
            raise ValueError(f"Dubbele stuklijstpositie of onderdeelnummer op exportblad {sheet.id}")
        assignments = {}
        for request, actual in zip(specification.balloons, sheet.balloons, strict=True):
            part, world_center = targets[request.occurrence]
            view = by_id[request.view_id]
            if (request.occurrence not in drawing.views[view.id].scope or parts.get(actual.label) != part
                    or actual.anchor != project(view, world_center) or actual.position != request.position):
                raise ValueError(f"Ballon voor {request.occurrence} wijkt af op exportblad {sheet.id}")
            assignments[request.occurrence] = parts[actual.label]
        balloons[sheet.id] = assignments
    return {"views": views, "dimensions_mm": dimensions, "bom_by_sheet": quantities,
            "balloon_parts_by_occurrence": balloons}


@contextmanager
def _drawing(source, workspace, sample_memory, qualify_baseline, parallel, replay_changed_source, action_gate):
    from phase2.model import Assembly
    from phase3.drawing import drawing_planner
    from phase3.fixtures import SHARED_BOLT, bolt_modules, edit_bolt_definition, scoped_plan
    from phase3.vault import Vault, checkpoint
    from phase3.workbench import drawing_source, prepare_drawing, prepare_open_drawing

    with Assembly(source) as assembly:
        modules = bolt_modules(assembly)
        plan = scoped_plan(assembly, modules)
        targets = _balloon_targets(assembly, plan)
        probe = next(item.id for item in assembly.occurrences.values() if item.definition_id == SHARED_BOLT)
        before_volume = assembly.measure(probe)["volume_mm3"]
        counts = len(assembly.occurrences), len(assembly.definitions)

    with TemporaryDirectory(prefix="opus-phase4-", dir=workspace) as paths, ExitStack() as resources:
        directory = Path(paths)
        vault = Vault(directory / "vault")
        started = perf_counter_ns()
        planner = resources.enter_context(drawing_planner()) if parallel else False
        planner_start_ms = (perf_counter_ns() - started) / 1e6 if parallel else None
        baseline = prepare_drawing(vault, vault.pin(source, "baseline"), plan, planner=planner)
        trial_id = 0
        changed_source = None

        def run(timeout_ms):
            nonlocal trial_id, changed_source
            trial_id += 1
            target = directory / "changed.opusasm"

            def edit(cancel):
                old, after, affected = edit_bolt_definition(target)
                if affected != modules or old.bounds != after.bounds:
                    raise ValueError("De boutbewerking veranderde de zichtscope of omhullende")
                revision = vault.pin(target, f"trial-{trial_id}", cancel=cancel)
                return old, after, revision

            try:
                if changed_source is None:
                    copyfile(source, target)
                    try:
                        (old, after, revision), edit_ms = _timed(edit, timeout_ms)
                    except OperationTimeout as error:
                        raise RuntimeError("Time-out bij voorbereiding van de gewijzigde bron") from error
                else:
                    old, after, revision, after_volume = changed_source
                    edit_ms = None
                with ExitStack() as opened:
                    def load_source(cancel):
                        current = opened.enter_context(drawing_source(vault, revision, plan, cancel))
                        for key in current.definitions:
                            checkpoint(cancel)
                            current.drawing.shape_for(key)
                        if current.assembly.exact_resident != len(current.definitions):
                            raise ValueError("De exacte tekenbronnen passen niet in het lokale laadbudget")
                        return current

                    try:
                        current, source_ready_ms = _timed(load_source, timeout_ms)
                    except OperationTimeout as error:
                        raise RuntimeError("Time-out bij het openen van de gewijzigde tekenbron") from error
                    scoped_exact_definitions = len(current.definitions)

                    def update(cancel):
                        return prepare_open_drawing(current, revision, plan, previous=baseline.drawing,
                                                    cancel=cancel, planner=planner)

                    if sample_memory:
                        with _action_memory() as memory:
                            prepared, elapsed = _timed(update, timeout_ms, gate=action_gate)
                    else:
                        prepared, elapsed = _timed(update, timeout_ms, gate=action_gate)
                        memory = None
                if changed_source is None:
                    with Assembly(target) as assembly:
                        after_volume = assembly.measure(probe)["volume_mm3"]
                    if replay_changed_source:
                        changed_source = old, after, revision, after_volume
                result = prepared.drawing
                diagnostics = {**prepared.timings, "source_edit_ms": edit_ms, "source_ready_ms": source_ready_ms,
                               "scoped_exact_definitions_ready": scoped_exact_definitions,
                               "hlr_calls": result.profile["hlr_calls"],
                               "planner_mode": result.profile["planner_mode"],
                               "planner_slots": result.profile["planner_slots"],
                               "planner_jobs": result.profile["planner_jobs"],
                               "planner_start_ms": planner_start_ms,
                               "planner_worker_pids": [worker["pid"] for worker in planner.workers] if planner else [],
                               "recomputed_views": len(result.recomputed_views)}
                evidence = {"native_associative": True, "occurrences": counts[0], "unique_definitions": counts[1],
                            "before": {"bore_radius_mm": old.bore_radius, "bolt_volume_mm3": before_volume},
                            "after": {"bore_radius_mm": after.bore_radius, "bolt_volume_mm3": after_volume},
                            "bom_unchanged": [sheet.bom for sheet in prepared.sheets] ==
                                             [sheet.bom for sheet in baseline.sheets],
                            "changed_views": sorted(name for name, current in result.views.items()
                                                    if current.lines != baseline.drawing.views[name].lines),
                            **_drawing_witness(prepared, plan, targets)}
                diagnostics["export_sheets_sha256"] = _export_sheets_sha256(prepared.sheets)
                if qualify_baseline and trial_id == 1:
                    evidence["baseline"] = _drawing_witness(baseline, plan, targets)
                    diagnostics["baseline_export_sheets_sha256"] = _export_sheets_sha256(baseline.sheets)
                return _returned(evidence, elapsed, diagnostics, sample=memory)
            finally:
                target.unlink(missing_ok=True)

        yield run


def prepare_opus(scenario, workspace, assembly_path, *, sample_memory=False, qualify_baseline=False,
                 parallel=True, replay_changed_source=False, action_gate=None):
    if scenario == SIMPLE:
        return _plate(1, sample_memory)
    if scenario == SMALL_PLATE:
        return _plate(30, sample_memory)
    if scenario == PLATE:
        return _plate(150, sample_memory)
    if scenario == ASSEMBLY:
        return _assembly(assembly_path, sample_memory, parallel, action_gate)
    if scenario == DRAWING:
        return _drawing(assembly_path, workspace, sample_memory, qualify_baseline, parallel, replay_changed_source,
                        action_gate)
    raise ValueError(f"Onbekend Opus-scenario: {scenario}")
