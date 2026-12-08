"""Pair actual native B-rep publication and allocator controls on eight pinned cores."""

from argparse import ArgumentParser
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
import ctypes
from ctypes import wintypes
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

from OCP.BRep import BRep_Builder
from OCP.BRepCheck import BRepCheck_Analyzer
from OCP.BRepTools import BRepTools
from OCP.TopAbs import TopAbs_EDGE, TopAbs_FACE, TopAbs_Orientation, TopAbs_SOLID
from OCP.TopExp import TopExp_Explorer
from OCP.TopoDS import TopoDS_Shape

from phase1.features import _shape_index
from .compare import _pin_cores, _python_module_path, _sha
from .pool_probe import _paired_ratio, _p95
from .scale_probe import Event, WIDTHS


ROOT = Path(__file__).resolve().parents[2]
LOOPS = 3_000_000
ARENA_MIB = 128
THREAD_ARMS = {"one": "one", "fresh_threads": "fresh", "threads": "persistent",
               "default_mimalloc": "persistent", "eager_mimalloc": "persistent",
               "reserved_eager_mimalloc": "persistent"}
ALLOCATOR_ARMS = ("default_mimalloc", "eager_mimalloc", "reserved_eager_mimalloc")
ARMS = (*THREAD_ARMS, "processes", "arithmetic_one", "arithmetic_eight")
BASELINE_ARTIFACT = ROOT / "phase0" / "native-scale-results.json"


def _require(condition, detail):
    if not condition:
        raise RuntimeError(detail)


@contextmanager
def _worker(executable, arguments, env):
    worker = Popen([str(executable), *arguments], stdin=PIPE, stdout=PIPE, env=env)
    try:
        yield worker
        _send(worker, "stop")
        _require(worker.wait(timeout=10) == 0, "A native publisher returned an error")
    finally:
        if worker.poll() is None:
            worker.kill()
            worker.wait()
        worker.stdin.close()
        worker.stdout.close()


def _send(worker, command):
    worker.stdin.write(command.encode("ascii") + b"\n")
    worker.stdin.flush()


def _read(worker):
    line = worker.stdout.readline()
    _require(bool(line), f"Native publisher ended before producing a receipt ({worker.poll()})")
    return json.loads(line)


def _environment(dll_dir, mode):
    env = {key: value for key, value in os.environ.items()
           if not key.upper().startswith("MIMALLOC_") and key != "OPUS_PROBE_COMMITTED_ARENA_MIB"}
    env["PATH"] = str(dll_dir) + os.pathsep + os.environ["PATH"]
    enabled = mode in ALLOCATOR_ARMS
    env["MIMALLOC_DISABLE_REDIRECT"] = "0" if enabled else "1"
    if enabled:
        env["MIMALLOC_ARENA_RESERVE"] = f"{ARENA_MIB}M"
        env["MIMALLOC_ARENA_EAGER_COMMIT"] = "2" if mode == "default_mimalloc" else "1"
    if mode == "reserved_eager_mimalloc":
        env["OPUS_PROBE_COMMITTED_ARENA_MIB"] = str(ARENA_MIB)
    return env


def _baseline(receipt, directory, mask, known):
    _require(receipt["windows_affinity_mask"] == mask, "Wrong OS mask during publication")
    _require(receipt["witnesses"] == known["baseline_witnesses"], "Native publication changed the known serial witnesses")
    sizes = {}
    for width in WIDTHS:
        members = {}
        for key, suffix in (("body", ""), ("face", "-face"), ("edge", "-edge")):
            path = directory / f"{width}{suffix}.brep"
            members[key] = _sha(path)
            if key == "body":
                sizes[width] = path.stat().st_size
        _require(members == known["geometry_sha256"][str(width)], f"Native publication changed the {width} mm fixture")
    return sizes


def _verify_allocator(receipt, mode):
    evidence = receipt["allocator"]
    redirect = mode in ALLOCATOR_ARMS
    _require((evidence["redirected"], evidence["occt_allocation_in_mimalloc_heap"]) == (redirect, redirect),
             f"Allocator did not control actual OCCT allocation for {mode}")
    commit = ARENA_MIB * 1024**2
    if redirect:
        _require(receipt["arena_eager_commit"] == (2 if mode == "default_mimalloc" else 1)
                 and receipt["arena_reservation_bytes"] == commit, f"Wrong mimalloc arena settings for {mode}")
    reserved = receipt["verified_reserved_and_committed_bytes"]
    _require(reserved == (commit if mode == "reserved_eager_mimalloc" else 0), "OS arena proof did not match the arm")


