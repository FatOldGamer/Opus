"""Pair fresh and persistent native executors on the same independent OCCT bodies."""

from argparse import ArgumentParser
from itertools import product
import json
from math import ceil, isfinite
import os
from pathlib import Path
from platform import platform, processor
from random import Random
from statistics import median
from subprocess import check_output
import sys
from tempfile import TemporaryDirectory

from .compare import _pin_cores, _python_module_path, _sha


_SIZES = (8, 32, 128)
_WORKERS = (1, 8)
_MODES = ("fresh", "persistent")


def _require(condition, message):
    if not condition:
        raise RuntimeError(message)


def _p95(samples):
    return sorted(samples)[ceil(len(samples) * .95) - 1]


def _paired_ratio(before, after):
    rng = Random(1729)
    replicates = []
    for _ in range(5000):
        indices = rng.choices(range(len(before)), k=len(before))
        replicates.append(median(before[i] for i in indices) / median(after[i] for i in indices))
    replicates.sort()
    ratios = [a / b for a, b in zip(before, after, strict=True)]
    return {"pairs": len(before), "ratio_of_p50": median(before) / median(after),
            "bootstrap_95_percent": [replicates[125], replicates[4874]],
            "min_block_ratio": min(ratios), "max_block_ratio": max(ratios)}


def _observations(native, trials):
    groups = {(size, workers): [] for size, workers in product(_SIZES, _WORKERS)}
    for pair in native["pairs"]:
        bodies, workers = pair["bodies"], pair["workers"]
        _require(sorted(pair["order"]) == list(range(41, 41 + bodies)), "An executor changed the body set")
        for mode in _MODES:
            row = pair[mode]
            _require(isfinite(row["wall_ms"]) and row["wall_ms"] > 0 and row["process_cycles"] > 0,
                     f"Invalid {mode} clocks")
            _require(len(row["lanes"]) == workers
                     and all(lane["cycles"] > 0 and isfinite(lane["work_ms"]) and lane["work_ms"] > 0
                             and lane["jobs"] == bodies // workers for lane in row["lanes"]),
                     f"Invalid or incomplete {mode} worker receipts")
        groups[bodies, workers].append(pair)
    for group in groups.values():
        group.sort(key=lambda pair: pair["block"])
        _require([pair["block"] for pair in group] == list(range(1, trials + 1)), "Unpaired condition")
    for bodies in _SIZES:
        for single, parallel in zip(groups[bodies, 1], groups[bodies, 8], strict=True):
            _require(single["order"] == parallel["order"], "Worker-count conditions used different orders")
    return groups


def _metrics(rows):
    wall = [row["wall_ms"] for row in rows]
    return {"wall_p50_ms": median(wall), "wall_p95_ms": _p95(wall), "wall_min_ms": min(wall),
            "wall_max_ms": max(wall), "process_cycles_p50": median(row["process_cycles"] for row in rows),
            "sum_worker_cycles_p50": median(sum(lane["cycles"] for lane in row["lanes"]) for row in rows),
            "slowest_worker_wall_p50_ms": median(max(lane["work_ms"] for lane in row["lanes"]) for row in rows)}


def _summary(groups):
    summary = {}
    for bodies in _SIZES:
        result = {}
        for workers in _WORKERS:
            group = groups[bodies, workers]
            result[str(workers)] = {mode: _metrics([pair[mode] for pair in group]) for mode in _MODES}
            result[str(workers)]["persistent_speedup"] = _paired_ratio(
                [pair["fresh"]["wall_ms"] for pair in group], [pair["persistent"]["wall_ms"] for pair in group])
        result["eight_worker_speedup"] = {
            mode: _paired_ratio([row[mode]["wall_ms"] for row in groups[bodies, 1]],
                                [row[mode]["wall_ms"] for row in groups[bodies, 8]]) for mode in _MODES}
        summary[str(bodies)] = result
    return summary


def run(executable, dll_dir, historical_path, trials):
    cores, mask = _pin_cores()
    env = {**os.environ, "PATH": str(dll_dir) + os.pathsep + os.environ["PATH"], "MIMALLOC_DISABLE_REDIRECT": "1"}
    with TemporaryDirectory(prefix="opus-pool-baseline-") as directory:
        native = json.loads(check_output([str(executable), "--pool-probe", str(trials), directory], env=env))
        reference = {}
        for width in range(41, 41 + max(_SIZES)):
            reference[str(width)] = {name: _sha(Path(directory) / f"{width}{suffix}.brep")
                                     for name, suffix in (("body", ""), ("face", "-face"), ("edge", "-edge"))}
    _require(native["brep_and_reference_parity"] and native["windows_affinity_mask"] == mask,
             "The native run lacks registered geometry or affinity")
    _require(native["allocator"]["name"] == "ucrt", "The pool comparison must hold the allocator constant at UCRT")
    _require(native["trials"] == trials, "The native run returned an unexpected number of blocks")
    dlls = {}
    for location in native["occt_dlls"]:
        path = Path(location)
        _require(path.parent.samefile(dll_dir) and path.samefile(_python_module_path(path.name)),
                 f"Expected the exact Opus OCCT DLL for {path.name}")
        dlls[path.name] = _sha(path)
    historical = json.loads(historical_path.read_text(encoding="utf-8"))
    _require(dlls == historical["shared_occt_dlls_sha256"], "The OCCT build differs from the original eight-body test")
    first_eight = {str(width): reference[str(width)]["body"] for width in range(41, 49)}
    _require(first_eight == historical["native_brep_sha256"], "The original eight body outputs have changed")
    summary = _summary(_observations(native, trials))
    return {"protocol": {"bodies": _SIZES, "workers": _WORKERS, "blocks": trials, "seed": 1729,
                         "pool timings": "fresh includes worker create/join; persistent includes dispatch/wait",
                         "worker_scope": "per-thread cycles and wall from first job to last exact output",
                         "geometry": "every body and both named members byte-identical to serial; reference witnesses and "
                                     "kernel histories match; first eight bodies match historical output",
                         "scope": "fresh exact native candidates; retained serial witness outside timed work"},
            "host": {"platform": platform(), "processor": processor(), "physical_core_ids": cores,
                     "affinity_mask": mask},
            "native_executable_sha256": _sha(executable), "shared_occt_dlls_sha256": dlls,
            "historical_sha256": _sha(historical_path), "geometry_sha256": reference, "summary": summary, "native": native}


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("executable", type=Path)
    parser.add_argument("--dll-dir", type=Path, default=Path(sys.prefix) / "Lib/site-packages/cadquery_ocp_novtk.libs")
    parser.add_argument("--historical", type=Path, default=Path(__file__).parents[1] / "native-thread-comparison-results.json")
    parser.add_argument("--trials", type=int, default=20)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    if (args.trials < 1 or args.output.exists() or not args.executable.is_file()
            or not args.historical.is_file() or not args.dll_dir.is_dir()):
        parser.error("Use a positive block count, the native executable and OCCT DLLs, historical evidence and fresh output")
    result = run(args.executable.resolve(), args.dll_dir.resolve(), args.historical.resolve(), args.trials)
    with args.output.open("x", encoding="utf-8") as file:
        json.dump(result, file, indent=2, allow_nan=False)
        file.write("\n")
    print(json.dumps(result["summary"], indent=2))


if __name__ == "__main__":
    main()
