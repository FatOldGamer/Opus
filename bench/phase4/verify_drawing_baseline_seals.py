"""Replay the sealed r19/r24 evidence and exercise the missing-hash regression without COM."""

from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from . import contracts
from .opus_adapter import prepare_opus
from .paired_native import _drawing_parity, _stage_opus_source
from .run_inventor_full_baseline import ROOT, SOURCE, sha
from .summarize_confirmed_inventor_round import checked_attempt, source_pins, summarize
from .summarize_full_inventor_baseline import load, summarize as summarize_baseline


def sealed_archive(run_id):
    archive = ROOT / f"audit/results/inventor-drawing-baseline-{run_id}.zip"
    manifest = ROOT / f"audit/SHA256SUMS-inventor-baseline-{run_id}"
    expected, filename = manifest.read_text(encoding="utf-8").split()
    if ROOT / filename != archive or sha(archive) != expected:
        raise ValueError(f"Ongeldig bewijsarchief voor {run_id}")
    return ZipFile(archive)


class DrawingBaselineSeals(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with sealed_archive("r12") as archive:
            cls.reference = json.loads(archive.read("provenance.json"))
            cls.fixture = json.loads(archive.read("proof/protocol.json"))["fingerprints"]["opus_source"]
        cls.pins = source_pins(cls.reference)

    def check_attempt(self, directory):
        return checked_attempt(directory, self.reference, self.pins, reference_fixture=self.fixture, original=False)

    def test_sealed_r19_and_r24(self):
        for run_id in ("r19", "r24"):
            with self.subTest(run=run_id), TemporaryDirectory() as temp, sealed_archive(run_id) as archive:
                directory = Path(temp)
                archive.extractall(directory)
                row = self.check_attempt(directory)
                self.assertTrue(row["round_eligible"], row["round_issue"])
                self.assertEqual((row["run_id"], row["exact"], row["annotation_sheets_ready"]), (run_id, 120, 20))
                self.assertEqual(row["opus_ms"], load(directory / "control/opus-action-complete.json")["timed_update_ms"])
                self.assertEqual(row["inventor_ms"], load(directory / "control/action-return.json")["elapsed_ms"])
                proof = directory / "proof"
                qualification = load(proof / "qualification.json")
                witnesses = {}
                for app, recorded in qualification["rows"].items():
                    witness = witnesses[app] = load(proof / f"{app}-qualification-witness.json")
                    digest = sha256(contracts.canonical_json(witness).encode("utf-8")).hexdigest()
                    self.assertEqual(digest, recorded["evidence_sha256"])
                    self.assertEqual(contracts.validate(contracts.DRAWING, witness), recorded["quality"])
                for state in ("baseline", "edited"):
                    pair = [witnesses[app]["baseline"] if state == "baseline" else witnesses[app]
                            for app in ("opus", "inventor")]
                    parity = _drawing_parity(*pair)
                    self.assertEqual(parity, qualification[state])
                    self.assertTrue(parity["equivalent"])
                    self.assertEqual(parity["checked_layers"], 360)
                print(f"{run_id}: {row['opus_ms']:.4f} ms Opus, {row['inventor_ms']:.4f} ms Inventor, "
                      "120 exacte aanzichten en 360 lagen in beide toestanden", flush=True)

    def test_unsealed_evidence_cannot_enter_round(self):
        with TemporaryDirectory() as temp, sealed_archive("r24") as archive:
            directory = Path(temp)
            archive.extractall(directory)
            restoration = directory / "verified-restoration.json"
            original = load(restoration)
            for name, key in (("proof/qualification.json", "qualification_sha256"),
                              ("host-conditions.jsonl", "host_conditions_sha256")):
                path = directory / name
                valid_data = path.read_bytes()
                for fault in ("empty", "wrong", "missing_key", "changed_data", "missing_file"):
                    with self.subTest(file=name, fault=fault):
                        seals = original.copy()
                        if fault == "empty":
                            seals[key] = None
                        elif fault == "wrong":
                            seals[key] = "0" * 64
                        elif fault == "missing_key":
                            del seals[key]
                        if name.endswith("qualification.json") and fault in ("empty", "changed_data"):
                            changed = json.loads(valid_data)
                            changed["rows"]["opus"]["duration_ms"] = 1
                            path.write_text(json.dumps(changed), encoding="utf-8")
                        elif fault == "changed_data":
                            path.write_bytes(valid_data + b"\n")
                        elif fault == "missing_file":
                            path.unlink()
                        restoration.write_text(json.dumps(seals), encoding="utf-8")
                        row = self.check_attempt(directory)
                        self.assertFalse(row["accepted"])
                        self.assertFalse(row["round_eligible"])
                        self.assertIn(path.name, row["round_issue"])
                        if name.endswith("qualification.json"):
                            self.assertIsNone(row["opus_ms"])
                        path.write_bytes(valid_data)

    def test_unsealed_r19_with_one_millisecond_drops_the_round_ratio(self):
        with TemporaryDirectory() as temp:
            runs = [Path(temp) / run for run in ("r12", "r19", "r20", "r21", "r22", "r23")]
            for directory in runs:
                with sealed_archive(directory.name) as archive:
                    archive.extractall(directory)
            valid = summarize(runs)
            self.assertEqual(valid["qualified_slots"], 6)
            self.assertEqual(valid["ratios"]["sheets"]["status"], "gemeten")
            r19 = runs[1]
            restoration = r19 / "verified-restoration.json"
            restoration.write_text(json.dumps({**load(restoration), "qualification_sha256": None}), encoding="utf-8")
            path = r19 / "proof/qualification.json"
            quality = load(path)
            quality["rows"]["opus"]["duration_ms"] = 1
            path.write_text(json.dumps(quality), encoding="utf-8")
            rejected = summarize(runs)
            self.assertEqual(rejected["qualified_slots"], 5)
            self.assertEqual(rejected["ratios"]["sheets"], {"status": "niet vast te stellen", "valid_blocks": 2})
            self.assertNotIn("inventor_route_ratio", rejected)

    def test_protocol_and_qualification_must_name_the_same_reference_fixture(self):
        with TemporaryDirectory() as temp:
            reference = Path(temp) / "r12"
            arm = Path(temp) / "r24"
            for path in (reference, arm):
                with sealed_archive(path.name) as archive:
                    archive.extractall(path)

            protocol = arm / "proof/protocol.json"
            qualification = arm / "proof/qualification.json"
            restoration = arm / "verified-restoration.json"
            for digest in (None, "?", "0" * 64):
                with self.subTest(digest=digest):
                    metadata = load(protocol)
                    metadata["fingerprints"]["opus_source"] = digest
                    protocol.write_text(json.dumps(metadata), encoding="utf-8")
                    result = self.check_attempt(arm)
                    self.assertFalse(result["accepted"])
                    self.assertIn("Opus-fixture", result["round_issue"])

            changed = load(qualification)
            changed["rows"]["opus"]["fixture_sha256"] = "0" * 64
            qualification.write_text(json.dumps(changed), encoding="utf-8")
            seals = {**load(restoration), "qualification_sha256": sha(qualification)}
            restoration.write_text(json.dumps(seals), encoding="utf-8")
            result = self.check_attempt(arm)
            self.assertTrue(result["accepted"])
            self.assertFalse(result["round_eligible"])
            self.assertIn("identieke Opus-fixture", result["round_issue"])
            with self.assertRaisesRegex(ValueError, "verschillende Opus-fixtures"):
                summarize_baseline([reference, arm])
            with_result = summarize([reference, arm])
            self.assertEqual(with_result["qualified_slots"], 1)
            self.assertEqual(with_result["ratios"]["sheets"]["valid_blocks"], 0)


@unittest.skipUnless(SOURCE.is_file(), "De lokale 50.000-occurrencefixture ontbreekt")
class DrawingBaselineOpusReplay(unittest.TestCase):
    def test_exact_release_inputs_on_both_sealed_models(self):
        fixture_hash = sha(SOURCE)
        export_pairs = []
        for run_id in ("r19", "r24"):
            with self.subTest(run=run_id), sealed_archive(run_id) as archive, TemporaryDirectory() as temp:
                row = json.loads(archive.read("proof/qualification.json"))["rows"]["opus"]
                expected = json.loads(archive.read("proof/opus-qualification-witness.json"))
                self.assertEqual(fixture_hash, row["fixture_sha256"])
                workspace = Path(temp)
                staged = _stage_opus_source(SOURCE, workspace, fixture_hash)
                with (patch("phase1.compute_budget._budget_path", return_value=workspace / "budget.sqlite"),
                      prepare_opus(contracts.DRAWING, workspace, staged, parallel=run_id == "r24",
                                   qualify_baseline=True) as update):
                    replay = update(180_000)
                self.assertEqual(sha(staged), fixture_hash)
                actual = replay["evidence"]
                encoded = contracts.canonical_json(actual)
                self.assertEqual(sha256(encoded.encode("utf-8")).hexdigest(), row["evidence_sha256"])
                # The full receipt encodes the previous and edited states, including all layers of every view.
                self.assertTrue(encoded == contracts.canonical_json(expected), f"Afwijkend tekenbewijs voor {run_id}")
                self.assertEqual((len(actual["baseline"]["views"]), len(actual["views"])), (120, 120))
                self.assertEqual(contracts.validate(contracts.DRAWING, actual), row["quality"])
                diagnostics = replay["diagnostics"]
                self.assertEqual(diagnostics["recomputed_views"], 120)
                self.assertEqual(diagnostics["hlr_calls"], 24)
                pair = diagnostics["baseline_export_sheets_sha256"], diagnostics["export_sheets_sha256"]
                for digest in pair:
                    self.assertRegex(digest, r"^[0-9a-f]{64}$")
                self.assertNotEqual(*pair)
                export_pairs.append(pair)
                print(f"{run_id}: {diagnostics['planner_mode']}, {diagnostics['planner_slots']} slot(s), "
                      f"exportbladen basis={pair[0]}, bewerkt={pair[1]}", flush=True)
        self.assertEqual(len(export_pairs), 2)
        self.assertEqual(*export_pairs)
        self.assertEqual(sha(SOURCE), fixture_hash)


if __name__ == "__main__":
    unittest.main()
