"""Measure exclusive L3 arena groups and real consumer-ready B-rep handoff."""

from argparse import ArgumentParser
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from hashlib import sha256
import json
from pathlib import Path
from random import Random
from subprocess import check_output
import sys
from tempfile import TemporaryDirectory
from time import perf_counter_ns

from .c3_probe import _check_startups, _checkpoint, _paired, _paired_difference
from .c4_probe import C3_PATH, FIXTURES, POLICY, _ci_for_series, _historical, _rebuild
from .compare import _pin_cores, _sha
from .publication_probe import (BASELINE_ARTIFACT, Event, ROOT, WIDTHS, _baseline, _distribution,
                                _environment, _read, _read_wire, _require, _send, _worker)


CRITERIA = ROOT / "audit" / "criteria" / "ronde-a8-e6.json"
SCOPES = ("arena", "endpoint", "cache", "severity")


def _actor(stack, exe, dlls, arguments, *, fixture=None, arena=False):
    env = _environment(dlls, "threads")
    if arena:
        env["MIMALLOC_DISABLE_REDIRECT"] = "0"
    if fixture:
        env["OPUS_C3_FIXTURE"] = fixture
    process = stack.enter_context(_worker(exe, arguments, env))
    receipt = _read(process)
    _require(receipt["allocator"]["redirected"] is arena and
             receipt["allocator"]["occt_allocation_in_mimalloc_heap"] is arena, "Unexpected OCCT allocator")
    return process, receipt


