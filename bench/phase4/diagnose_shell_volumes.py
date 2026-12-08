"""Localize strict D10 volume differences across fresh native STEP evaluations."""

import argparse
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch
from zipfile import ZipFile

from audit.formal import ROOT, clean_commit, sha256 as file_sha


def shape_digest(body):
    from OCP.BRepTools import BRepTools
    from OCP.TopTools import TopTools_FormatVersion

    stream = BytesIO()
    BRepTools.Write_s(body, stream, False, False, TopTools_FormatVersion.TopTools_FormatVersion_CURRENT)
    return sha256(stream.getbuffer()).hexdigest()


def evaluate(cases, nist):
    from OCP.BRep import BRep_Builder
    from OCP.TopAbs import TopAbs_FACE
    from OCP.TopExp import TopExp_Explorer
    from OCP.TopoDS import TopoDS_Compound
    from OCP.TopoDS import TopoDS
    from phase1 import native_cancel as cancel, step_feature_worker as worker
    from phase1.worker_jobs import StepFeatureJob

    result = {}
    bridge = cancel.load_bridge()
    if not hasattr(bridge, "step_volume"):
        raise RuntimeError("Run with the qualified cancellable STEP kernel")
    for row in cases:
        job = StepFeatureJob(str(nist / row["file"]), row["sha256"], row["operation"], row["group"])
        observed = []
        volume = worker._volume

        def capture(body):
            first = volume(body)
            # Keep orientation and multiplicity, including repeated face occurrences.
            explorer = TopExp_Explorer(body, TopAbs_FACE)
            faces = []
            while explorer.More():
                face = TopoDS.Face(explorer.Current())
                faces.append((shape_digest(face), face))
                explorer.Next()
            def compound_volume(items):
                builder, compound = BRep_Builder(), TopoDS_Compound()
                builder.MakeCompound(compound)
                for _, face in items:
                    builder.Add(compound, face)
                return volume(compound)
            observed.append({"volume": first, "repeat_volume": volume(body), "shape_sha256": shape_digest(body),
                             "face_sha256_in_order": [digest for digest, _ in faces],
                             "face_compound_volume": compound_volume(faces),
                             "reverse_face_compound_volume": compound_volume(reversed(faces)),
                             "sorted_face_compound_volume": compound_volume(sorted(faces, key=lambda pair: pair[0]))})
            return first

        with cancel.ParentEvent() as ev, cancel.worker_event(bridge, ev.name, lambda *_: None):
            with patch.object(worker, "_volume", capture):
                reply = worker.exact_feature(job, lambda: 0)
        if reply["status"] != "success" or observed[-1]["volume"] != reply["volume_mm3"]:
            raise RuntimeError(f"No valid final witness for {row['id']}")
        result[row["id"]] = {"source_sha256": job.sha256, "stages": observed}
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--nist", type=Path, required=True)
    args = parser.add_mutually_exclusive_group(required=True)
    args.add_argument("--out", type=Path)
    args.add_argument("--child", action="store_true")
    opts = parser.parse_args()
    if opts.child:
        print("OPUS_D10 " + json.dumps(evaluate(json.load(sys.stdin), opts.nist)), flush=True)
        return
    commit = clean_commit()
    archive = ROOT / "audit/results/d10-r2-raw-evidence.zip"
    receipt = ROOT / "audit/results/e9.json"
    from phase4.d9_bench import SOURCE_RECEIPTS
    manifest = ROOT / "audit/SHA256SUMS-audit-vervolg-20261203"
    expected = dict(line.split(None, 1)[::-1] for line in manifest.read_text().splitlines() if line.strip())
    if file_sha(archive) != expected[archive.relative_to(ROOT).as_posix()] or file_sha(receipt) != SOURCE_RECEIPTS["e9"]:
        raise ValueError("Changed source evidence")
    with ZipFile(archive) as source:
        arms = [json.loads(source.read("run-02/" + name))["witnesses"]
                for name in ("sizing.json", "01-capped.json", "01-uncapped.json")]
    if any(arm.keys() != arms[0].keys() for arm in arms):
        raise ValueError("Incomplete D10 arms")
    mismatches = {name for name in arms[0] if any(a[name] != arms[0][name] for a in arms)}
    cases = [row for row in json.loads(receipt.read_bytes())["same_nist_inputs"] if row["id"] in mismatches]
    if {r["id"] for r in cases} != mismatches or any(r["operation"] != "shell" for r in cases):
        raise ValueError("The sealed mismatch set contains different operations")
    cmd = [sys.executable, "-B", "-m", "phase4.diagnose_shell_volumes", "--nist", str(opts.nist), "--child"]
    runs = []
    for _ in range(3):
        child = subprocess.run(cmd, input=json.dumps(cases), text=True, errors="replace", capture_output=True,
                               check=True, timeout=180, cwd=ROOT)
        # OCCT may flush its own diagnostic messages after Python has emitted its result.
        receipts = [line.removeprefix("OPUS_D10 ") for line in child.stdout.splitlines() if line.startswith("OPUS_D10 ")]
        if len(receipts) != 1:
            raise RuntimeError(f"Expected one tagged D10 receipt, got {len(receipts)}")
        runs.append(json.loads(receipts[0]))
    findings = {}
    for row in cases:
        key = row["id"]
        stages = [run[key]["stages"] for run in runs]
        bodies = [stage[-1] for stage in stages]
        findings[key] = {"archived_volumes": [a[key]["volume_mm3"] for a in arms],
                         "input_volumes_equal": len({s[0]["volume"] for s in stages}) == 1,
                         "input_bytes_equal": len({s[0]["shape_sha256"] for s in stages}) == 1,
                         "final_volume_equal": len({b["volume"] for b in bodies}) == 1,
                         "final_bytes_equal": len({b["shape_sha256"] for b in bodies}) == 1,
                         "sorted_face_compound_volumes_equal": len({b["sorted_face_compound_volume"] for b in bodies}) == 1,
                         "reordering_fixed_faces_changes_volume": any(b["reverse_face_compound_volume"] != b["face_compound_volume"] for b in bodies),
                         "face_byte_multisets_equal": all(sorted(b["face_sha256_in_order"]) ==
                                                           sorted(bodies[0]["face_sha256_in_order"]) for b in bodies),
                         "fixed_body_repeats_equal": all(s["volume"] == s["repeat_volume"] for block in stages for s in block)}
    from phase1.native_cancel import bridge_path
    sources = [Path(__file__), ROOT / "audit/formal.py", ROOT / "phase4/d9_bench.py", ROOT / "phase1/step_feature_worker.py",
               ROOT / "phase1/native_cancel.py", ROOT / "phase1/worker_jobs.py", receipt, archive, bridge_path()]
    if clean_commit() != commit:
        raise RuntimeError("Checkout changed")
    with opts.out.open("x", encoding="utf-8", newline="\n") as out:
        json.dump({"git_commit": commit, "dirty": False, "source_sha256": {str(p): file_sha(p) for p in sources},
                   "reproduction": [sys.executable, "-B", "-m", "phase4.diagnose_shell_volumes", *sys.argv[1:]],
                   "arm": "three fresh native A/A processes in fixed corpus order, instrumented, no admission cap",
                   "comparisons": findings, "raw": runs}, out, indent=2)
        out.write("\n")


if __name__ == "__main__":
    main()