class _MemoryCounters(ctypes.Structure):
    _fields_ = [("cb", wintypes.DWORD), ("faults", wintypes.DWORD)] + [
        (name, ctypes.c_size_t) for name in ("peak_ws", "ws", "peak_pool_paged", "pool_paged", "peak_pool_nonpaged",
                                          "pool_nonpaged", "usage", "peak_usage", "private")]


def _parent_memory_counter():
    windows = ctypes.WinDLL("kernel32", use_last_error=True)
    function = windows.K32GetProcessMemoryInfo
    function.argtypes, function.restype = (
        wintypes.HANDLE, ctypes.POINTER(_MemoryCounters), wintypes.DWORD), wintypes.BOOL
    windows.GetCurrentProcess.restype = wintypes.HANDLE
    process = windows.GetCurrentProcess()

    def capture():
        info = _MemoryCounters(cb=ctypes.sizeof(_MemoryCounters))
        if not function(process, ctypes.byref(info), info.cb):
            raise ctypes.WinError(ctypes.get_last_error())
        return {"page_faults": info.faults, "working_set": info.ws, "private_commit": info.private}

    return capture


def _read_wire(worker, clock, width, size):
    header = _read(worker)
    _require((header["width"], header["bytes"]) == (width, size), f"Unexpected wire frame at {width} mm")
    payload = worker.stdout.read(size)
    got_bytes = clock.now()
    _require(len(payload) == size, f"Truncated wire frame at {width} mm")
    return header, payload, got_bytes


def _decode(payload):
    body = TopoDS_Shape()
    BRepTools.Read_s(body, BytesIO(payload), BRep_Builder())
    return body


def _member_sha(member):
    stream = BytesIO()
    BRepTools.Write_s(member, stream)
    return sha256(stream.getbuffer()).hexdigest()


def _validate(body, header, payload, expected_hashes, expected_witness):
    body_hash = sha256(payload).hexdigest()
    _require(body_hash == expected_hashes["body"] and header["witness"] == expected_witness
             and not body.IsNull() and TopExp_Explorer(body, TopAbs_SOLID).More() and BRepCheck_Analyzer(body).IsValid(),
             f"Transmitted B-rep, history or decoded solid differs at {header['width']} mm")
    topology = _shape_index(body)
    digests = {"body": body_hash}
    for key, kind, binding in zip(("face", "edge"), (TopAbs_FACE, TopAbs_EDGE), header["bindings"], strict=True):
        index, orientation = binding
        _require(1 <= index <= topology.Size(), f"Invalid {key} ordinal for the decoded body")
        member = topology.FindKey(index).Oriented(TopAbs_Orientation(orientation))
        digest = _member_sha(member)
        _require(member.ShapeType() == kind and digest == expected_hashes[key],
                 f"The decoded {key} was not the selected native member")
        digests[key] = digest
    return digests


def _telemetry(before, after):
    source, target = before.get("mimalloc_os_calls"), after.get("mimalloc_os_calls")
    return {"page_faults": (after["page_faults"] - before["page_faults"]) & 0xFFFFFFFF,
            "private_commit_begin": before["private_commit"], "private_commit_end": after["private_commit"],
            "working_set_begin": before["working_set"], "working_set_end": after["working_set"],
            "mimalloc_os_calls": {key: target[key] - value for key, value in source.items()}
            if source is not None and target is not None else None}


def _thread_run(driver, clock, mode, order, cores, tick):
    arithmetic = mode.startswith("arithmetic_")
    if arithmetic:
        width = "1" if mode == "arithmetic_one" else "8"
        command = f"control{width} {LOOPS}"
    else:
        command = THREAD_ARMS[mode]
    on_offer = clock.now()
    _send(driver, command + " " + " ".join(map(str, order)))
    output = _read(driver)
    on_receipt = clock.now()
    lanes = output["lanes"]
    selected = cores[:1] if mode in ("one", "arithmetic_one") else cores
    _require([lane["core"] for lane in lanes] == selected, "The publication route changed lane affinity")
    first, last = min(lane["start"] for lane in lanes), max(lane["end"] for lane in lanes)
    offer, published = output["offer"], output["published"]
    _require(on_offer <= offer <= first <= last <= published <= on_receipt, "Local publication timestamps disagree")
    return {"exact_ms": (last - first) * tick, "offer_to_publication_ms": (published - offer) * tick,
            "offer_to_receipt_ms": (on_receipt - on_offer) * tick, "publication_tail_ms": (published - last) * tick,
            "worker_cycles": sum(lane["thread_cycles"] for lane in lanes), "native_receipt": output,
            "allocation": _telemetry(output["memory_before"], output["memory_after"])}