def _arena(exe, dlls, cores, mask, old, criteria, blocks, seed):
    caches = json.loads(check_output([str(exe), "--c4-l3"], env=_environment(dlls, "threads")))
    groups = sorted([cpu for cpu in cores if cache["mask"] & (1 << cpu)] for cache in caches if cache["group"] == 0)
    _require(len(groups) == 2 and all(len(group) == 4 for group in groups) and sorted(sum(groups, [])) == cores,
             "C5 arena comparison requires two independent eligible four-core L3 groups")
    placement = sum(groups, [])
    with TemporaryDirectory(prefix="opus-c5-arena-") as temp, ExitStack() as stack:
        actors = {}
        for mode in ("one", "split"):
            path = Path(temp) / mode
            worker, ready = _actor(stack, exe, dlls, ["--c5-arena", str(path), mode, *map(str, placement)], arena=True)
            _baseline(ready, path, mask, old)
            reservation = _read(worker)["arenas"]
            _require(len(reservation) == (1 if mode == "one" else 2), "Worker group has the wrong number of exclusive arenas")
            actors[mode] = worker, ready, reservation
        tick = 1000 / _check_startups([value[1] for value in actors.values()], dlls, old["occt_dll_sha256"])
        _require(sum(row["bytes"] for row in actors["one"][2]) == sum(row["bytes"] for row in actors["split"][2]),
                 "Arena groups did not receive the same combined reservation")

        def action(mode, order):
            worker, _, arenas = actors["split" if mode == "split" else "one"]
            _send(worker, " ".join(map(str, order)))
            row = _read(worker)
            lanes = row["lanes"]
            expected = [entry["id"] for entry in arenas for _ in range(8 // len(arenas))]
            _require([lane["core"] for lane in lanes] == placement and [lane["arena"] for lane in lanes] == expected
                     and row["verified_bodies"] == len(order) and all(row["start"] <= lane["start"] < lane["end"] <= row["end"]
                                                                    for lane in lanes), "An arena batch lost affinity or identity")
            return {"wall_ms": (row["end"] - row["start"]) * tick, "cycles_per_model": sum(lane["cycles"] for lane in lanes)
                    / len(order), "receipt": row}

        jobs = criteria["jobs"]
        _require(jobs % len(WIDTHS) == 0, "Matched fixture occurrences require a whole body multiple")
        arms = ("one_a", "split", "one_b")
        random = Random(seed)
        rows = []
        for block in range(blocks + 1):
            order = list(WIDTHS) * (jobs // len(WIDTHS))
            random.shuffle(order)
            start = perf_counter_ns()
            samples = {mode: action(mode, order) for mode in random.sample(arms, len(arms))}
            if block:
                rows.append({"block": block, "start_ns": start, "end_ns": perf_counter_ns(), "slots": order, "arms": samples})
        receipts = {mode: {"startup": ready, "arenas": arenas} for mode, (_, ready, arenas) in actors.items()}
    return {"l3_cache_records": caches, "physical_cores_by_group": groups, "native": receipts, "blocks": rows}


class Pipeline:
    def __init__(self, stack, exe, dlls, cores, fixture, known, kernel, engine, *, cache=False):
        self.known = known
        self.expected = _historical(known)
        self.clock = stack.enter_context(Event())
        self.readers = stack.enter_context(ThreadPoolExecutor(max_workers=8))
        self.fixture = fixture
        self.cache = cache
        self.request = 0
        self.generation = 508 if cache else 507
        self.producers, self.consumers, self.identities = [], [], []
        maker = "--c5-cache-producer" if cache else "--c4-worker"
        for core in cores:
            runtime = [self.clock.name, str(core), str(self.generation)]
            producer = _actor(stack, exe, dlls, [maker, *runtime], fixture=fixture)
            if cache:
                identity = _read(producer[0])
                _require(identity["executable"] == engine and identity["kernel"] == kernel and
                         identity["changed_executable_miss"] and identity["changed_library_miss"],
                         "Loaded engine digests or cache namespace miss controls disagree")
                self.identities.append(identity)
            consumer = _actor(stack, exe, dlls, ["--c5-consumer", str(core)])
            _require(all(actor[1]["windows_affinity_mask"] == 1 << core for actor in (producer, consumer)),
                     "A pipeline actor lost its pinned CPU")
            self.producers.append(producer)
            self.consumers.append(consumer)
        receipts = [row for _, row in self.producers + self.consumers]
        self.tick = 1000 / _check_startups(receipts, dlls, kernel)
        self.cores = cores

    def _relay(self, index, slot, request):
        producer, origin = self.producers[index]
        successor, destination = self.consumers[index]
        size = self.known["per_body_bytes"][str(slot)]
        target = self.known["geometry"]["geometry_sha256"][str(slot)]
        expected, bindings, witness = self.expected[slot]
        header, payload, received = _read_wire(producer, self.clock, slot, size)
        lane, = header["lanes"]
        _require((header["pid"], header["generation"], header["request"], lane["core"]) ==
                 (origin["pid"], self.generation, request, self.cores[index]) and
                 header["validation_policy"] == POLICY and header["validated"] and header["bindings"] == bindings
                 and header["witness"] == witness and sha256(payload).hexdigest() == header["sha256"] == expected,
                 "The producer's exact bytes, identity or named references were different")
        measurement = witness["measurement"]
        command = [request, slot, len(payload), expected, measurement["solids"], measurement["volume"],
                   *bindings[0], target["face"], *bindings[1], target["edge"]]
        successor.stdin.write((" ".join(map(str, command)) + "\n").encode("ascii"))
        successor.stdin.write(payload)
        successor.stdin.flush()
        row = _read(successor)
        _require((row["request"], row["slot"], row["digest"], row["solids"]) ==
                 (request, slot, expected, measurement["solids"]) and
                 lane["start"] < lane["end"] <= header["attested"] <= received <= row["received"] <= row["decoded"]
                 <= row["operation_start"] < row["operation_done"], "Consumer did not consume the exact available B-rep")
        return {"slot": slot, "producer": header, "received_by_relay_qpc": received, "consumer_pid": destination["pid"],
                "consumer": row}, payload

    def run(self, order, *, hits=None, owner=False):
        self.request += 1
        request = self.request
        self.clock.reset()
        offered = self.clock.now()
        for (actor, _), slot in zip(self.producers, order, strict=True):
            suffix = f" {int(slot not in hits)}" if hits is not None else ""
            _send(actor, f"{slot} {request}{suffix}")
        for actor, _ in self.producers:
            _require(_read(actor)["waiting"], "Missing pipeline barrier receipt")
        pending = [self.readers.submit(self._relay, index, slot, request) for index, slot in enumerate(order)]
        self.clock.release()
        output = [row.result() for row in pending]
        rows = [row for row, _ in output]
        observed_hits = [row["slot"] for row in rows if row["producer"].get("cache_hit")]
        if hits is not None:
            _require(set(observed_hits) == hits and all(row["producer"]["cache_hit"] == (row["producer"]["validation_qpc"] == 0)
                                                       for row in rows), "Digest-cache hit population changed")
        earliest = min(row["producer"]["lanes"][0]["start"] for row in rows)
        last_exact = max(row["producer"]["lanes"][0]["end"] for row in rows)
        last_begin = max(row["consumer"]["operation_start"] for row in rows)
        last_done = max(row["consumer"]["operation_done"] for row in rows)
        exact = (last_exact - earliest) * self.tick
        tail = (last_begin - last_exact) * self.tick
        result = {"exact_ms": exact, "tail_ms": tail, "tail_over_exact": tail / exact,
                  "offer_to_consumer_start_ms": (last_begin - offered) * self.tick,
                  "offer_to_consumer_finish_ms": (last_done - offered) * self.tick,
                  "hits": observed_hits, "frames": rows}
        if owner:
            # An independently requested owner reconstruction after native consumers completed.
            before = self.clock.now()
            futures = [self.readers.submit(_rebuild, payload, row["producer"],
                                          self.known["geometry"]["geometry_sha256"][str(row["slot"])])
                       for row, payload in output]
            _require(all(not future.result().IsNull() for future in futures), "The requested owner shape was not reconstructed")
            result["owner_request_ms"] = (self.clock.now() - before) * self.tick
        return result


def _endpoint(exe, dlls, cores, fixture, known, kernel, engine, blocks, seed):
    with ExitStack() as stack:
        pipeline = Pipeline(stack, exe, dlls, cores, fixture, known, kernel, engine)
        pipeline.run(list(WIDTHS), owner=True)
        random = Random(seed)
        rows = []
        for block in range(1, blocks + 1):
            order = random.sample(WIDTHS, len(WIDTHS))
            start = perf_counter_ns()
            names = ("sample", "aa_sample") if block % 2 else ("aa_sample", "sample")
            samples = {name: pipeline.run(order, owner=True) for name in names}
            rows.append({"block": block, "start_ns": start, "end_ns": perf_counter_ns(), "slots": order,
                         "order": list(names), **samples})
            if block == 1 or block % 5 == 0:
                print(f"C5 {fixture} consumer ready: {block}/{blocks}", flush=True)
        return {"blocks": rows, "native_producer_startups": [row for _, row in pipeline.producers],
                "native_consumer_startups": [row for _, row in pipeline.consumers]}


def _cache(exe, dlls, cores, fixture, known, kernel, engine, blocks, ratios, seed):
    with ExitStack() as stack:
        pipeline = Pipeline(stack, exe, dlls, cores, fixture, known, kernel, engine, cache=True)
        slots = list(WIDTHS)
        for shift in range(len(slots)):
            pipeline.run(slots[shift:] + slots[:shift], hits=set())
        random = Random(seed)
        arms = ("aa_zero", *map(str, ratios))
        rows = []
        for block in range(1, blocks + 1):
            order = random.sample(WIDTHS, len(WIDTHS))
            hits = random.sample(WIDTHS, len(WIDTHS))
            start = perf_counter_ns()
            samples = {arm: pipeline.run(order, hits=set(hits[:int(arm) * len(WIDTHS) // 100]) if arm != "aa_zero" else set())
                       for arm in random.sample(arms, len(arms))}
            rows.append({"block": block, "start_ns": start, "end_ns": perf_counter_ns(), "slots": order, "arms": samples})
            if block == 1 or block % 5 == 0:
                print(f"C5 {fixture} cache hit ratios: {block}/{blocks}", flush=True)
        return {"fixture": fixture, "blocks": rows, "validated_engine_namespaces": pipeline.identities}


def _severity(exe, dlls, known, ratios):
    rows = json.loads(check_output([str(exe), "--c5-severity"], env=_environment(dlls, "threads")))
    summaries = {}
    for fixture in FIXTURES:
        selected = [row for row in rows if row["fixture"] == fixture]
        base = known[fixture]["geometry"]["geometry_sha256"]["41"]["body"]
        _require(len(selected) == 12 and len({row["sha256"] for row in selected}) == 12 and
                 all(row["original_sha256"] == base for row in selected) and set(ratios) <=
                 {row["requested_factor"] for row in selected}, "Severity ladder omitted or collapsed a native control")
        summaries[fixture] = {mode: next((row["requested_factor"] for row in selected if not row["valid"][mode]), None)
                              for mode in selected[0]["valid"]}
    return {"rows": rows, "first_detected_factor": summaries,
            "keep_geometry_controls_enabled": True}


def _arena_summary(rows, criteria):
    result = {arm: {field: _distribution([row["arms"][arm][field] for row in rows])
                    for field in ("wall_ms", "cycles_per_model")} for arm in rows[0]["arms"]}
    walls = {arm: [row["arms"][arm]["wall_ms"] for row in rows] for arm in result}
    for arm, modes in result.items():
        modes["above_twice_p50"] = sum(value > 2 * modes["wall_ms"]["p50"] for value in walls[arm])
    candidate = _paired(walls["split"], walls["one_a"])
    rate = candidate["p50"]
    minimum = criteria["min_paired_blocks"]
    passes = len(rows) >= minimum and rate["ratio_of_p50"] <= 1 - criteria["min_p50_improvement_percent"] / 100 and (
        rate["bootstrap_95_percent"][1] < criteria["max_ratio_ci95_upper_exclusive"] and
        candidate["p95"]["ratio"] <= 1 + criteria["max_p95_regression_percent"] / 100)
    return {"arms": result, "split_over_one_a": candidate, "aa_one_b_over_one_a": _paired(walls["one_b"], walls["one_a"]),
            "use_split_by_measured_criteria": passes}


def _endpoint_summary(rows, criteria):
    fields = ("exact_ms", "tail_ms", "tail_over_exact", "offer_to_consumer_start_ms", "offer_to_consumer_finish_ms", "owner_request_ms")
    result = {field: _distribution([row["sample"][field] for row in rows]) for field in fields}
    ratios = [row["sample"]["tail_over_exact"] for row in rows]
    limit = criteria["max_compound_ready_window_percent_each_block"] / 100
    repeated = [row["aa_sample"]["tail_over_exact"] for row in rows]
    result.update(p95_tail_ratio_ci95=_ci_for_series(ratios), within_target_blocks=sum(value <= limit for value in ratios),
                  all_blocks_within_target=len(rows) >= criteria["min_paired_blocks"] and max(ratios) <= limit,
                  aa_tail_over_exact=_distribution(repeated), aa_p95_tail_ratio_ci95=_ci_for_series(repeated),
                  aa_within_target_blocks=sum(value <= limit for value in repeated),
                  both_repeats_within_target_blocks=sum(max(first, second) <= limit
                                                        for first, second in zip(ratios, repeated, strict=True)),
                  aa_repeat_over_primary={field: _paired([row["aa_sample"][field] for row in rows],
                                                        [row["sample"][field] for row in rows]) for field in fields})
    return result


def _cache_summary(rows, _):
    fields = ("offer_to_consumer_start_ms", "offer_to_consumer_finish_ms")
    series = {arm: {field: [row["arms"][arm][field] for row in rows] for field in fields} for arm in rows[0]["arms"]}
    result = {arm: {field: _distribution(values) for field, values in times.items()} for arm, times in series.items()}
    controls = {field: _paired(series["0"][field], series["aa_zero"][field]) for field in fields}
    comparison = {}
    for arm, times in series.items():
        if arm in ("0", "aa_zero"):
            continue
        hits = int(arm) * len(WIDTHS) // 100
        comparison[arm] = {field: {"zero_over_arm": _paired(series["0"][field], values),
                                    "paired_ms_saved_per_hit": _paired_difference([x / hits for x in series["0"][field]],
                                                                                 [x / hits for x in values])}
                           for field, values in times.items()}
    return {"arms": result, "cache_hit_ratios": comparison, "aa_zero_over_zero": controls}


def postprocess(report, late_events, limit_ns):
    """Produce both full and canary-clean cohorts without changing acceptance thresholds."""
    criteria = report["criteria"]
    scopes = [(report[name], method) for name, method in (("arena", _arena_summary), ("cache", _cache_summary)) if name in report]
    scopes.extend((section, _endpoint_summary) for section in report.get("endpoint", {}).values())
    for scope, summarize in scopes:
        rows = scope["blocks"]
        excluded = [row["block"] for row in rows if any(expected <= row["end_ns"] and actual >= row["start_ns"]
                     and actual - expected > limit_ns for expected, actual in late_events)]
        clean = [row for row in rows if row["block"] not in excluded]
        scope["summary_all"] = summarize(rows, criteria)
        scope["summary_canary_clean"] = summarize(clean, criteria) if clean else None
        scope["canary_late_block_ids"] = excluded
        scope["canary_clean_blocks"] = len(clean)
    return report


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("executable", type=Path)
    parser.add_argument("--dll-dir", type=Path, default=Path(sys.prefix) / "Lib/site-packages/cadquery_ocp_novtk.libs")
    parser.add_argument("--cache-fixture", choices=FIXTURES, default="compound")
    parser.add_argument("--blocks", type=int, default=20)
    parser.add_argument("--only", choices=SCOPES, action="append")
    parser.add_argument("--checkpoint", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    exe, dlls = args.executable.absolute(), args.dll_dir.absolute()
    if (args.blocks < 1 or not exe.is_file() or not dlls.is_dir() or args.output.exists()
            or args.checkpoint and (args.checkpoint.exists() or args.checkpoint.absolute() == args.output.absolute())):
        parser.error("Choose the pinned mimalloc executable, a positive block count and distinct new outputs")
    specification = json.loads(CRITERIA.read_text(encoding="utf-8"))
    criteria = specification["c5"]
    seed = specification["protocol"]["seed"]
    cores, mask = _pin_cores()
    _require(15 not in cores, "The formal canary needs unused logical CPU 15")
    c3 = json.loads(C3_PATH.read_text(encoding="utf-8"))
    known, kernel = c3["publication"], c3["occt_dll_sha256"]
    engine = _sha(exe)
    report = {"criteria": criteria, "criteria_sha256": _sha(CRITERIA), "seed": seed, "paired_blocks": args.blocks,
              "native_executable_sha256": engine, "kernel_sha256": kernel, "c3_results_sha256": _sha(C3_PATH),
              "mimalloc_sha256": {name: _sha(exe.parent / name) for name in ("mimalloc.dll", "mimalloc-redirect.dll")},
              "physical_cores": cores}
    chosen = args.only or SCOPES
    if "arena" in chosen:
        scale = json.loads(BASELINE_ARTIFACT.read_text(encoding="utf-8"))
        report["arena"] = _arena(exe, dlls, cores, mask, scale, criteria, args.blocks, seed)
        _checkpoint(args.checkpoint, report)
    if "severity" in chosen:
        report["severity"] = _severity(exe, dlls, known, criteria["validation_deviation_tolerance_ratios"])
        _checkpoint(args.checkpoint, report)
    if "endpoint" in chosen:
        report["endpoint"] = {}
        for fixture in FIXTURES:
            report["endpoint"][fixture] = _endpoint(exe, dlls, cores, fixture, known[fixture], kernel, engine, args.blocks, seed)
            _checkpoint(args.checkpoint, report)
    if "cache" in chosen:
        fixture = args.cache_fixture
        report["cache"] = _cache(exe, dlls, cores, fixture, known[fixture], kernel, engine, args.blocks,
                                 criteria["validation_cache_hit_percentages"], seed)
        _checkpoint(args.checkpoint, report)
    postprocess(report, (), specification["protocol"]["canary_late_above_ns"])
    with args.output.open("x", encoding="utf-8") as file:
        json.dump(report, file, indent=2, allow_nan=False)
        file.write("\n")


if __name__ == "__main__":
    main()
