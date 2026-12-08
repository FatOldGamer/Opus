"""Replay the two F5.5 point gestures through live Tk canvas bindings."""

import argparse
from dataclasses import replace
from importlib.util import module_from_spec, spec_from_file_location
import json
from math import hypot
from pathlib import Path
from random import Random
import sys
import tkinter as tk

ROOT = Path.cwd()
sys.path.insert(0, str(ROOT))

from audit.formal import PHASE55_CRITERIA
from phase1.model import History, Parameters, _resolve_sketch, new_document
from phase1.sketch import solve
from phase5.sketch_solver.continuation import DragSession
from phase5.sketch_solver.solver_baseline import FIXTURES
from phase5.sketch_solver.solver_f55 import _drag_fixture, _drag_oracle


def load_editor(path):
    module_name = "phase1._f55_desktop_candidate"
    spec = spec_from_file_location(module_name, path.resolve())
    module = module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


class Observation(DragSession):
    sessions = []

    def __init__(self, source, point):
        super().__init__(source, point)
        self.seed_solution = self.accepted
        self.events = []
        self.sessions.append(self)

    def move(self, target):
        event = super().move(target)
        self.events.append(event)
        return event


class TestApplication:
    def __init__(self, root, module, document):
        self.root = root
        self.result = None
        self.history = History()
        self.history.accept(self.history.request(document, "open").revision)
        self.submit = module.OpusApp.submit.__get__(self)
        self.submissions = []

    def _send(self, request, label):
        self.submissions.append((request, label))


def _document(fixture):
    sketch, point = _drag_fixture(fixture)
    source = fixture["source"]
    # JSON fixture anchors are arrays; the editor and persisted documents use tuples.
    constraints = [replace(row, value=tuple(row.value)) if isinstance(row.value, list) else row
                   for row in sketch.constraints]
    if "radius" in source:
        dimension = next(index for index, row in enumerate(constraints) if row.kind == "radius")
        value = source["radius"]
    else:
        dimension = next(index for index, row in enumerate(constraints) if row.kind == "distance")
        value = source["length"]
    # Keep both scalar and tuple expressions in the original UI input.
    constraints[0] = replace(constraints[0], value=("0 mm", "0 mm"))
    constraints[dimension] = replace(constraints[dimension], value="nominal")
    document = replace(new_document(), parameters=(("nominal", f"{value} mm"),),
                       sketch=replace(sketch, constraints=tuple(constraints)), features=(), profile=())
    return document, point


def show(root, module, fixture):
    document, point = _document(fixture)
    app = TestApplication(root, module, document)
    editor = module.SketchEditor(app, document)
    root.update()
    return app, editor, document, point


def emit(editor, event, x, y):
    editor.preview.event_generate(event, x=x, y=y, when="now")
    editor.update_idletasks()


def drive(root, module, fixture, number, aims, tolerance):
    app, editor, document, point = show(root, module, fixture)
    source = fixture["source"]
    try:
        px, py = (round(value) for value in editor.point_markers[point])
        a = editor.point_markers["A"]
        b = editor.point_markers["B"]
        pixels_per_mm = (b[0] - a[0]) / (source["B"][0] - source["A"][0])
        assert pixels_per_mm > 0
        previous = len(Observation.sessions)
        before = {key: tuple(value) for key, value in editor.rows.items()}
        emit(editor, "<ButtonPress-1>", px, py)
        assert len(Observation.sessions) == previous
        steps = []
        for index, aim in enumerate(aims):
            x = round(px + (aim[0] - source[point][0]) * pixels_per_mm)
            y = round(py - (aim[1] - source[point][1]) * pixels_per_mm)
            expected_target = (source[point][0] + (x - px) / pixels_per_mm,
                               source[point][1] - (y - py) / pixels_per_mm)
            emit(editor, "<B1-Motion>", x, y)
            assert len(Observation.sessions) == previous + 1, (fixture["id"], number, index, editor._drag_error)
            observed = Observation.sessions[-1]
            assert len(observed.events) == index + 1
            event = observed.events[-1]
            previous_solution = observed.seed_solution if index == 0 else observed.events[-2].exact
            assert event.accepted and event.seed == previous_solution.points[point]
            assert event.generation == index + 1
            assert hypot(event.target[0] - expected_target[0], event.target[1] - expected_target[1]) <= 1e-12
            quantization = tuple(abs(realized - requested) for realized, requested in zip(event.target, aim, strict=True))
            assert max(quantization) <= .5 / pixels_per_mm + 1e-12
            proof = _drag_oracle(event.exact, point, expected_target, source, tolerance)
            assert proof["oracle_matches"], proof
            assert before == {key: tuple(value) for key, value in editor.rows.items()}
            assert not app.submissions and app.history.pending is None
            steps.append({"generation": event.generation, "pointer_pixel": [x, y], "requested_mm": aim,
                          "realized_mm": event.target, "quantization_mm": quantization, **proof})
            if index == 1:
                # The next event still uses the projection of the press, after real Tk resize/layout.
                old_width = editor.preview.winfo_width()
                editor.geometry("965x566")
                editor.update()
                assert editor.preview.winfo_width() != old_width
        emit(editor, "<ButtonRelease-1>", x, y)
        assert len(observed.events) == len(aims)
        assert editor.changed and app.history.current == document and not app.submissions
        assert tuple(editor.rows["constraints"]) == document.sketch.constraints
        editor.apply()
        assert len(app.submissions) == 1
        request, _ = app.submissions[0]
        assert request.document.sketch.constraints == document.sketch.constraints
        resolved = _resolve_sketch(request.document.sketch, Parameters(request.document.parameters))
        recovered = solve(resolved)
        assert recovered.points == observed.accepted.points and recovered.radii == observed.accepted.radii
        assert app.history.accept(request.revision) and app.history.can_undo
        assert app.history.current == request.document
        assert app.history.accept(app.history.request(action="undo").revision) and app.history.current == document
        assert app.history.accept(app.history.request(action="redo").revision) and app.history.current == request.document
        return {"trajectory": number, "events": steps, "one_apply_transaction": True,
                "undo_redo_equal": True, "raw_constraints_equal": True}
    finally:
        if editor.winfo_exists():
            editor.destroy()