def _process_run(workers, clock, readers, order, cores, sizes, known, memory, tick, *, verified_bindings=None):
    clock.reset()
    before = memory()
    offered = clock.now()
    for worker, width in zip(workers, order, strict=True):
        _send(worker, str(width))
    for worker in workers:
        _require(_read(worker)["waiting"], "A native process lane did not reach the shared barrier")
    pending = [readers.submit(_read_wire, worker, clock, width, sizes[width])
               for worker, width in zip(workers, order, strict=True)]
    released = clock.now()
    clock.release()
    receipts = [future.result() for future in pending]
    if verified_bindings is not None:
        for header, payload, _ in receipts:
            expected = known["geometry_sha256"][str(header["width"])]["body"]
            _require(sha256(payload).hexdigest() == expected, "Hash-only publication changed the binary body")
        hash_published = clock.now()
        hash_memory = memory()
    built, first, last, received, encodes, decode, validate = [], [], [], [], [], [], []
    for (header, payload, got_bytes), cpu in zip(receipts, cores, strict=True):
        width = header["width"]
        lane, = header["lanes"]
        _require(lane["core"] == cpu and released <= lane["start"] <= lane["end"] <= header["encode_started"]
                 <= header["encoded"] <= got_bytes,
                 "IPC or scheduling broke the common performance-counter ordering")
        expected_hashes = known["geometry_sha256"][str(width)]
        expected_witness = known["baseline_witnesses"][width - 41]
        decode_ms = validation_ms = None
        if verified_bindings is None:
            started = clock.now()
            body = _decode(payload)
            decoded = clock.now()
            digests = _validate(body, header, payload, expected_hashes, expected_witness)
            validated = clock.now()
            decode_ms, validation_ms = (decoded - started) * tick, (validated - decoded) * tick
            decode.append(decode_ms)
            validate.append(validation_ms)
        else:
            _require(header["bindings"] == verified_bindings[width] and header["witness"] == expected_witness,
                     f"Hash publication metadata differs from the already fully verified {width} mm frame")
            digests = expected_hashes
        first.append(lane["start"])
        last.append(lane["end"])
        received.append(got_bytes)
        encodes.append(header["encoded"])
        built.append({"width_mm": width, "bytes": len(payload), "sha256": digests, "read_finished_qpc": got_bytes,
                      "decode_ms": decode_ms, "validation_ms": validation_ms, "native_receipt": header})
    published = hash_published if verified_bindings is not None else clock.now()
    after = hash_memory if verified_bindings is not None else memory()
    for row, worker in zip(built, workers, strict=True):
        footer = _read(worker)
        _require(row["native_receipt"]["encoded"] <= footer["sent"], "Invalid worker write timestamp")
        row.update(send_finished_qpc=footer["sent"],
                   allocation=_telemetry(footer["memory_before"], footer["memory_after"]))
    _require(offered <= released <= min(first) <= max(last) <= max(received) <= published,
             "The main process could not establish the binary publication sequence")
    return {"exact_ms": (max(last) - min(first)) * tick,
            "offer_to_publication_ms": (published - offered) * tick,
            "release_to_publication_ms": (published - released) * tick,
            "publication_tail_ms": (published - max(last)) * tick,
            "dispatch_handshake_ms": (released - offered) * tick,
            "exact_to_all_encoded_ms": (max(encodes) - max(last)) * tick,
            "encoded_to_all_read_ms": (max(received) - max(encodes)) * tick,
            "serializations_summed_ms": sum(
                (header["encoded"] - header["encode_started"]) * tick for header, _, _ in receipts),
            "decode_summed_ms": sum(decode) if decode else None, "validation_summed_ms": sum(validate) if validate else None,
            "wire_bytes": sum(item["bytes"] for item in built), "lanes": built,
            "worker_cycles": sum(item["native_receipt"]["lanes"][0]["thread_cycles"] for item in built),
            "allocation": _telemetry(before, after),
            "summed_native_page_faults": sum(item["allocation"]["page_faults"] for item in built)}


def _distribution(values):
    return {"p50": median(values), "p95": _p95(values) if len(values) >= 20 else None,
            "min": min(values), "max": max(values)}


def _paired_p95(before, after):
    if len(before) < 20:
        return None
    random = Random(1729)
    values = []
    for _ in range(5000):
        indexes = random.choices(range(len(before)), k=len(before))
        values.append(_p95([before[i] for i in indexes]) / _p95([after[i] for i in indexes]))
    values.sort()
    return {"ratio": _p95(before) / _p95(after), "bootstrap_95_percent": [values[125], values[4874]]}


