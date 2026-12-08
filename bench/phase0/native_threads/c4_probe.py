"""Qualify worker-validated publication, OCCT validity modes and Windows L3 placement."""

from argparse import ArgumentParser
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from hashlib import sha256
import json
from pathlib import Path
from platform import platform, processor
from random import Random
from subprocess import check_output
import sys
from tempfile import TemporaryDirectory
from time import perf_counter_ns

from OCP.BRepCheck import BRepCheck_Analyzer
from OCP.TopAbs import TopAbs_EDGE, TopAbs_FACE, TopAbs_Orientation, TopAbs_SOLID
from OCP.TopExp import TopExp_Explorer

from phase1.features import _shape_index
from .c3_probe import _check_startups, _checkpoint, _native, _paired
from .compare import _pin_cores, _sha
from .publication_probe import (Event, ROOT, WIDTHS, _baseline, _decode, _distribution, _environment, _member_sha,
                                _read, _read_wire, _require, _send)
from .pool_probe import _p95


POLICY = "occt-8.0.1-final-brepcheck-geom-serial-v1"
FIXTURES = ("plate150", "compound")
MODES = ("full", "topological", "per_solid", "parallel")
SEED = 1729
TARGET = 0.25
C3_PATH = ROOT / "phase0" / "native-c3-results.json"
SCALE_PATH = ROOT / "phase0" / "native-scale-results.json"


class ValidationCache:
    def __init__(self, engine, capacity):
        self.engine = engine
        self.capacity = capacity
        self.valid = OrderedDict()

    def prove(self, payload, header, source, expected, *, cached=False):
        pid, generation, request = source
        identities = (header.get("pid"), header.get("generation"), header.get("request"))
        _require(identities == (pid, generation, request), "An invalid publication route or stale request supplied a body")
        body_sha, bindings, witness = expected
        digest = sha256(payload).hexdigest()
        _require(len(payload) == header.get("bytes") and digest == header.get("sha256") == body_sha,
                 "The received bytes and the validated body digest differ")
        _require(header.get("validation_policy") == POLICY and header.get("bindings") == bindings
                 and header.get("witness") == witness, "The validation policy, named members or ancestry differ")
        key = self.engine, POLICY, len(payload), digest
        hit = key in self.valid
        _require(hit if cached else header.get("validated") is True,
                 "A checked worker result or a prior validity result for the exact body is required")
        self.valid[key] = True
        self.valid.move_to_end(key)
        if len(self.valid) > self.capacity:
            self.valid.popitem(last=False)
        return digest, hit


def _historical(fixture):
    expected = {}
    old = fixture["blocks"][0]["arms"]["process_full"]["lanes"]
    known = fixture["geometry"]
    for row in old:
        slot = row["width_mm"]
        hashes = known["geometry_sha256"][str(slot)]
        header = row["native_receipt"]
        _require(row["sha256"] == hashes and header["witness"] == known["baseline_witnesses"][slot - 41],
                 "C3 reference baseline does not corroborate its validated on-wire frames")
        expected[slot] = hashes["body"], header["bindings"], header["witness"]
    return expected


def _rebuild(payload, header, expected_hashes):
    body = _decode(payload)
    _require(not body.IsNull() and TopExp_Explorer(body, TopAbs_SOLID).More(), "Invalid reconstructed OCCT owner")
    shapes = _shape_index(body)
    for name, kind, binding in zip(("face", "edge"), (TopAbs_FACE, TopAbs_EDGE), header["bindings"], strict=True):
        index, orientation = binding
        _require(1 <= index <= shapes.Size(), f"The reconstructed {name} lost its ordinal")
        member = shapes.FindKey(index).Oriented(TopAbs_Orientation(orientation))
        _require(member.ShapeType() == kind and _member_sha(member) == expected_hashes[name],
                 f"The reconstructed {name} has a different identity or orientation")
    return body


