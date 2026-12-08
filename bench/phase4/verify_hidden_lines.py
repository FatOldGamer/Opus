"""Check projected layer precedence against a native Inventor drawing witness."""

from argparse import ArgumentParser
import json
from math import isclose
from pathlib import Path
from shutil import copyfile
from tempfile import TemporaryDirectory

from phase2.model import Assembly
from phase3.drawing import DrawingCancelled, Polyline, _assemble_lines
from phase3.fixtures import SHARED_BOLT, edit_bolt_definition, scoped_plan
from phase3.vault import Vault
from phase3.workbench import prepare_drawing

from .contracts import _section_matches, compare_view_layers
from .opus_adapter import _balloon_targets, _drawing_witness


def verify_overlaps():
    hidden = Polyline(((0, 0), (3, 0), (9, 0)), "hidden")
    visible = Polyline(((5, 0), (1, 0)), "visible")
    section = Polyline(((7, 0), (8, 0)), "section")
    crossing = Polyline(((6, -1), (6, 1)), "visible")
    parallel = Polyline(((0, .0001), (9, .0001)), "visible")
    lines = _assemble_lines((hidden, visible, section, crossing, parallel))
    expected = (Polyline(((0, 0), (1, 0)), "hidden"),
                Polyline(((5, 0), (7, 0)), "hidden"),
                Polyline(((8, 0), (9, 0)), "hidden"))
    if tuple(line for line in lines if line.kind == "hidden") != expected:
        raise AssertionError("Precedence removed a crossing or failed to clip coincident intervals.")

    diagonal = Polyline(((0, 0), (2, 2), (4, 4)), "hidden")
    cover = Polyline(((3, 3), (1, 1)), "visible")
    result = tuple(line for line in _assemble_lines((diagonal, cover)) if line.kind == "hidden")
    if result != (Polyline(((0, 0), (1, 1)), "hidden"), Polyline(((3, 3), (4, 4)), "hidden")):
        raise AssertionError("A differently segmented diagonal did not retain both exposed ends.")

    long_visible = Polyline(tuple((x, 0) for x in range(1024)), "visible")
    long_hidden = Polyline(((0, 0), (1023, 0)), "hidden")
    checkpoints = iter((False, False, True))
    try:
        _assemble_lines((long_visible, long_hidden), lambda: next(checkpoints, True))
    except DrawingCancelled:
        pass
    else:
        raise AssertionError("Polyline masking did not respond to cancellation during index construction.")


def _parity(prepared, plan, targets, native):
    witness = _drawing_witness(prepared, plan, targets)
    opus, inventor = witness["views"], native["views"]
    dimensions = witness["dimensions_mm"]
    if dimensions != native["dimensions_mm"]:
        raise AssertionError("The native and Opus associative measurements differ.")
    for name, view in inventor.items():
        other = opus[name]
        basis_matches = all(isclose(actual, expected, rel_tol=0, abs_tol=1e-9)
                            for key in ("direction", "up")
                            for actual, expected in zip(view[key], other[key], strict=True))
        if (not basis_matches or set(view["scope"]) != set(other["scope"]) or view["scale"] != other["scale"]
                or not _section_matches(view["section"], other["section"])):
            raise AssertionError(f"The view frame or native scope differs for {name}.")
    if "bom_quantities" in native:
        if witness["bom_by_sheet"] != native["bom_quantities"]:
            raise AssertionError("The native and Opus filtered BOM quantities differ.")
        balloons = native.get("native_balloons", native.get("balloons", {}))
        assignments = {sheet: {item["occurrence"]: item["definition"]} for sheet, item in balloons.items()}
        if witness["balloon_parts_by_occurrence"] != assignments:
            raise AssertionError("The native and Opus balloon part assignments differ.")
    return {**compare_view_layers(opus, inventor, inventor.keys()),
            "verified_views": sorted(inventor), "dimensions_mm": dimensions}


def check_pilot(source, native, workspace):
    receipt = json.loads(native.read_text(encoding="utf-8-sig"))
    if receipt.get("status") != "ok":
        raise ValueError("Use a successfully reopened native drawing witness.")
    with Assembly(source) as assembly:
        plan = scoped_plan(assembly, ["m00000"])
        targets = _balloon_targets(assembly, plan)
        bolt = next(item.id for item in assembly.occurrences.values() if item.definition_id == SHARED_BOLT)
    with TemporaryDirectory(prefix=".projection-check-", dir=workspace) as folder:
        vault = Vault(Path(folder) / "vault")
        prepared = prepare_drawing(vault, vault.pin(source, "drawing-pilot"), plan)
        proof = _parity(prepared, plan, targets, receipt["baseline"])
        if receipt.get("diagnostic_only"):
            if not receipt.get("native_pilot_update_verified"):
                raise ValueError("Use a successful native diagnostic source update.")
            target = Path(folder) / "changed.opusasm"
            copyfile(source, target)
            before, after, _ = edit_bolt_definition(target)
            edited = prepare_drawing(vault, vault.pin(target, "drawing-pilot-edited"), plan, previous=prepared.drawing)
            native_edit = receipt["evidence"]
            for case, path, definition in (("before", source, before), ("after", target, after)):
                with Assembly(path) as assembly:
                    volume = assembly.measure(bolt)["volume_mm3"]
                if (not isclose(native_edit[case]["bore_radius_mm"], definition.bore_radius, rel_tol=0, abs_tol=1e-6)
                        or not isclose(native_edit[case]["bolt_volume_mm3"], volume, rel_tol=0, abs_tol=1e-5)):
                    raise AssertionError("Native and Opus bolt geometry disagree across the edit.")
            proof["edited"] = _parity(edited, plan, targets, native_edit)
            proof["equivalent"] = proof["equivalent"] and proof["edited"]["equivalent"]
    return {**proof, "source": str(source), "native_witness": str(native)}


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=Path("phase2/.fixtures/small.opusasm"))
    parser.add_argument("--native", type=Path, default=Path("phase4/live-fixtures/drawing-small-inspect.json"))
    parser.add_argument("--output", type=Path, required=True)
    options = parser.parse_args()
    verify_overlaps()
    result = check_pilot(options.source.resolve(), options.native.resolve(), options.output.parent)
    options.output.write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"{result['checked_layers']} layers checked, equivalent={result['equivalent']}")
    if not result["equivalent"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
