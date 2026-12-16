"""C08 extension. Run after serial_plate --geometry. Replay needs no OCCT or binaries."""
import argparse
from contextlib import closing
from copy import deepcopy
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time

import m52_mutations
import serial_plate as plate
from serial_plate import ROOT, check, digest, git

SUITE = ROOT / "contracts/C08/extension"
CRITERIA = ROOT / "bench/audit/criteria/m54.json"
RULES = json.loads(CRITERIA.read_bytes())
ADAPTER = ROOT / "product/target/release" / ("opus-contract-adapter.exe" if os.name == "nt"
                                              else "opus-contract-adapter")
sys.path.insert(0, str(ROOT / "legacy"))


def invoke(*args, binary=ADAPTER, reject=False):
    p = subprocess.run([binary, *args], capture_output=True, timeout=180)
    if reject:
        check(p.returncode != 0 and not p.stdout and p.stderr, (args, p))
        return p.stderr.decode().strip().split()[0]
    check(p.returncode == 0, (args, p.stderr))
    return json.loads(p.stdout) if p.stdout else None


def sql(path):
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        (marker, payload, checksum), = db.execute("SELECT format,payload,sha256 FROM part")
        schema = [list(r) for r in db.execute("SELECT component,version FROM schema_version")] \
            if db.execute("SELECT 1 FROM sqlite_schema WHERE name='schema_version'").fetchone() else []
        check(db.execute("PRAGMA integrity_check").fetchall() == [("ok",)], path)
    return dict(marker=marker, schema=schema, checksum=checksum, payload=sha256(payload).hexdigest(),
                file=digest(path)), json.loads(payload)


def initial(case):
    if case.get("source", "").endswith(".opus"):
        return sql(SUITE.parent / "sources" / case["source"])
    if case["action"] == "rebuild":
        doc = json.loads((ROOT / case["source"]).read_bytes())["plate150"][0]
    else:
        doc = case["document"]
    if case.get("source") == "notch/000":
        sample = next(r for r in m52_mutations.corpus() if r["id"] == case["source"])
        points = doc["sketch"]["points"]
        hole = dict(doc["features"][1]["values"])
        check([p["id"] for p in points] == sample["base"]["entities"]
              and [[p["x"], p["y"]] for p in points] == sample["base"]["profile"]
              and dict(doc["parameters"])["h"] == sample["base"]["height"]
              and [r["name"] for r in doc["pinned"]] == sample["references"]
              and sample["edit"] == [dict(op="holes", centers=[[hole["x"], hole["y"]]],
                                          diameter=hole["diameter"])], sample["id"])
    payload = json.dumps(doc, ensure_ascii=False, indent=2).encode()
    return dict(payload=sha256(payload).hexdigest()), doc


def v1(path, doc):
    data = json.dumps(doc, ensure_ascii=False, indent=2).encode()
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE part(format TEXT, payload BLOB, sha256 TEXT)")
        db.execute("INSERT INTO part VALUES('opus.part.v1',?,?)", (data, sha256(data).hexdigest()))


def reject(path, fault):
    corrupt = {
        "no-schema": "DROP TABLE schema_version",
        "double-schema": "INSERT INTO schema_version VALUES ('extra', 1)",
        "wrong-component": "UPDATE schema_version SET component='other'",
        "future": "UPDATE schema_version SET version=3",
        "downgrade": "UPDATE part SET format='opus.part.v1'",
        "bad-v2-checksum": "UPDATE part SET sha256='broken'",
    }
    injections = {"disk-full": "--inject-full", "interrupt": "--inject-interrupt"}
    if fault not in injections:
        with closing(sqlite3.connect(path)) as db, db:
            if fault in corrupt:
                db.execute("UPDATE part SET format='opus.part.v2'")
                db.execute("CREATE TABLE schema_version(component TEXT NOT NULL PRIMARY KEY,"
                           "version INTEGER NOT NULL)")
                db.execute("INSERT INTO schema_version VALUES('opus.part', 2)")
                db.execute(corrupt[fault])
            elif fault == "invalid-json":
                db.execute("UPDATE part SET payload=?, sha256=?", (b"{", sha256(b"{").hexdigest()))
            else:
                db.execute({"duplicate": "INSERT INTO part SELECT * FROM part",
                            "bad-v1-checksum": "UPDATE part SET sha256='broken'"}[fault])

    def snapshot():
        return {p.name: digest(p) for p in path.parent.iterdir()}

    (path.parent / "other.opus").write_bytes(b"untouched")
    before = snapshot()
    code = invoke(injections.get(fault, "--migrate-part"), path, reject=True)
    return dict(before=before, after=snapshot(), code=code)