def _verify_cache(frame, source, expected, engine):
    header, data, _ = frame
    new = ValidationCache(engine, 1)
    bad = (
        (bytes([data[0] ^ 1]) + data[1:], header, False),
        (data, {**header, "sha256": "0" * 64}, False),
        (data, {**header, "validation_policy": "unchecked"}, False),
        (data, {**header, "pid": header["pid"] + 1}, False),
        (data, {**header, "request": header["request"] - 1}, False),
        (data, {**header, "generation": header["generation"] + 1}, False),
        (data, {**header, "bindings": header["bindings"][::-1]}, False),
        (data, {**header, "witness": {}}, False),
        (data, {**header, "validated": False}, False),
        (data, {**header, "validated": False}, True),
    )
    for payload, trial, cached in bad:
        try:
            new.prove(payload, trial, source, expected, cached=cached)
        except RuntimeError:
            continue
        raise RuntimeError("An invalid payload populated or used the validity cache")
    new.prove(data, header, source, expected)
    _require(new.prove(data, {**header, "validated": False}, source, expected, cached=True)[1],
             "Identical and previously validated bytes did not reuse their result")
    return len(bad)


def _ci_for_series(values):
    if len(values) < 20:
        return None
    random = Random(SEED)
    sampled = sorted(_p95(random.choices(values, k=len(values))) for _ in range(5000))
    return [sampled[125], sampled[4874]]


