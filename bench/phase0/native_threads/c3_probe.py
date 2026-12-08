"""Measure allocator scaling, page commit, and verified B-rep publication at three sizes."""

from argparse import ArgumentParser
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import json
from pathlib import Path
from platform import platform, processor
from random import Random
from statistics import median
import sys
from tempfile import TemporaryDirectory
from time import perf_counter

from .compare import _pin_cores, _python_module_path, _sha
from .pool_probe import _paired_ratio, _p95
from .publication_probe import (
    BASELINE_ARTIFACT, Event, ROOT, WIDTHS, _baseline, _distribution, _environment,
    _paired_p95, _parent_memory_counter, _process_run, _read, _require, _send,
    _telemetry, _thread_run, _worker,
)


FIXTURES = ("small", "plate150", "compound")
ALLOCATORS = ("ucrt", "mimalloc")
MEMORY_CONTROLS = ("warm", "touch", "fault_only", "commit")
WORKERS = (1, 8)
PUBLICATION_ROUTES = ("ucrt_eight", "process_full", "process_hash")
SCALING_ROUTES = ("ucrt_one", "mimalloc_one", "mimalloc_eight", "ucrt_eight_replay")
SEED = 1729


def _native(executable, arguments, dll_dir, allocator, stack, fixture=None):
    env = _environment(dll_dir, "threads")
    env["MIMALLOC_DISABLE_REDIRECT"] = "0" if allocator == "mimalloc" else "1"
    if fixture:
        env["OPUS_C3_FIXTURE"] = fixture
    native = stack.enter_context(_worker(executable, arguments, env))
    receipt = _read(native)
    enabled = allocator == "mimalloc"
    proof = receipt["allocator"]
    _require((proof["redirected"], proof["occt_allocation_in_mimalloc_heap"]) == (enabled, enabled),
             f"OCCT used the wrong allocator for {allocator}")
    _require(receipt["verified_reserved_and_committed_bytes"] == 0, "Unexpected precommitted custom arena")
    return native, receipt


def _check_startups(startups, dll_dir, expected_dlls):
    first, *rest = startups
    _require(len({row["pid"] for row in startups}) == len(startups)
             and all(row["qpc_frequency"] == first["qpc_frequency"] and row["occt_dlls"] == first["occt_dlls"]
                     for row in rest), "Expected distinct actors with one OCCT build and QPC clock")
    actual_dlls = {}
    for path in map(Path, first["occt_dlls"]):
        _require(path.parent.samefile(dll_dir) and path.samefile(_python_module_path(path.name)),
                 f"Unexpected loaded OCCT binary {path.name}")
        actual_dlls[path.name] = _sha(path)
    _require(actual_dlls == expected_dlls, "OCCT DLLs differ from the C and C2 experiments")
    return first["qpc_frequency"]


def _reference_baseline(native_ready, folder):
    return {"baseline_witnesses": native_ready["witnesses"], "geometry_sha256": {
        str(slot): {key: _sha(folder / f"{slot}{suffix}.brep")
                    for key, suffix in (("body", ""), ("face", "-face"), ("edge", "-edge"))}
        for slot in WIDTHS}}


def _paired(before, after):
    return {"p50": _paired_ratio(before, after), "p95": _paired_p95(before, after)}


def _paired_difference(before, after):
    random = Random(SEED)
    differences = {"p50": [], "p95": []}
    for _ in range(5000):
        indices = random.choices(range(len(before)), k=len(before))
        left, right = [before[i] for i in indices], [after[i] for i in indices]
        differences["p50"].append(median(left) - median(right))
        if len(before) >= 20:
            differences["p95"].append(_p95(left) - _p95(right))
    result = {}
    for key, statistic in (("p50", median), ("p95", _p95)):
        values = sorted(differences[key])
        result[key] = {"delta": statistic(before) - statistic(after),
                       "bootstrap_95_percent": [values[125], values[4874]]} if values else None
    return result


def _series(samples, arm, metric):
    return [block["arms"][arm][metric] for block in samples]


def _summary(samples, arms, comparisons, fields):
    distributions = {arm: {field: _distribution(_series(samples, arm, field)) for field in fields} for arm in arms}
    ratios = {f"{before}_over_{after}": {
        field: _paired(_series(samples, before, field), _series(samples, after, field))
        for field in fields if field not in {"native_page_faults", "private_commit_delta", "publication_tail_share"}}
        for before, after in comparisons}
    return {"arms": distributions, "paired_ratios": ratios}


def _blocks(actions, blocks, run, choose_order, label):
    random = Random(SEED)
    rows = []
    for block in range(1, blocks + 1):
        order = choose_order(random)
        sequence = random.sample(actions, len(actions))
        rows.append({"block": block, "body_order": order, "sequence": sequence,
                     "arms": {arm: run(arm, order) for arm in sequence}})
        if block == 1 or block % 5 == 0:
            print(f"{label}: {block}/{blocks} complete paired blocks", flush=True)
    return rows