def observe(case, work, args):
    from phase1 import storage
    path = work / "part.opus"
    _, doc = initial(case)
    if case.get("source", "").endswith(".opus"):
        shutil.copyfile(SUITE.parent / "sources" / case["source"], path)
    else:
        v1(path, doc)
    if case["action"] == "reject":
        return reject(path, case["fault"])
    old = [(ADAPTER, "--read-part-v1")]
    if args.historical:
        old.append((args.historical, "--read-part"))
    before, src = sql(path)
    r = dict(before=before, read_v1=invoke("--read-part", path),
             old_v1=[invoke(flag, path, binary=b) for b, flag in old],
             legacy_title=storage.load(path).title)
    check(doc == src, path)
    if case["action"] == "inspect":
        r["shape_v1"] = invoke("--inspect-part", path)
    r["read_only_v1"] = digest(path)
    r["first"] = invoke("--migrate-part", path)
    r["after"], r["sqlite_v2"] = sql(path)
    r["read_v2"] = invoke("--read-part", path)
    r["old_v2"] = [invoke(flag, path, binary=b, reject=True) for b, flag in old]
    try:
        storage.load(path)
    except storage.ModelError as e:
        r["legacy_error"] = str(e)
    r["second"] = invoke("--migrate-part", path)
    source = work / "reopened.json"
    source.write_text(json.dumps(r["read_v2"]), encoding="utf8")
    new = work / "new.opus"
    invoke("--write-part", source, new)
    r["default"], r["sqlite_default"] = sql(new)
    r["read_default"] = invoke("--read-part", new)
    if case["action"] == "inspect":
        r["shape_v2"] = invoke("--inspect-part", path)
        altered = deepcopy(r["read_v2"])
        index = 2 if case.get("source") == "notch/000" else 0
        altered["pinned"][index]["expected"]["feature"] = "Replaced"
        alt = work / "altered.opus"
        v1(alt, altered)
        invoke("--migrate-part", alt)
        r["altered"] = invoke("--inspect-part", alt)
    if case["action"] == "rebuild":
        source.write_text(json.dumps({"plate150": [r["read_v2"]]}), encoding="utf8")
        flags = ["--require-local"] if args.require_local else []
        r["geometry"] = invoke(source, "--verify", *flags, binary=plate.EXE)
    r["read_only_v2"] = digest(path)
    return r


def compare(got, expected, tolerance, key=""):
    if isinstance(expected, dict):
        check(isinstance(got, dict) and got.keys() == expected.keys(), (key, got))
        for name, value in expected.items():
            compare(got[name], value, tolerance, (key + "." + name).strip("."))
    elif isinstance(expected, list):
        check(isinstance(got, list), key)
        for actual, value in zip(got, expected, strict=True):
            compare(actual, value, tolerance, key)
    elif key in tolerance:
        check(type(got) in (float, int) and math.isclose(got, expected, abs_tol=tolerance[key], rel_tol=0),
              (key, got, expected))
    else:
        check(got == expected and isinstance(got, bool) == isinstance(expected, bool), (key, got, expected))


