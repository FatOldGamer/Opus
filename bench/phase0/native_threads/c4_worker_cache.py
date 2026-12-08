"""Check that repeated native B-reps skip only final geometric validation on a verified hit."""

from argparse import ArgumentParser
from contextlib import contextmanager
from hashlib import sha256
import json
from pathlib import Path
import sys

from .c3_probe import _check_startups
from .c4_probe import C3_PATH, FIXTURES, POLICY, _historical, _rebuild
from .compare import _pin_cores, _sha
from .publication_probe import ROOT, _environment, _read, _require, _send, _worker


C4_PATH = ROOT / "phase0" / "native-c4-results.json"
CAPACITY = 2


@contextmanager
def _session(exe, dlls, core, fixture, kernel, capacity):
    env = _environment(dlls, "threads")
    env["OPUS_C3_FIXTURE"] = fixture
    with _worker(exe, ["--c4-worker-cache", str(core), str(capacity)], env) as child:
        ready = _read(child)
        _require(ready["windows_affinity_mask"] == 1 << core and ready["allocator"]["name"] == "ucrt",
                 "The native proof changed CPU or allocator")
        _check_startups([ready], dlls, kernel)
        yield child, ready


def _body(child, ready, fixture, known, slot, expected, *, hit, entries, evicted=False):
    _send(child, f"body {slot}")
    row = _read(child)
    size = known["per_body_bytes"][str(slot)]
    _require(row["bytes"] == size, "The cache route changed the expected serialized B-rep size")
    payload = child.stdout.read(size)
    expected_body, bindings, witness = expected[slot]
    _require(len(payload) == size and sha256(payload).hexdigest() == row["sha256"] == expected_body
             and (row["route"], row["validation_policy"], row["width"]) == (fixture, POLICY, slot)
             and row["bindings"] == bindings and row["witness"] == witness,
             "The cache route changed exact bytes, named references or provenance")
    _rebuild(payload, row, known["geometry"]["geometry_sha256"][str(slot)])
    _require(row["validated"] and row["cache_entries"] == entries and row["evicted"] is evicted
             and row["cache_hit"] is hit and row["ran_full_validation"] is not hit
             and (row["full_validation_qpc"] == 0 if hit else row["full_validation_qpc"] > 0),
             "The worker used the wrong final-validation path")
    row["full_validation_ms"] = 1000 * row["full_validation_qpc"] / ready["qpc_frequency"]
    return row


def _exercise(exe, dlls, core, fixture, known, kernel):
    expected = _historical(known)
    arguments = (fixture, known)
    samples = {}
    with _session(exe, dlls, core, fixture, kernel, CAPACITY) as (child, ready):
        samples["first_digest"] = _body(child, ready, *arguments, 41, expected, hit=False, entries=1)
        samples["repeat_digest"] = _body(child, ready, *arguments, 41, expected, hit=True, entries=1)
        samples["changed_digest"] = _body(child, ready, *arguments, 42, expected, hit=False, entries=2)
        samples["repeat_change"] = _body(child, ready, *arguments, 42, expected, hit=True, entries=2)
        _send(child, "damage 42")
        rejected = _read(child)["damages"]
        _require(len(rejected) == 7 and len({row["sha256"] for row in rejected}) == 7 and
                 all(row["sha256"] != expected[42][0] and row["bytes"] == 0 and not row["cache_hit"]
                     and not row["validated"] and row["ran_full_validation"] and not row["evicted"]
                     and row["cache_entries"] == CAPACITY and row["full_validation_qpc"] > 0 for row in rejected),
                 "Damaged native shapes passed, were cached or published bytes")
        samples["after_damage"] = _body(child, ready, *arguments, 41, expected, hit=True, entries=2)
        samples["caused_eviction"] = _body(child, ready, *arguments, 43, expected, hit=False, entries=2, evicted=True)
        samples["evicted_digest"] = _body(child, ready, *arguments, 42, expected, hit=False, entries=2, evicted=True)
        samples["repeat_after_eviction"] = _body(child, ready, *arguments, 42, expected, hit=True, entries=2)
    with _session(exe, dlls, core, fixture, kernel, 0) as (child, disabled):
        samples["disabled_first"] = _body(child, disabled, *arguments, 41, expected, hit=False, entries=0)
        samples["disabled_repeat"] = _body(child, disabled, *arguments, 41, expected, hit=False, entries=0)
    return {"verified_samples": samples, "rejected_damaged_bodies": rejected,
            "native_startups": {"enabled": ready, "disabled": disabled}}


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("executable", type=Path)
    parser.add_argument("--dll-dir", type=Path, default=Path(sys.prefix) / "Lib/site-packages/cadquery_ocp_novtk.libs")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    exe, dlls = args.executable.absolute(), args.dll_dir.absolute()
    if not exe.is_file() or not dlls.is_dir() or args.output.exists():
        parser.error("Use an existing isolated executable, valid OCCT DLLs and a new output file")
    cores, _ = _pin_cores()
    old = json.loads(C3_PATH.read_text(encoding="utf-8"))
    kernel = old["occt_dll_sha256"]
    report = {"experiment": "functional worker-local validity proof, no benchmark or tail acceptance",
              "native_executable_sha256": _sha(exe), "occt_dll_sha256": kernel, "cpu": cores[0],
              "policy": POLICY, "worker_cache_capacity": CAPACITY, "prior_c3_sha256": _sha(C3_PATH),
              "prior_c4_sha256": _sha(C4_PATH), "sources_sha256": {name: _sha(Path(__file__).parent / name) for name in (
                  "main.cpp", "CMakeLists.txt", "c3_probe.hpp", "c4_probe.hpp", "c4_probe.py",
                  "c4_worker_cache.hpp", "c4_worker_cache.py", "publication_probe.hpp")},
              "fixtures": {fixture: _exercise(exe, dlls, cores[0], fixture, old["publication"][fixture], kernel)
                           for fixture in FIXTURES}}
    with args.output.open("x", encoding="utf-8") as file:
        json.dump(report, file, indent=2, allow_nan=False)
        file.write("\n")
    print(f"Verified both worker-cache fixtures in {args.output}")


if __name__ == "__main__":
    main()