def _publication(exe, dll_dir, fixture, blocks, cores, mask, historical):
    with TemporaryDirectory(prefix="opus-c3-") as path, Event() as clock, ExitStack() as stack:
        folder = Path(path) / "ucrt"
        actor, ready = _native(exe, ["--c3-threads", str(folder), *map(str, cores)], dll_dir, "ucrt", stack, fixture)
        known = _reference_baseline(ready, folder)
        if fixture == "small":
            _require(known["baseline_witnesses"] == historical["baseline_witnesses"]
                     and known["geometry_sha256"] == historical["geometry_sha256"], "C3 changed the historical C body")
        sizes = _baseline(ready, folder, mask, known)
        bounds = {"small": (3_000, 6_000), "plate150": (65_000, 170_000), "compound": (500_000, 1_360_000)}
        low, high = bounds[fixture]
        _require(all(low <= length <= high for length in sizes.values()), f"Unexpected {fixture} payload size {sizes}")
        actors = {"ucrt": (actor, ready)}
        if fixture == "small":
            alt_folder = Path(path) / "mimalloc"
            other, startup = _native(exe, ["--c3-threads", str(alt_folder), *map(str, cores)],
                                     dll_dir, "mimalloc", stack, fixture)
            _require(_baseline(startup, alt_folder, mask, known) == sizes, "Allocator changed part publication")
            actors["mimalloc"] = other, startup
        children, process_startups = [], []
        for cpu in cores:
            child, startup = _native(exe, ["--c3-process", str(folder), clock.name, str(cpu)],
                                     dll_dir, "ucrt", stack, fixture)
            _require(startup["windows_affinity_mask"] == 1 << cpu, "Unexpected process lane affinity")
            children.append(child)
            process_startups.append(startup)
        frequency = _check_startups([row for _, row in actors.values()] + process_startups,
                                    dll_dir, historical["occt_dll_sha256"])
        tick = 1000 / frequency
        readers = stack.enter_context(ThreadPoolExecutor(max_workers=8))
        memory = _parent_memory_counter()
        verified_bindings = {}

        def action(arm, order):
            process = arm.startswith("process")
            if process:
                result = _process_run(children, clock, readers, order, cores, sizes, known, memory, tick,
                                      verified_bindings=verified_bindings if arm == "process_hash" else None)
                _require(result["wire_bytes"] == sum(sizes.values()) and all(
                    row["native_receipt"]["build_qpc"] > 0 for row in result["lanes"]), "Incomplete process build proof")
                if arm == "process_full":
                    for row in result["lanes"]:
                        slot, bindings = row["width_mm"], row["native_receipt"]["bindings"]
                        _require(bindings == verified_bindings.setdefault(slot, bindings),
                                 "Byte-identical native geometry produced different oriented bindings")
            else:
                allocator, worker_count, *_ = arm.split("_")
                result = _thread_run(actors[allocator][0], clock, "one" if worker_count == "one" else "threads",
                                     order, cores, tick)
                jobs = result["native_receipt"]["jobs"]
                _require([job["slot"] for job in jobs] == order and all(job["build_qpc"] > 0 for job in jobs),
                         "Incomplete in-process build proof")
            result["publication_tail_share"] = result["publication_tail_ms"] / result["offer_to_publication_ms"]
            result["native_page_faults"] = result.get("summed_native_page_faults", result["allocation"]["page_faults"])
            result["private_commit_delta"] = (sum(row["allocation"]["private_commit_end"] -
                row["allocation"]["private_commit_begin"] for row in result["lanes"]) if process else
                result["allocation"]["private_commit_end"] - result["allocation"]["private_commit_begin"])
            return result

        routes = PUBLICATION_ROUTES + (SCALING_ROUTES if fixture == "small" else ())
        for _ in range(2):
            for arm in routes:
                action(arm, list(WIDTHS))
        samples = _blocks(routes, blocks, action, lambda random: random.sample(WIDTHS, len(WIDTHS)), fixture)
    comparisons = (("ucrt_eight", "process_full"), ("ucrt_eight", "process_hash"), ("process_full", "process_hash"))
    if fixture == "small":
        comparisons += (("ucrt_one", "ucrt_eight"), ("mimalloc_one", "mimalloc_eight"),
                        ("ucrt_one", "mimalloc_one"), ("ucrt_eight", "mimalloc_eight"), ("ucrt_eight", "ucrt_eight_replay"))
    fields = ("offer_to_publication_ms", "exact_ms", "publication_tail_ms", "publication_tail_share", "worker_cycles",
              "native_page_faults", "private_commit_delta")
    summary = _summary(samples, routes, comparisons, fields)
    for before, after in comparisons:
        for field in ("offer_to_publication_ms", "exact_ms"):
            comparison = summary["paired_ratios"][f"{before}_over_{after}"][field]
            comparison["paired_difference_ms"] = _paired_difference(_series(samples, before, field),
                                                                     _series(samples, after, field))
    for route in ("process_full", "process_hash"):
        fields = ("dispatch_handshake_ms", "exact_to_all_encoded_ms", "encoded_to_all_read_ms", "serializations_summed_ms")
        if route == "process_full":
            fields += ("decode_summed_ms", "validation_summed_ms")
        for field in fields:
            summary["arms"][route][field] = _distribution(_series(samples, route, field))
    return {"per_body_bytes": sizes, "geometry": known, "qpc_frequency": frequency,
            "verification": {"timed_bodies": blocks * len(routes) * len(WIDTHS),
                             "timed_transferred_bodies": blocks * 2 * len(WIDTHS),
                             "width_mm": {slot: (slot if fixture == "small" else 1200 + 2 * (slot - 41)) for slot in WIDTHS},
                             "all_brep_bytes_named_members_and_lineage_verified": True},
            "native_ready": {key: startup for key, (_, startup) in actors.items()},
            "native_process_ready": process_startups, "summary": summary, "blocks": samples}


