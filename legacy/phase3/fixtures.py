"""Drawing plans with explicit module scope and independent geometric witnesses."""

from dataclasses import replace

from phase2.fixtures import FIRST_MODULE
from phase2.model import Assembly
from phase2.storage import commit_edits, encode_body, primitive

from .drawing import Anchor, DimensionSpec, Section, ViewSpec
from .workbench import BalloonPlan, DrawingPlan, SheetPlan


SHARED_BOLT = "bolt:0000"


def _scope(assembly, module):
    scope = tuple(sorted(item.id for item in assembly.occurrences.values() if item.module == module))
    if len(scope) != 10:
        raise ValueError(f"Drawing fixture needs the ten exact occurrences of {module}")
    return scope


def _dimension(module, sheet, view_id, origin):
    return DimensionSpec(f"{sheet}-sled-x", view_id, Anchor(point=origin), Anchor(f"{module}:sled", "min_x"))


def analytic_plan(assembly):
    """One A3 portrait first-angle sheet with a top dimension and a true y=60 cut."""
    module = FIRST_MODULE
    origin = assembly.grounded[module].translation
    ox, oy, oz = origin
    scope = _scope(assembly, module)
    front = ViewSpec("a01-front", (0, 1, 0), (0, 0, 1), scope, origin=(20, 340), model_origin=origin)
    top = ViewSpec("a01-top", (0, 0, -1), (0, 1, 0), scope, origin=(20, 190),
                   parent=front.id, model_origin=origin)
    section = ViewSpec("a01-section", (0, 1, 0), (0, 0, 1), scope, origin=(20, 120), parent=front.id,
                       section=Section((ox, oy + 60, oz), (0, 1, 0)), model_origin=origin)
    sheet = SheetPlan("a01", "Lineaire module, eerstehoekprojectie", (front, top, section),
                      (_dimension(module, "a01", top.id, origin),),
                      (BalloonPlan(top.id, f"{module}:sled", (245, 260)),),
                      width_mm=297, height_mm=420, bom_top_left=(22, 110))
    return DrawingPlan("Analytisch moduleblad", (sheet,))


def scoped_plan(assembly, modules):
    """Six independent, orthographic exact views per sheet on specified modules."""
    sheets = []
    # One pass groups requested scopes even when the source contains 50,000 leaves.
    scopes = {module: [] for module in modules}
    for occurrence in assembly.occurrences.values():
        if occurrence.module in scopes:
            scopes[occurrence.module].append(occurrence.id)
    for index, (module, scope) in enumerate(scopes.items(), 1):
        if len(scope) != 10:
            raise ValueError(f"Drawing fixture needs ten module occurrences for {module}")
        scope = tuple(sorted(scope))
        sheet_id = f"s{index:02d}"
        datum = assembly.grounded[module].translation
        x, y, z = datum
        origin = x + 100, y + 60, z + 16
        front_id = f"{sheet_id}-front"

        def view(kind, direction, up, location, *, section=None, parent=front_id):
            return ViewSpec(f"{sheet_id}-{kind}", direction, up, scope, scale=.5, origin=location,
                            section=section, parent=parent, model_origin=origin)

        front = view("front", (0, 1, 0), (0, 0, 1), (68, 214), parent=None)
        top = view("top", (0, 0, -1), (0, 1, 0), (68, 140))
        cut_y = Section((x, y + 60, z), (0, 1, 0))
        cut_x = Section((x + 100, y, z), (1, 0, 0))
        views = (front, top,
                 view("section-y", (0, 1, 0), (0, 0, 1), (207, 214), section=cut_y),
                 view("right", (1, 0, 0), (0, 0, 1), (207, 140)),
                 view("rear", (0, -1, 0), (0, 0, 1), (347, 214)),
                 view("section-x", (1, 0, 0), (0, 0, 1), (347, 140), section=cut_x))
        dims = (_dimension(module, sheet_id, top.id, datum),)
        balloons = (BalloonPlan(top.id, f"{module}:sled", (128, 163)),)
        sheets.append(SheetPlan(sheet_id, f"Module {module}", views, dims, balloons,
                                width_mm=420, height_mm=297, bom_top_left=(18, 90)))
    return DrawingPlan("Maatvaste samenstellingsbladen", tuple(sheets))


def bolt_modules(assembly, definition_id=SHARED_BOLT):
    return tuple(sorted({occurrence.module for occurrence in assembly.occurrences.values()
                         if occurrence.definition_id == definition_id}))


def edit_bolt_definition(path, definition_id=SHARED_BOLT):
    """Edit a prepared copy, retaining the same occurrence IDs, poses and outer bounds."""
    with Assembly(path) as assembly:
        old = assembly.definitions[definition_id]
        revision = assembly.revision
        scopes = bolt_modules(assembly, definition_id)
    if old.kind != "cylinder" or not scopes:
        raise ValueError("Expected a shared cylindrical bolt definition")
    replacement = replace(old, bore_radius=old.bore_radius + .08)
    body, digest = encode_body(primitive(replacement))
    commit_edits(path, revision, revision + 1, ((replacement, body, digest),), (), (), {})
    return old, replacement, scopes