def _publish(exe, dlls, fixture, blocks, cores, known, kernel, engine):
    predicted = _historical(known)
    sizes = {int(slot): value for slot, value in known["per_body_bytes"].items()}
    generation = 109 if fixture == "plate150" else 110
    with Event() as clock, ExitStack() as stack:
        children, receipts = [], []
        for core in cores:
            worker, start = _native(exe, ["--c4-worker", clock.name, str(core), str(generation)], dlls, "ucrt", stack, fixture)
            _require(start["windows_affinity_mask"] == 1 << core, "The worker moved to a different affinity mask")
            children.append(worker)
            receipts.append(start)
        tick = 1000 / _check_startups(receipts, dlls, kernel)
        readers = stack.enter_context(ThreadPoolExecutor(max_workers=8))
        random = Random(SEED)
        cache = ValidationCache(engine, len(WIDTHS))

        def action(order, request, first=False):
            clock.reset()
            offered = clock.now()
            for worker, slot in zip(children, order, strict=True):
                _send(worker, f"{slot} {request}")
            for worker in children:
                _require(_read(worker)["waiting"], "A worker did not reach the shared barrier")
            pending = [readers.submit(_read_wire, worker, clock, slot, sizes[slot])
                       for worker, slot in zip(children, order, strict=True)]
            released = clock.now()
            clock.release()
            frames = [task.result() for task in pending]
            lanes, checked, cache_hits = [], [], 0
            frame_sources = [(row["pid"], generation, request) for row in receipts]
            for frame, core, source, slot in zip(frames, cores, frame_sources, order, strict=True):
                header, payload, read = frame
                lane, = header["lanes"]
                _require(lane["core"] == core and released <= lane["start"] < lane["end"] <= header["encode_started"]
                         <= header["encoded"] <= header["attested"] <= read, "Native and owner clocks disagree")
                lanes.append(lane)
                digest, hit = cache.prove(payload, header, source, predicted[slot], cached=not first)
                cache_hits += hit
                checked.append({"slot": slot, "sha256": digest, "bytes": len(payload), "read_qpc": read, "receipt": header})
            byte_ready = clock.now()
            shapes = [readers.submit(_rebuild, payload, header, known["geometry"]["geometry_sha256"][str(slot)])
                      for (header, payload, _), slot in zip(frames, order, strict=True)]
            bodies = [result.result() for result in shapes]
            shape_ready = clock.now()
            _require(len(bodies) == len(WIDTHS), "The parent failed to reconstruct every shape")
            attacks = _verify_cache(frames[0], frame_sources[0], predicted[order[0]], engine) if first else 0
            first_lane = min(lane["start"] for lane in lanes)
            last_lane = max(lane["end"] for lane in lanes)
            exact = (last_lane - first_lane) * tick
            byte_tail = (byte_ready - last_lane) * tick
            shape_tail = (shape_ready - last_lane) * tick
            return {"order": order, "request": request, "exact_ms": exact, "byte_publication_ms": (byte_ready - offered) * tick,
                    "shape_publication_ms": (shape_ready - offered) * tick, "byte_tail_ms": byte_tail,
                    "shape_tail_ms": shape_tail, "byte_tail_over_exact": byte_tail / exact,
                    "shape_tail_over_exact": shape_tail / exact, "parent_shape_stage_ms": (shape_ready - byte_ready) * tick,
                    "cache_hits": cache_hits, "rejected_cache_inputs": attacks, "validated_shapes": len(bodies),
                    "wire_bytes": sum(row["bytes"] for row in checked), "frames": checked}

        warmup = action(list(WIDTHS), 0, first=True)
        _require(warmup["cache_hits"] == 0, "An empty validation cache unexpectedly hit")
        action(list(WIDTHS), 1)
        samples = []
        for block in range(1, blocks + 1):
            sample = action(random.sample(WIDTHS, len(WIDTHS)), block + 1)
            _require(sample["cache_hits"] == len(WIDTHS), "The known exact published bytes did not hit their cached validity")
            samples.append(sample)
            if block == 1 or block % 5 == 0:
                print(f"C4 publication {fixture}: {block}/{blocks}", flush=True)
    fields = ("exact_ms", "byte_publication_ms", "shape_publication_ms", "byte_tail_ms", "shape_tail_ms",
              "byte_tail_over_exact", "shape_tail_over_exact", "parent_shape_stage_ms")
    summary = {field: _distribution([row[field] for row in samples]) for field in fields}
    for field in ("byte_tail_over_exact", "shape_tail_over_exact"):
        ratios = [row[field] for row in samples]
        statistics = summary[field]
        statistics.update(p95_ci95=_ci_for_series(ratios), all_blocks_within_target=max(ratios) <= TARGET,
                          passing_blocks=sum(value <= TARGET for value in ratios))
    old_ratios = [row["arms"]["process_full"]["publication_tail_ms"] / row["arms"]["process_full"]["exact_ms"]
                  for row in known["blocks"]]
    return {"target_tail_over_exact": TARGET, "summary": summary, "c3_full_process_tail_over_exact_separate_run":
            _distribution(old_ratios), "native_startups": receipts, "cache_negative_controls": warmup["rejected_cache_inputs"],
            "blocks": samples}


def _validate(body, mode):
    if mode == "per_solid":
        if not BRepCheck_Analyzer(body, False).IsValid():
            return False
        solids = TopExp_Explorer(body, TopAbs_SOLID)
        if not solids.More():
            return False
        while solids.More():
            if not BRepCheck_Analyzer(solids.Current()).IsValid():
                return False
            solids.Next()
        return True
    return BRepCheck_Analyzer(body, mode != "topological", mode == "parallel").IsValid()