def _synthetic(exe, dll_dir, blocks, cores, mask, historical):
    with Event() as clock, ExitStack() as stack:
        modes = {allocator: _native(exe, ["--c3-allocator", *map(str, cores)], dll_dir, allocator, stack)
                 for allocator in ALLOCATORS}
        startups = [ready for _, ready in modes.values()]
        _require(all(ready["windows_affinity_mask"] == mask for ready in startups), "Wrong memory-control CPU mask")
        frequency = _check_startups(startups, dll_dir, historical["occt_dll_sha256"])
        tick = 1000 / frequency
        arms = tuple(f"{allocator}_{action}_{count}" for allocator in ALLOCATORS for action in MEMORY_CONTROLS
                     for count in WORKERS)
        checksums = {}

        def action(arm, _):
            allocator, command = arm.split("_", 1)
            name, count = command.rsplit("_", 1)
            actor = modes[allocator][0]
            offered = clock.now()
            _send(actor, f"{name} {count}")
            row = _read(actor)
            read = clock.now()
            count = int(count)
            lanes = row["lanes"]
            _require(row["action"] == name and row["workers"] == count and
                     [lane["core"] for lane in lanes] == cores[:count] and
                     all(offered <= row["offer"] <= lane["start"] < lane["end"] <= row["end"] <= read
                         and lane["thread_cycles"] > 0 for lane in lanes), "Incorrect control invocation")
            job = "warm" if name == "warm" else "pages"
            _require(row["checksums"] == checksums.setdefault(job, row["checksums"]), "Memory control changed output")
            _require((row["allocations"], row["virtual_commit_calls"], row["page_touches"]) ==
                     (196_608 if name == "warm" else 0, 8 if name == "commit" else 0, 8192 if name != "warm" else 0),
                     "Memory-control work count changed")
            telemetry = _telemetry(row["memory_before"], row["memory_after"])
            return {"wall_ms": (row["end"] - row["offer"]) * tick, "native_page_faults": telemetry["page_faults"],
                    "worker_cycles": sum(lane["thread_cycles"] for lane in lanes),
                    "private_commit_delta": telemetry["private_commit_end"] - telemetry["private_commit_begin"],
                    "allocation": telemetry, "native_receipt": row}

        for arm in arms:
            action(arm, None)
        samples = _blocks(arms, blocks, action, lambda _: None, "allocator")
    comparisons = tuple((f"{allocator}_{name}_1", f"{allocator}_{name}_8")
                        for allocator in ALLOCATORS for name in MEMORY_CONTROLS)
    comparisons += tuple((f"{allocator}_{before}_{count}", f"{allocator}_{after}_{count}")
                         for allocator in ALLOCATORS for count in WORKERS
                         for before, after in (("commit", "touch"), ("commit", "fault_only"), ("fault_only", "touch")))
    comparisons += tuple((f"ucrt_warm_{count}", f"mimalloc_warm_{count}") for count in WORKERS)
    summary = _summary(samples, arms, comparisons, ("wall_ms", "worker_cycles", "native_page_faults", "private_commit_delta"))
    for arm in arms:
        allocations = _series(samples, arm, "allocation")
        if allocations[0]["mimalloc_os_calls"] is not None:
            summary["arms"][arm]["mimalloc_os_calls"] = {key: _distribution([
                row["mimalloc_os_calls"][key] for row in allocations]) for key in allocations[0]["mimalloc_os_calls"]}
    return {"qpc_frequency": frequency, "native_ready": dict(zip(ALLOCATORS, startups, strict=True)),
            "verification": {"timed_batches": blocks * len(arms), "all_checksums_equal_between_parallel_and_serial": True},
            "summary": summary, "blocks": samples}