def verify(case, expected, r, proof):
    oracle = expected["fields"]
    if case["action"] == "reject":
        compare(dict(code=r["code"], unchanged=r["before"] == r["after"]), oracle, {})
        return
    original, doc = initial(case)
    before, after = r["before"], r["after"]
    check(before["marker"] == "opus.part.v1" and not before["schema"]
          and before["file"] == r["read_only_v1"]
          and all(before[k] == value for k, value in original.items()), "v1")
    schema = RULES["schema"]
    for info in (after, r["default"]):
        check(info["marker"] == schema["format"] and
              info["schema"] == [[schema["component"], schema["version"]]]
              and info["payload"] == info["checksum"], "v2")
    check(before["payload"] == before["checksum"] == after["payload"]
          and r["first"] is True and r["second"] is False
          and after["file"] == r["read_only_v2"], "idempotence")
    count = 2 if proof["historical"] else 1
    check(r["old_v2"] == [RULES["v1_reader_error"]] * count and len(r["old_v1"]) == count
          and r["legacy_error"] == "Onbekende Opus-bestandsindeling"
          and r["legacy_title"] == doc["title"], "v1 reader")
    for value in [*r["old_v1"], r["read_v1"], r["read_v2"], r["sqlite_v2"],
                  r["sqlite_default"], r["read_default"]]:
        compare(value, doc, {})
    if case["action"] == "migrate":
        compare(dict(width=dict(r["read_v2"]["parameters"])["breedte"]), oracle, {})
    elif case["action"] == "inspect":
        for key in ["shape_v1", "shape_v2"]:
            compare(r[key], oracle, expected["absolute_tolerance"])
        index = 2 if case.get("source") == "notch/000" else 0
        check(r["shape_v1"] == r["shape_v2"] and r["altered"]["status"][index] == "provenance_changed"
              and r["shape_v2"]["status"][index] == "resolved", "provenance injection")
    else:
        check(case["action"] == "rebuild", case["action"])
        rows = r["geometry"]
        plate.verify_stages(rows)
        baseline = proof["unmigrated"]
        plate.verify_stages(baseline)
        for a, b in zip(rows, baseline, strict=True):
            for x, y in zip(a["stages"], b["stages"], strict=True):
                for k in ("id", "live", "fresh", "ports", "fresh_ports"):
                    check(x[k] == y[k], (a["case"], x["id"], k))
        compare(dict(cases=[e["case"] for e in rows], stages=sum(len(e["stages"]) for e in rows)),
                oracle, {})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("out", type=Path, nargs="?")
    parser.add_argument("--historical", type=Path)
    parser.add_argument("--geometry", type=Path)
    parser.add_argument("--require-local", action="store_true")
    parser.add_argument("--replay", action="store_true")
    parser.add_argument("--dev", action="store_true", help="No recording or 906-stage run")
    args = parser.parse_args()
    if args.dev:
        check(not args.out and not args.replay, "dev only")
    else:
        check(args.out and args.geometry and args.out.exists() == args.replay, "use a fresh path")
    replay = args.replay
    if replay:
        result = json.loads(args.out.read_bytes())
        check(result["dirty"] is False and result["seed"] == RULES["seed"], "metadata")
    else:
        check(args.dev or not git("status", "--porcelain"), "dirty")
        result = dict(git_commit=git("rev-parse", "HEAD"), dirty=bool(git("status", "--porcelain")),
                      seed=RULES["seed"], historical=digest(args.historical) if args.historical else None,
                      adapter=digest(ADAPTER), require_local=args.require_local, rows={})
    if result["historical"]:
        check(result["historical"] == RULES["historical_reader_sha256"], "old adapter")
    proof = dict(historical=result["historical"])
    sources = [CRITERIA, Path(__file__).resolve(), SUITE/"contract.md", Path(m52_mutations.__file__),
               m52_mutations.RULES, ROOT/"legacy/phase1/storage.py", plate.SOURCE/"fixtures.json",
               *sorted((SUITE.parent/"sources").glob("*.opus"))]
    if not args.dev:
        p = args.geometry/"geometry.json"
        env = json.loads((args.geometry/"environment.json").read_bytes())
        check(env["git_commit"] == result["git_commit"] and not env["dirty"]
              and env["require_local"] == result["require_local"]
              and env["sha256"][p.name] == digest(p), "geometry baseline")
        if not replay:
            check(env["binaries"][plate.EXE.name] == digest(plate.EXE), "geometry binary")
            result["geometry_sha256"] = digest(p)
        check(result["geometry_sha256"] == digest(p), p)
        proof["unmigrated"] = json.loads(p.read_bytes())["cases"]
    files = sorted((SUITE/"cases").glob("*.json"))
    check(len(files) == 16 and {p.name for p in files} == {p.name for p in (SUITE/"expected").glob("*.json")},
          "coverage")
    for p in files:
        exp = SUITE/"expected"/p.name
        sources.extend((p, exp))
        case = json.loads(p.read_bytes())
        if args.dev and case["action"] == "rebuild":
            continue
        if not replay:
            start = time.perf_counter()
            with tempfile.TemporaryDirectory() as work:
                raw = observe(case, Path(work), args)
            result["rows"][p.stem] = dict(raw=raw, seconds=time.perf_counter()-start,
                                          case_sha256=digest(p), oracle_sha256=digest(exp))
        row = result["rows"][p.stem]
        check(row["case_sha256"] == digest(p) and row["oracle_sha256"] == digest(exp), p)
        verify(case, json.loads(exp.read_bytes()), row["raw"], proof)
        if replay:
            check(row["passed"] is True, p)
        else:
            row["passed"] = True
        print(p.stem, "OK", flush=True)
    if not args.dev:
        check(set(result["rows"]) == {p.stem for p in files}, "missing case")
        hashes = {p.relative_to(ROOT).as_posix():digest(p) for p in sources}
        if replay:
            check(hashes == result["sources"], "sources")
        else:
            check(not git("status", "--porcelain") and git("rev-parse", "HEAD") == result["git_commit"]
                  and digest(ADAPTER) == result["adapter"], "source changed")
            result["sources"] = hashes
            with args.out.open("x", encoding="utf8", newline="\n") as out:
                json.dump(result, out, ensure_ascii=False, allow_nan=False)
                out.write("\n")
        print(len(result["rows"]), "C08 extension cases, 906 stages verified", digest(args.out))


if __name__ == "__main__":
    main()