def select_and_cancel(root, module, fixture):
    app, editor, document, point = show(root, module, fixture)
    try:
        px, py = (round(value) for value in editor.point_markers[point])
        before = len(Observation.sessions)
        emit(editor, "<ButtonPress-1>", px, py)
        emit(editor, "<ButtonRelease-1>", px, py)
        assert editor.selection() == ("points", next(i for i, row in enumerate(document.sketch.points)
                                                     if row.id == point))
        assert len(Observation.sessions) == before and not editor.changed
        emit(editor, "<ButtonPress-1>", px, py)
        emit(editor, "<B1-Motion>", px - 96, py - 91)
        assert len(Observation.sessions) == before + 1
        assert Observation.sessions[-1].accepted != Observation.sessions[-1].seed_solution
        editor.preview.focus_force()
        root.update()
        editor.preview.event_generate("<KeyPress-Escape>", when="now")
        emit(editor, "<ButtonRelease-1>", px - 96, py - 91)
        assert editor._drag is None and not editor.changed
        assert tuple(editor.rows["points"]) == document.sketch.points
        assert tuple(editor.rows["circles"]) == document.sketch.circles
        editor.apply()
        assert not app.submissions and app.history.current == document and not app.history.can_undo
    finally:
        if editor.winfo_exists():
            editor.destroy()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--candidate", type=Path, default=ROOT / "phase1/app.py")
    parser.add_argument("--fixture")
    parser.add_argument("--trajectory", type=int)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.output.exists():
        parser.error("Kies een nieuw uitvoerpad.")
    module = load_editor(args.candidate)
    module.DragSession = Observation
    plan = json.loads(PHASE55_CRITERIA.read_bytes())
    criteria = plan["phase55"]["drag"]
    fixtures = json.loads(FIXTURES.read_bytes())["cases"]
    pointer = Random(plan["protocol"]["seed"])
    root = tk.Tk()
    root.title("Opus F5.5 verificatie")
    root.geometry("1000x620+30+30")
    root.update()
    report = {}
    try:
        for fixture in fixtures:
            fixture_id = fixture["id"]
            if fixture_id not in criteria["fixtures"]:
                continue
            _, point = _drag_fixture(fixture)
            offsets = fixture["pointer_offsets"]
            sequences = [
                [
                    tuple(a + delta + pointer.uniform(-.05, .05) for a, delta in
                          zip(fixture["source"][point], offsets[(number + index) % len(offsets)], strict=True))
                    for index in range(criteria["accepted_pointer_steps_per_trajectory"])
                ]
                for number in range(criteria["trajectories_per_fixture"])
            ]
            if args.fixture is not None and fixture_id != args.fixture:
                continue
            selected = range(len(sequences)) if args.trajectory is None else [args.trajectory]
            report[fixture_id] = [drive(root, module, fixture, number, sequences[number],
                                         criteria["minimum_position_tolerance_mm"]) for number in selected]
        if not report:
            parser.error("Geen geregistreerde sleepfixture geselecteerd.")
        select_and_cancel(root, module, fixtures[0])
    finally:
        root.destroy()
    with args.output.open("x", encoding="utf-8", newline="\n") as stream:
        json.dump({"cases": report, "click_select_unchanged": True, "escape_restored": True},
                  stream, ensure_ascii=False, indent=2)
        stream.write("\n")


if __name__ == "__main__":
    main()