def _checkpoint(path, report):
    if path is not None:
        temporary = path.with_suffix(path.suffix + ".writing")
        temporary.write_text(json.dumps(report, indent=2, allow_nan=False) + "\n", encoding="utf-8")
        temporary.replace(path)


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("executable", type=Path)
    parser.add_argument("--dll-dir", type=Path, default=Path(sys.prefix) / "Lib/site-packages/cadquery_ocp_novtk.libs")
    parser.add_argument("--blocks", type=int, default=20)
    parser.add_argument("--only", choices=("allocator", *FIXTURES), action="append")
    parser.add_argument("--checkpoint", type=Path, help="write complete fixture receipts to a separate file as they finish")
    parser.add_argument("--output", type=Path, required=True)
    options = parser.parse_args()
    exe, dll_dir = options.executable.absolute(), options.dll_dir.absolute()
    if options.blocks < 1 or options.output.exists() or not exe.is_file() or not dll_dir.is_dir():
        parser.error("Use a positive block count, existing executable/DLL path and new output")
    if options.checkpoint and (options.checkpoint.exists() or options.checkpoint.absolute() == options.output.absolute()):
        parser.error("Use a separate new file for the optional checkpoint")
    cores, mask = _pin_cores()
    historical = json.loads(BASELINE_ARTIFACT.read_text(encoding="utf-8"))
    _require(historical["protocol"]["widths_mm"] == list(WIDTHS), "Unexpected historical fixture slots")
    report = {"blocks_per_fixture": options.blocks, "seed": SEED, "host": {"platform": platform(),
              "processor": processor(), "logical_cpu_ids": cores}, "native_executable_sha256": _sha(exe),
              "previous_results_sha256": _sha(BASELINE_ARTIFACT), "occt_dll_sha256": historical["occt_dll_sha256"],
              "timing_protocol": {"worker_configuration": "same eight physical cores; one worker uses the first core",
                  "warmup": "two batches per CAD route, one per memory control; none counted",
                  "replicates": "one randomized route order and one shared eight-body order per block",
                  "interval": "5000 resamples of whole paired blocks, percentile 95% confidence limits",
                  "threshold_for_p95": 20},
              "allocator_dlls_sha256": {name: _sha(exe.parent / name) for name in ("mimalloc.dll", "mimalloc-redirect.dll")},
              "sources_sha256": {name: _sha(ROOT / "phase0" / "native_threads" / name) for name in
              ("main.cpp", "publication_probe.hpp", "publication_probe.py", "scale_probe.hpp", "pool_probe.hpp",
               "allocator_probe.hpp", "CMakeLists.txt", "c3_probe.hpp", "c3_probe.py")},
              "publication_endpoints": {
                  "ucrt_threads": "Native exact build plus parent handle validation. Byte proof after timer.",
                  "process_full": "Native exact build, serialized B-reps and bindings, actual pipe, parent decode and all validation.",
                  "process_hash": "Same pipe payload through parent SHA-256. Binding and lineage checked against a fully verified frame after timer."},
              "memory_endpoints": {"warm": "OCCT Standard::Allocate/Free of eight jobs with 24576 calls each and warmed live rings",
                  "touch": "Eight 4 MiB committed and prefaulted regions, same timed per-page writes",
                  "fault_only": "Eight committed regions with first page writes still in the timed interval",
                  "commit": "Eight reserved regions, timed VirtualAlloc(MEM_COMMIT) and same first page writes",
                  "faults_and_commit": "Process totals, not per-thread, measured before/after each batch",
                  "allocation_calls": "Explicit VirtualAlloc calls for controls, mimalloc statistics for intercepted OCCT"},
              "publication": {}}
    selected = options.only or ["allocator", *FIXTURES]
    if "allocator" in selected:
        began = perf_counter()
        report["allocator"] = _synthetic(exe, dll_dir, options.blocks, cores, mask, historical)
        _checkpoint(options.checkpoint, report)
        print(f"Allocator controls verified in {perf_counter() - began:.1f} s", flush=True)
    for fixture in FIXTURES:
        if fixture in selected:
            began = perf_counter()
            report["publication"][fixture] = _publication(exe, dll_dir, fixture, options.blocks, cores, mask, historical)
            _checkpoint(options.checkpoint, report)
            print(f"{fixture} verified in {perf_counter() - began:.1f} s, body byte counts "
                  f"{report['publication'][fixture]['per_body_bytes']}", flush=True)
    with options.output.open("x", encoding="utf-8") as file:
        json.dump(report, file, indent=2, allow_nan=False)
        file.write("\n")


if __name__ == "__main__":
    main()