def _summary(samples):
    metrics = {}
    fields = ("exact_ms", "offer_to_publication_ms", "publication_tail_ms", "worker_cycles")
    for mode in ARMS:
        rows = [block["arms"][mode] for block in samples]
        profile = {field: _distribution([row[field] for row in rows]) for field in fields}
        profile["native_page_faults"] = _distribution(
            [row.get("summed_native_page_faults", row["allocation"]["page_faults"]) for row in rows])
        profile["native_private_commit_after"] = _distribution(
            [sum(lane["allocation"]["private_commit_end"] for lane in row["lanes"]) if mode == "processes"
             else row["allocation"]["private_commit_end"] for row in rows])
        if mode in ALLOCATOR_ARMS:
            one = rows[0]["allocation"]["mimalloc_os_calls"]
            if one is not None:
                profile["mimalloc_os_calls_by_batch"] = {key: _distribution(
                    [row["allocation"]["mimalloc_os_calls"][key] for row in rows]) for key in one}
        metrics[mode] = profile
    process = [block["arms"]["processes"] for block in samples]
    for field in ("dispatch_handshake_ms", "exact_to_all_encoded_ms", "encoded_to_all_read_ms",
                  "serializations_summed_ms", "decode_summed_ms", "validation_summed_ms", "wire_bytes"):
        metrics["processes"][field] = _distribution([row[field] for row in process])
    metrics["processes"]["publication_tail_share"] = _distribution(
        [row["publication_tail_ms"] / row["offer_to_publication_ms"] for row in process])
    comparison = {}
    for before, after in (("threads", "processes"), ("fresh_threads", "processes"),
                          ("one", "threads"), ("one", "processes"), ("arithmetic_one", "arithmetic_eight"),
                          ("threads", "default_mimalloc"), ("default_mimalloc", "eager_mimalloc"),
                          ("eager_mimalloc", "reserved_eager_mimalloc")):
        fields = {}
        for field in ("exact_ms", "offer_to_publication_ms", "worker_cycles"):
            first = [block["arms"][before][field] for block in samples]
            second = [block["arms"][after][field] for block in samples]
            fields[field] = {"p50": _paired_ratio(first, second), "p95": _paired_p95(first, second)}
        comparison[f"{before}_over_{after}"] = fields
    return {"arms": metrics, "paired_ratios": comparison}


