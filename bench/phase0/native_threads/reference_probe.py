"""Pair like-for-like eager reference forwarding on the Phase1 part pipeline."""

from argparse import ArgumentParser
from dataclasses import asdict
from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path
from platform import platform, processor
from random import Random
from statistics import median
from subprocess import PIPE, Popen
import sys
from tempfile import TemporaryDirectory
from time import perf_counter_ns
from unittest.mock import patch

from OCP.BRepTools import BRepTools
from OCP.collections import IndexedMap_TopoDS_Shape_TopTools_ShapeMapHasher

from phase1 import features, references
from phase1.cpu_topology import physical_cpus, set_affinity
from .compare import _python_module_path, _sha
from .pool_probe import _p95, _paired_ratio


ROOT = Path(__file__).resolve().parents[2]
WIDTHS = tuple(range(41, 49))
OPERATIONS = ("extrude", "hole", "fillet")


def _require(condition, message):
    if not condition:
        raise RuntimeError(message)


def _digest(shape):
    output = BytesIO()
    BRepTools.Write_s(shape, output)
    return sha256(output.getbuffer()).hexdigest()


def _witness(stage):
    origins = {key: [{**asdict(origin), "entities": list(origin.entities)} for origin in values]
               for key, values in references.provenance(stage).items()}
    return {"operation": stage.ancestry["operation"], "input_copies": stage.ancestry["input_copies"],
            "references": {key: len(members) for key, members in stage.refs.items()},
            "history": stage.ancestry.get("references", {}), "origins": origins,
            "ambiguous": sorted(stage.ambiguous)}


def _signatures(stages):
    return [{"body": _digest(stage.shape),
             "references": {key: [_digest(member) for member in members]
                            for key, members in sorted(stage.refs.items())}}
            for stage in stages]


def _python_plate(width):
    stages, samples = [], {}
    topology = features._shape_index
    eager = references.inherit_references
    row = None

    def timed_index(*args, **kwargs):
        begin = perf_counter_ns()
        result = topology(*args, **kwargs)
        row["topology_ms"] += (perf_counter_ns() - begin) / 1e6
        return result

    def timed_reference(*args):
        begin = perf_counter_ns()
        result = eager(*args)
        row["history_ms"] += (perf_counter_ns() - begin) / 1e6
        return result

    def make_stock():
        return features.extrude(((0, 0), (width, 0), (width, 24), (0, 24)), 10,
                                point_ids=tuple("ABCD"), reference_source="Stock")

    builders = (make_stock, lambda: features.hole(stages[-1], 10, 8, 4),
                lambda: features.fillet(stages[-1], 2))
    with patch.object(features, "_shape_index", timed_index), patch.object(features, "inherit_references", timed_reference):
        for operation, build in zip(OPERATIONS, builders, strict=True):
            members = [shape for values in stages[-1].refs.values() for shape in values] if stages else ()
            unique = IndexedMap_TopoDS_Shape_TopTools_ShapeMapHasher()
            for shape in members:
                unique.Add(shape)
            row = {"topology_ms": 0.0, "history_ms": 0.0, "live_refs": len(members), "distinct_refs": unique.Size()}
            begin = perf_counter_ns()
            stage = build()
            row["wall_ms"] = (perf_counter_ns() - begin) / 1e6
            stages.append(stage)
            samples[operation] = row
    return stages, {"width_mm": width, "features": samples}


def _baseline(directory, fixtures):
    result = {}
    for width in WIDTHS:
        expected = fixtures[str(width)]
        native_hashes = []
        for operation, witness in zip(OPERATIONS, expected, strict=True):
            prefix = f"{width}-{operation}"
            signatures = {}
            for index, (name, count) in enumerate(sorted(witness["references"].items())):
                signatures[name] = [_sha(directory / f"{prefix}-{index}-{i}.brep") for i in range(count)]
            native_hashes.append({"body": _sha(directory / f"{prefix}.brep"), "references": signatures})
        _require(len(expected[0]["references"]) == 20 and sum(expected[0]["references"].values()) == 20,
                 "Stock fixture did not create its 20 named members")
        for index in (1, 2):
            _require(expected[index]["references"].keys() == expected[0]["references"].keys()
                     and sum(len(value) for value in expected[index]["history"].values()) == 20,
                     f"Phase1 {OPERATIONS[index]} did not carry all named history through {width} mm plate")
        result[width] = {"metadata": expected, "geometry_sha256": native_hashes}
    return result


def _python_batch(order, baseline):
    rows = []
    for width in order:
        stages, row = _python_plate(width)
        expected = baseline[width]
        _require([_witness(stage) for stage in stages] == expected["metadata"],
                 f"Python history or provenance differs from native at width {width}")
        _require(_signatures(stages) == expected["geometry_sha256"],
                 f"Python geometry or an actual named member differs from native at width {width}")
        rows.append(row)
    return rows


def _read(native):
    line = native.stdout.readline()
    if not line:
        raise RuntimeError(f"Native reference probe did not return a result (exit code {native.poll()})")
    return json.loads(line)


def _request_native(native, order):
    native.stdin.write(" ".join(map(str, order)) + "\n")
    native.stdin.flush()
    return _read(native)