def _validation(exe, dlls, known, blocks):
    with TemporaryDirectory(prefix="opus-c4-corpus-") as path:
        directory = Path(path)
        check_output([str(exe), "--c4-corpus", str(directory)], env=_environment(dlls, "threads"))
        corpus, healthy = [], {fixture: [] for fixture in FIXTURES}
        for path in sorted(directory.glob("*.brep")):
            fixture, slot, *damage = path.stem.split("-", 2)
            payload = path.read_bytes()
            digest = sha256(payload).hexdigest()
            body = _decode(payload)
            _require(not body.IsNull(), "The controlled native mutation could not be decoded")
            decisions = {mode: _validate(body, mode) for mode in MODES}
            expected = known[fixture]["geometry"]["geometry_sha256"][slot]["body"]
            if damage:
                _require(digest != expected and not decisions["full"], f"The native mutation did not break full validity: {path.stem}")
            else:
                _require(digest == expected and all(decisions.values()), "A validity mode rejected the known healthy fixture")
                healthy[fixture].append((slot, body))
            corpus.append({"fixture": fixture, "slot": int(slot), "damage": damage[0] if damage else None,
                           "bytes": len(payload), "sha256": digest, "accepted": decisions})
        damaged = [row for row in corpus if row["damage"]]
        _require(len(damaged) >= 30 and len({row["sha256"] for row in damaged}) == len(damaged),
                 "Expected 30 or more distinct deliberately damaged B-reps")
        summary, rows = {}, {}
        random = Random(SEED)
        for fixture in FIXTURES:
            rows[fixture] = []
            for block in range(1, blocks + 1):
                slot, body = healthy[fixture][(block - 1) % len(healthy[fixture])]
                arms = {}
                for mode in random.sample(MODES, len(MODES)):
                    before = perf_counter_ns()
                    valid = _validate(body, mode)
                    elapsed = perf_counter_ns() - before
                    _require(valid, f"Validity changed between repetitions for {fixture} {slot} {mode}")
                    arms[mode] = elapsed / 1e6
                rows[fixture].append({"block": block, "slot": slot, "order": list(arms), "wall_ms": arms})
                if block == 1 or block % 5 == 0:
                    print(f"C4 validation {fixture}: {block}/{blocks}", flush=True)
            values = {mode: [row["wall_ms"][mode] for row in rows[fixture]] for mode in MODES}
            summary[fixture] = {"time_ms": {mode: _distribution(samples) for mode, samples in values.items()},
                                "full_over_mode": {mode: _paired(values["full"], values[mode]) for mode in MODES[1:]}}
    return {"damaged_total": len(damaged), "missed_damages": {mode: sum(row["accepted"][mode] for row in damaged)
            for mode in MODES}, "corpus": corpus, "summary": summary, "blocks": rows}