def run(executable, dll_dir, historical_path, blocks):
    cores, mask = _pin_cores()
    known = json.loads(historical_path.read_text(encoding="utf-8"))
    _require(known["protocol"]["widths_mm"] == list(WIDTHS), "Unexpected previous native fixture")
    capture_parent = _parent_memory_counter()
    with TemporaryDirectory(prefix="opus-publish-") as directory, Event() as clock, ExitStack() as stack:
        directory = Path(directory)
        actors, modes = {}, ("threads", *ALLOCATOR_ARMS)
        for mode in modes:
            folder = directory / mode
            actor = stack.enter_context(_worker(executable, ["--publication-threads", str(folder), *map(str, cores)],
                                                _environment(dll_dir, mode)))
            receipt = _read(actor)
            _verify_allocator(receipt, mode)
            sizes = _baseline(receipt, folder, mask, known)
            actors[mode] = actor, receipt
        ready = actors["threads"][1]
        dlls = {}
        for library in ready["occt_dlls"]:
            library = Path(library)
            _require(library.parent.samefile(dll_dir) and library.samefile(_python_module_path(library.name)),
                     f"Different loaded OCCT file for {library.name}")
            dlls[library.name] = _sha(library)
        _require(dlls == known["occt_dll_sha256"], "The OCCT files differ from the Step C measurement")
        children, process_startups = [], []
        for cpu in cores:
            folder = directory / f"lane-{cpu}"
            worker = stack.enter_context(_worker(executable, ["--publication-process", str(folder), clock.name, str(cpu)],
                                                 _environment(dll_dir, "processes")))
            receipt = _read(worker)
            _verify_allocator(receipt, "processes")
            _require(_baseline(receipt, folder, 1 << cpu, known) == sizes, "The process lane produced different sizes")
            children.append(worker)
            process_startups.append(receipt)
        all_actors = [row for _, row in actors.values()] + process_startups
        _require(len({row["pid"] for row in all_actors}) == len(all_actors)
                 and all(row["qpc_frequency"] == ready["qpc_frequency"] and row["occt_dlls"] == ready["occt_dlls"]
                         for row in all_actors),
                 "Worker processes must be distinct and share identical DLLs and counter frequency")
        tick = 1000 / ready["qpc_frequency"]
        readers = stack.enter_context(ThreadPoolExecutor(max_workers=8))

        def action(mode, order):
            if mode == "processes":
                return _process_run(children, clock, readers, order, cores, sizes, known, capture_parent, tick)
            actor = actors[mode if mode in ALLOCATOR_ARMS else "threads"][0]
            return _thread_run(actor, clock, mode, order, cores, tick)

        for _ in range(2):
            warm = {mode: action(mode, list(WIDTHS)) for mode in ARMS}
            control = warm["arithmetic_one"]["native_receipt"]["outcomes"]
            _require(warm["arithmetic_eight"]["native_receipt"]["outcomes"] == control,
                     "The same arithmetic did not produce identical outcomes")
        samples, random = [], Random(1729)
        for block in range(1, blocks + 1):
            order = random.sample(WIDTHS, len(WIDTHS))
            sequence = random.sample(ARMS, len(ARMS))
            arms = {mode: action(mode, order) for mode in sequence}
            _require(all(arms[mode]["native_receipt"]["outcomes"] == control
                         for mode in ("arithmetic_eight", "arithmetic_one")), "Arithmetic control changed")
            samples.append({"block": block, "body_order": order, "sequence": sequence, "arms": arms})
    return {"protocol": {"unique_plate_bodies": len(WIDTHS), "widths_mm": WIDTHS, "blocks": blocks, "seed": 1729,
                         "expected_body_bytes": sizes, "blank_control_integer_steps_per_body": LOOPS,
                         "thread_publication": "native handle validation after compute; repeated byte proof off clock",
                         "process_publication": "command through worker encode, actual binary Windows IPC, parent decode "
                                                "and validation of bytes, named members and lineage",
                         "exact_window": "earliest lane start through last lane exact native candidate",
                         "reference_hashes": known["geometry_sha256"]},
            "host": {"platform": platform(), "processor": processor(), "logical_cpu_ids": cores,
                     "qpc_frequency": ready["qpc_frequency"]},
            "telemetry": {"process_page_faults": "GetProcessMemoryInfo cumulative PageFaultCount, includes all threads",
                          "thread_cycles": "QueryThreadCycleTime per active lane",
                          "memory": "GetProcessMemoryInfo simultaneous start/end private commit and working set",
                          "allocator_calls": "mimalloc v3.6.1 mi_stats_get mmap/commit/purge/reset deltas",
                          "context_switches_and_thread_faults": "Unavailable: WPR start 0xc5585011 and Thread PDH probe c0000bc8",
                          "ucrt_os_allocation_calls": "Unavailable: WPR VirtualAllocation policy error 0xc5585011"},
            "native_executable_sha256": _sha(executable), "previous_results_sha256": _sha(historical_path),
            "occt_dll_sha256": dlls, "allocator_dlls_sha256": {name: _sha(executable.parent / name)
                         for name in ("mimalloc.dll", "mimalloc-redirect.dll")},
            "sources_sha256": {name: _sha(ROOT / "phase0" / "native_threads" / name) for name in
                         ("main.cpp", "publication_probe.hpp", "publication_probe.py", "scale_probe.hpp",
                          "pool_probe.hpp", "allocator_probe.hpp", "CMakeLists.txt")},
            "native_ready": {mode: row for mode, (_, row) in actors.items()}, "native_process_ready": process_startups,
            "summary": _summary(samples), "blocks": samples}


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("executable", type=Path)
    parser.add_argument("--dll-dir", type=Path, default=Path(sys.prefix) / "Lib/site-packages/cadquery_ocp_novtk.libs")
    parser.add_argument("--historical", type=Path, default=BASELINE_ARTIFACT)
    parser.add_argument("--blocks", type=int, default=24)
    parser.add_argument("--output", type=Path, required=True)
    options = parser.parse_args()
    if (options.blocks < 1 or options.output.exists() or not options.executable.is_file()
            or not options.dll_dir.is_dir() or not options.historical.is_file()):
        parser.error("Use a positive block count, existing executable/DLLs/evidence and a fresh output")
    report = run(options.executable.absolute(), options.dll_dir.absolute(), options.historical.absolute(), options.blocks)
    with options.output.open("x", encoding="utf-8") as file:
        json.dump(report, file, indent=2, allow_nan=False)
        file.write("\n")
    print(json.dumps({arm: row["offer_to_publication_ms"] for arm, row in report["summary"]["arms"].items()}, indent=2))


if __name__ == "__main__":
    main()