def _summarize(pairs):
    result = {}
    for operation in OPERATIONS:
        def summarize(route):
            output = {}
            for field in ("wall_ms", "topology_ms", "history_ms"):
                samples = [sum(row["features"][operation][field] for row in trial[route]) / len(WIDTHS)
                           for trial in pairs]
                output[field + "_per_plate"] = {"p50": median(samples), "p95": _p95(samples),
                                                "min": min(samples), "max": max(samples)}
            return output

        one = pairs[0]["python"][0]["features"][operation]
        result[operation] = {"live_named_members_per_plate": one["live_refs"],
                             "distinct_live_members_per_plate": one["distinct_refs"],
                             **{route: summarize(route) for route in ("python", "cpp")}}
        if one["live_refs"]:
            history = {}
            for route in ("python", "cpp"):
                samples = [sum(row["features"][operation]["history_ms"] for row in trial[route])
                           for trial in pairs]
                history[route] = samples
                result[operation][route]["history_us_per_live_named_member"] = (
                    1000 * median(samples) / (len(WIDTHS) * one["live_refs"]))
                result[operation][route]["history_us_per_distinct_live_member"] = (
                    1000 * median(samples) / (len(WIDTHS) * one["distinct_refs"]))
            result[operation]["python_cpp_history_ratio"] = _paired_ratio(history["python"], history["cpp"])
    return result


def run(executable, dll_dir, historical_path, blocks):
    cpu = physical_cpus(1)
    _require(len(cpu) == 1 and set_affinity(cpu) == "process-mask", "One Windows physical core is required")
    mask = 1 << cpu[0].logical_index
    env = {**os.environ, "PATH": str(dll_dir) + os.pathsep + os.environ["PATH"], "MIMALLOC_DISABLE_REDIRECT": "1"}
    historical = json.loads(historical_path.read_text(encoding="utf-8"))
    prior_refs = sorted(historical["baseline_witnesses"][0]["measurement"]["references"])
    _require(prior_refs == ["edge", "face"], "Unexpected original Phase0 reference evidence")
    with TemporaryDirectory(prefix="opus-ref-parity-") as directory, Popen(
            [str(executable), "--reference-probe", directory], env=env, stdin=PIPE, stdout=PIPE,
            text=True, encoding="utf-8", bufsize=1) as native:
        try:
            ready = _read(native)
            _require(ready["allocator"]["name"] == "ucrt" and ready["windows_affinity_mask"] == mask,
                     "Use UCRT and the same one-core affinity for the native samples")
            dlls = {}
            for location in ready["occt_dlls"]:
                path = Path(location)
                _require(path.parent.samefile(dll_dir) and path.samefile(_python_module_path(path.name)),
                         f"Python and C++ loaded different kernel files for {path.name}")
                dlls[path.name] = _sha(path)
            _require(dlls == historical["occt_dll_sha256"], "OCCT binary identities differ from the prior experiment")
            baseline = _baseline(Path(directory), ready["fixtures"])
            for _ in range(2):
                _python_batch(WIDTHS, baseline)
                _request_native(native, WIDTHS)
            paired, random = [], Random(1729)
            for index in range(blocks):
                order = random.sample(WIDTHS, len(WIDTHS))
                routes = ("cpp", "python") if index % 2 else ("python", "cpp")
                trial = {"block": index + 1, "order": order, "first": routes[0]}
                for route in routes:
                    trial[route] = (_request_native(native, order) if route == "cpp" else _python_batch(order, baseline))
                    _require([row["width_mm"] for row in trial[route]] == order, "A paired route changed job order")
                for left, right in zip(trial["python"], trial["cpp"], strict=True):
                    for operation in OPERATIONS:
                        a, b = left["features"][operation], right["features"][operation]
                        _require(all(a[key] == b[key] for key in ("live_refs", "distinct_refs")),
                                 "Phase1 arms did not forward the same number of named members")
                paired.append(trial)
        finally:
            if native.poll() is None:
                native.stdin.write("stop\n")
                native.stdin.flush()
        _require(native.wait() == 0, "Native reference probe failed")
    return {"protocol": {"blocks": blocks, "widths_mm": WIDTHS, "seed": 1729, "workers": 1,
                         "execution": "alternating Python/C++ blocks with the same seeded body order",
                         "wall_scope": "each feature from input through OCCT and complete eager named history",
                         "history_scope": "full forwarding of modified, generated, deleted and surviving members using "
                                          "an already constructed result topology index",
                         "native_allocator": ready["allocator"],
                         "prior_phase0_named_keys": prior_refs},
            "host": {"platform": platform(), "processor": processor(), "logical_cpu": cpu[0].logical_index},
            "native_executable_sha256": _sha(executable), "kernel_dlls_sha256": dlls,
            "prior_phase0_results_sha256": _sha(historical_path),
            "source_sha256": {file: _sha(ROOT / file) for file in ("phase1/features.py", "phase1/references.py",
                               "phase0/native_threads/reference_probe.hpp", "phase0/native_threads/reference_probe.py")},
            "summary": _summarize(paired), "width_evidence": baseline, "pairs": paired}


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("executable", type=Path)
    parser.add_argument("--dll-dir", type=Path, default=Path(sys.prefix) / "Lib/site-packages/cadquery_ocp_novtk.libs")
    parser.add_argument("--historical", type=Path, default=ROOT / "phase0" / "feature-call-results.json")
    parser.add_argument("--blocks", type=int, default=32)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if (args.blocks < 1 or args.output.exists() or not args.executable.is_file()
            or not args.historical.is_file() or not args.dll_dir.is_dir()):
        parser.error("Use a positive block count, existing executable/DLLs/evidence and a fresh output")
    report = run(args.executable.resolve(), args.dll_dir.resolve(), args.historical.resolve(), args.blocks)
    with args.output.open("x", encoding="utf-8") as file:
        json.dump(report, file, indent=2, allow_nan=False)
        file.write("\n")
    print(json.dumps(report["summary"], indent=2))


if __name__ == "__main__":
    main()