def _topology(exe, dlls, cores, mask, scale, blocks):
    caches = json.loads(check_output([str(exe), "--c4-l3"], env=_environment(dlls, "threads")))
    clusters = sorted(tuple(cpu for cpu in cores if row["mask"] & (1 << cpu)) for row in caches if row["group"] == 0)
    eligible = [cluster for cluster in clusters if len(cluster) >= 4]
    spread = len(eligible) >= 2
    modes = ("four_one_l3", "four_two_plus_two", "seven", "eight") if spread else ("seven", "eight")
    with TemporaryDirectory(prefix="opus-c4-cores-") as path, Event() as clock, ExitStack() as stack:
        actor, ready = _native(exe, ["--c4-topology", path], dlls, "ucrt", stack)
        _check_startups([ready], dlls, scale["occt_dll_sha256"])
        _baseline(ready, Path(path), mask, scale)
        tick = 1000 / ready["qpc_frequency"]

        def campaign(order, cpu_order):
            offered = clock.now()
            _send(actor, " ".join(map(str, [len(cpu_order), *cpu_order, *order])))
            row = _read(actor)
            end = clock.now()
            lanes = row["lanes"]
            _require([lane["core"] for lane in lanes] == list(cpu_order) and row["verified_bodies"] == len(order)
                     and all(offered <= row["offer"] <= lane["start"] < lane["end"] <= row["completed"] <= end
                             and lane["thread_cycles"] > 0 for lane in lanes), "CPU-placement receipt was invalid")
            return {"wall_ms": (row["completed"] - row["offer"]) * tick,
                    "worker_cycles": sum(lane["thread_cycles"] for lane in lanes), "native_receipt": row}

        random = Random(SEED)
        samples = []
        for block in range(blocks + 1):
            order = list(WIDTHS) * 7
            random.shuffle(order)
            selected = {"seven": [cpu for i, cpu in enumerate(cores) if i != block % len(cores)], "eight": cores}
            if spread:
                selected["four_one_l3"] = eligible[block % len(eligible)][:4]
                offset = 2 * ((block // len(eligible)) % 2)
                selected["four_two_plus_two"] = eligible[0][offset:offset + 2] + eligible[1][offset:offset + 2]
            arms = {mode: campaign(order, selected[mode]) for mode in random.sample(modes, len(modes))}
            if block:
                samples.append({"block": block, "job_order": order, "order": list(arms), "affinity": selected, "arms": arms})
                if block == 1 or block % 5 == 0:
                    print(f"C4 fixed-work topology: {block}/{blocks}", flush=True)
    series = {mode: [row["arms"][mode]["wall_ms"] for row in samples] for mode in modes}
    summary = {mode: _distribution(series[mode]) for mode in modes}
    for mode in modes:
        summary[mode]["slower_than_twice_own_p50"] = sum(value > 2 * summary[mode]["p50"] for value in series[mode])
    comparisons = {"seven_over_eight": _paired(series["seven"], series["eight"])}
    if spread:
        comparisons["one_l3_over_two_plus_two"] = _paired(series["four_one_l3"], series["four_two_plus_two"])
    return {"l3_cache_records": caches, "physical_cores_by_l3": clusters, "l3_comparison_possible": spread,
            "jobs_per_batch": 56, "summary": summary, "paired": comparisons, "blocks": samples}


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("executable", type=Path)
    parser.add_argument("--dll-dir", type=Path, default=Path(sys.prefix) / "Lib/site-packages/cadquery_ocp_novtk.libs")
    parser.add_argument("--blocks", type=int, default=20)
    parser.add_argument("--only", choices=("topology", "validation", *FIXTURES), action="append")
    parser.add_argument("--checkpoint", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    options = parser.parse_args()
    exe, dlls = options.executable.absolute(), options.dll_dir.absolute()
    if (options.blocks < 1 or not exe.is_file() or not dlls.is_dir() or options.output.exists()
            or options.checkpoint and (options.checkpoint.exists() or options.checkpoint.absolute() == options.output.absolute())):
        parser.error("Use a positive block count, valid binaries and distinct new result paths")
    c3 = json.loads(C3_PATH.read_text(encoding="utf-8"))
    scale = json.loads(SCALE_PATH.read_text(encoding="utf-8"))
    kernel = c3["occt_dll_sha256"]
    engine = _sha(exe), tuple(sorted(kernel.items()))
    cores, mask = _pin_cores()
    known = c3["publication"]
    scopes = options.only or ["topology", "validation", *FIXTURES]
    report = {"host": {"platform": platform(), "processor": processor(), "physical_core_logical_ids": cores},
              "blocks_per_scope": options.blocks, "seed": SEED, "validation_policy": POLICY,
              "executable_sha256": engine[0], "occt_dll_sha256": kernel, "c3_artifact_sha256": _sha(C3_PATH),
              "sources_sha256": {name: _sha(ROOT / "phase0" / "native_threads" / name) for name in (
                  "c4_probe.py", "c4_probe.hpp", "c3_probe.hpp", "main.cpp", "CMakeLists.txt", "publication_probe.hpp",
                  "publication_probe.py", "scale_probe.hpp")}, "publication": {}}
    if "topology" in scopes:
        report["topology"] = _topology(exe, dlls, cores, mask, scale, options.blocks)
        _checkpoint(options.checkpoint, report)
    if "validation" in scopes:
        report["validation"] = _validation(exe, dlls, known, options.blocks)
        _checkpoint(options.checkpoint, report)
    for fixture in FIXTURES:
        if fixture in scopes:
            report["publication"][fixture] = _publish(exe, dlls, fixture, options.blocks, cores, known[fixture], kernel, engine)
            _checkpoint(options.checkpoint, report)
    with options.output.open("x", encoding="utf-8") as file:
        json.dump(report, file, indent=2, allow_nan=False)
        file.write("\n")


if __name__ == "__main__":
    main()
