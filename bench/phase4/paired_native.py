"""Qualify and measure the two large native Opus–Inventor scenarios."""

from argparse import ArgumentParser
from base64 import b64encode
from collections import Counter
from contextlib import contextmanager, nullcontext, suppress
from datetime import datetime, timezone
from hashlib import sha256
import json
from math import isclose, isfinite
from os import environ
from pathlib import Path
from queue import Empty, Queue
from random import Random
from shutil import copyfile
from subprocess import PIPE, Popen, TimeoutExpired
from tempfile import TemporaryDirectory
from threading import Thread
from time import monotonic
from uuid import UUID, uuid4

from . import contracts
from .benchmark import (ROOT, TIMEOUT_MS, _configurations, _file_sha256, _measure,
                        _requirements, _row, _windows_shell_env, _write_json)
from .opus_adapter import prepare_opus
from .statistics import summarize


ASSEMBLY_VALIDATION = "verified native fixture and isolated modules, with direct per-trial selected-module audit"
DRAWING_VALIDATION = "verified native fixture and direct module links through the saved drawing-source binding"
DRAWING_INVENTORY_SCHEMA = "opus.phase4.drawing-inventory.v1"
DRAWING_BINDING_SCHEMA = "opus.phase4.drawing-source-binding.v1"
TOP_KINEMATICS = ("top_constraints_before", "top_constraints_after", "top_joints_before", "top_joints_after")
NATIVE_AUDIT_PROGRESS = "OPUS-NATIVE-AUDIT-PROGRESS"
NATIVE_ACTION_CLOCK = "OPUS-NATIVE-ACTION"
DRAWING_REQUEST_MAX_SECONDS = 7_200


def action_limit_ms(task, full_drawing_baseline):
    if full_drawing_baseline:
        criteria = ROOT / "audit/criteria/ronde-inventor-baseline-20261204.json"
        return json.loads(criteria.read_bytes())["action_safety_ceiling_ms"]
    return TIMEOUT_MS[task]


def _selected_native_files():
    kinds = Counter()
    for entry in contracts.manifest(contracts.ASSEMBLY)["fixture"]["roles"]:
        kind = entry["definition_type"]
        yield entry["name"], f"parts/{kind}-{kinds[kind]:04d}.ipt"
        kinds[kind] += 1


def _native_source_paths(task, fixture, drawing, plan, pinned_baseline=None):
    sources = {"fixture": fixture / "fixture.json"}
    if task == contracts.ASSEMBLY:
        return {**sources, "assembly": fixture / "assembly.iam",
                "selected_module": fixture / "modules/m00000.iam",
                **{f"selected_{role}": fixture / path for role, path in _selected_native_files()}}
    sources.update(assembly=fixture / "drawing-source.iam", drawing=drawing,
                   bolt=fixture / "parts/bolt-0000.ipt", plan=plan, canonical_assembly=fixture / "assembly.iam",
                   drawing_inventory=fixture / "state/drawing-inventory.json",
                   drawing_source_binding=fixture / "state/drawing-source-binding.json")
    if pinned_baseline is not None:
        sources["pinned_baseline_manifest"] = pinned_baseline
    return sources


def _native_identity(value):
    if not isinstance(value, str):
        raise ValueError("Ongeldige native documentidentiteit")
    identity = UUID(value)
    if not identity.int:
        raise ValueError("Lege native documentidentiteit")
    return str(identity)


def _assembly_closure(fixture, expected_sources):
    """Verify native bytes against the complete registered fixture and build receipts."""
    manifest = contracts.manifest(contracts.ASSEMBLY)["fixture"]
    metadata_path = fixture / "fixture.json"
    if (_file_sha256(metadata_path) != expected_sources["fixture"]
            or _file_sha256(fixture / "assembly.iam") != expected_sources["assembly"]):
        raise ValueError("Het gepubliceerde topbestand of fixturebewijs is gewijzigd")
    metadata = json.loads(metadata_path.read_text(encoding="utf-8-sig"))
    if (not isinstance(metadata, dict) or metadata.get("size") != "large"
            or metadata.get("fixture_purpose") != "native_joint_fixture"
            or metadata.get("spec_sha256") != contracts.contract_sha256(contracts.ASSEMBLY)
            or metadata.get("modules_with_native_slide_limits") != manifest["modules"]
            or str(metadata.get("top_sha256", "")).lower() != expected_sources["assembly"]):
        raise ValueError("Het opgeslagen IAM is geen volledig gepubliceerde native benchmarkfixture")

    parts = {f"parts/{shape['type']}-{index:04d}.ipt" for shape in manifest["definition_shapes"]
             for index in range(shape["unique_variants"])}
    modules = {f"modules/m{index:05d}.iam" for index in range(manifest["modules"])}
    recorded = {}
    identities = set()
    for directory, extension, files in (("parts", ".ipt", parts), ("modules", ".iam", modules)):
        state = fixture / "state"
        actual = {path.relative_to(fixture).as_posix() for path in (fixture / directory).iterdir()
                  if path.is_file() and path.suffix.lower() == extension}
        receipts = {path.relative_to(state).as_posix() for path in (state / directory).iterdir()
                    if path.is_file() and path.suffix.lower() == ".json"}
        if actual != files or receipts != {Path(path).with_suffix(".json").as_posix() for path in files}:
            raise ValueError(f"Native bestanden of bouwbewijzen in {directory} wijken af van het register")
        for path in sorted(files):
            raw = (state / Path(path).with_suffix(".json")).read_bytes()
            receipt = json.loads(raw.decode("utf-8-sig"))
            digest = _file_sha256(fixture / path)
            identity = _native_identity(receipt["identity"])
            if receipt.get("file") != path or str(receipt.get("sha256", "")).lower() != digest or identity in identities:
                raise ValueError(f"Native bytes of documentidentiteit wijken af voor {path}")
            if directory == "modules" and (receipt.get("limits_error") != "" or receipt.get("sign") not in (-1, 1)):
                raise ValueError(f"Native module mist bruikbaar bouwbewijs voor {path}")
            identities.add(identity)
            recorded[path] = {"sha256": digest, "native_identity": identity, "receipt_sha256": sha256(raw).hexdigest()}
    result = {"contract_sha256": metadata["spec_sha256"], "top_sha256": expected_sources["assembly"],
              "fixture_metadata_sha256": expected_sources["fixture"], "files": recorded}
    result["closure_sha256"] = sha256(contracts.canonical_json(result).encode("utf-8")).hexdigest()
    # The qualification reads many files. Recheck the completion marker and top
    # after the read so a concurrent controller cannot publish either in that window.
    if (_file_sha256(metadata_path) != expected_sources["fixture"]
            or _file_sha256(fixture / "assembly.iam") != expected_sources["assembly"]):
        raise ValueError("De gepubliceerde native fixture veranderde tijdens de integriteitscontrole")
    for role, path in _native_source_paths(contracts.ASSEMBLY, fixture, None, None).items():
        if role.startswith("selected_") and recorded[path.relative_to(fixture).as_posix()]["sha256"] != expected_sources[role]:
            raise ValueError(f"Het geselecteerde native bronbestand wijzigde tijdens toelating: {role}")
    return result


def _admitted_json(path, digest):
    raw = path.read_bytes()
    if sha256(raw).hexdigest() != digest:
        raise ValueError(f"Het toegelaten native bronbewijs veranderde: {path.name}")
    data = json.loads(raw.decode("utf-8-sig"))
    if not isinstance(data, dict):
        raise ValueError(f"Ongeldig native bronbewijs: {path.name}")
    return data


def _drawing_binding_matches(binding, expected_sources):
    return (isinstance(binding, dict) and binding.get("schema") == DRAWING_BINDING_SCHEMA
            and str(binding.get("canonical_top_sha256", "")).lower() == expected_sources["canonical_assembly"]
            and str(binding.get("inventory_sha256", "")).lower() == expected_sources["drawing_inventory"]
            and str(binding.get("prepared_source_sha256", "")).lower() == expected_sources["assembly"])


def _drawing_closure(fixture, paths, expected_sources):
    assembly_sources = {role: _file_sha256(path) for role, path in
                        _native_source_paths(contracts.ASSEMBLY, fixture, None, None).items()
                        if role.startswith("selected_")}
    assembly_sources.update(assembly=expected_sources["canonical_assembly"], fixture=expected_sources["fixture"])
    closure = _assembly_closure(fixture, assembly_sources)
    specification = contracts.manifest(contracts.ASSEMBLY)["fixture"]
    inventory = _admitted_json(paths["drawing_inventory"], expected_sources["drawing_inventory"])
    count_fields = {"module_count": "modules", "leaf_occurrence_count": "leaf_occurrences",
                    "unique_definition_count": "unique_definitions"}
    if (inventory.get("schema") != DRAWING_INVENTORY_SCHEMA
            or inventory.get("contract_sha256") != closure["contract_sha256"]
            or str(inventory.get("canonical_top_sha256", "")).lower() != closure["top_sha256"]
            or str(inventory.get("fixture_metadata_sha256", "")).lower() != closure["fixture_metadata_sha256"]
            or inventory.get("closure_sha256") != closure["closure_sha256"]
            or any(inventory.get(key) != specification[field] for key, field in count_fields.items())):
        raise ValueError("De verzegelde tekeninventaris komt niet overeen met de volledige native fixture")
    binding = _admitted_json(paths["drawing_source_binding"], expected_sources["drawing_source_binding"])
    if not _drawing_binding_matches(binding, expected_sources):
        raise ValueError("De voorbereide native tekenbron is niet aan de geverifieerde fixture gekoppeld")
    if (closure["files"]["parts/bolt-0000.ipt"]["sha256"] != expected_sources["bolt"]
            or any(_file_sha256(path) != expected_sources[role] for role, path in paths.items())):
        raise ValueError("Een toegelaten native tekenbron is gewijzigd")
    return closure


def _stage_opus_source(source, workspace, fingerprint):
    def check_journal():
        for suffix in ("-wal", "-journal"):
            sidecar = source.with_name(source.name + suffix)
            try:
                if sidecar.stat().st_size:
                    raise ValueError(f"Opus-uitgangsbestand heeft een actieve SQLite-journal: {sidecar.name}")
            except FileNotFoundError:
                pass

    check_journal()
    baseline = workspace / "paired-source.opusasm"
    copyfile(source, baseline)
    check_journal()
    if _file_sha256(baseline) != fingerprint:
        raise ValueError("Opus-uitgangsbestand veranderde tijdens het vastleggen van de meetfixture")
    return baseline


def _native_command(task, fixture, drawing, plan, expected_sources, *, pinned_baseline=None, update_route="document",
                    observe_drawing_waits=False, trace_control=None, full_drawing_baseline=False):
    shell = Path(environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    admission = b64encode(contracts.canonical_json(expected_sources).encode("ascii")).decode("ascii")
    command = [str(shell), "-NoProfile", "-NonInteractive", "-Sta", "-File",
               str(ROOT / "phase4/inventor_native_serve.ps1"), "-ExpectedSourceHashesBase64", admission]
    if task == contracts.ASSEMBLY:
        return [*command, "-Case", "assembly", "-Fixture", str(fixture), "-ExpressEdit", "selective"]
    drawing_args = [*command, "-Case", "drawing", "-Drawing", str(drawing), "-Plan", str(plan),
                    "-BoltPart", str(fixture / "parts/bolt-0000.ipt"),
                    "-FixtureAssembly", str(fixture / "drawing-source.iam"),
                    "-TimeoutMs", str(action_limit_ms(task, full_drawing_baseline)),
                    "-EmitActionClock", "-UpdateRoute", update_route]
    if pinned_baseline is not None:
        drawing_args += ["-PinnedBaselineManifest", str(pinned_baseline)]
    if observe_drawing_waits:
        drawing_args.append("-ObserveDrawingWaits")
    if trace_control is not None:
        drawing_args += ["-TraceControl", str(trace_control)]
    if full_drawing_baseline:
        drawing_args.append("-FullDrawingBaseline")
    return drawing_args


class NativeTransportDeadline(TimeoutError):
    def __init__(self, message, action_transport):
        super().__init__(message)
        self.action_transport = action_transport


def _drawing_response(responses, started, inactivity, action_timeout_ms, on_deadline=None, on_progress=None):
    hard_stop = started + DRAWING_REQUEST_MAX_SECONDS
    idle_stop = started + inactivity
    action_started = action_finished = cleanup_started = cleanup_finished = None
    native_elapsed = None
    host_timeout = False
    deadline_reported = False
    deadline_receipt_error = None
    milestones = []

    def timing(now):
        return {
            "action_limit_ms": action_timeout_ms,
            "start_observed": action_started is not None,
            "finish_observed": action_finished is not None,
            "native_action_elapsed_ms": native_elapsed,
            "pre_action_ms": (action_started - started) * 1_000 if action_started is not None else None,
            "audit_milestones": list(milestones),
            "host_action_timeout": host_timeout,
            "action_timed_out": native_elapsed is not None and native_elapsed >= action_timeout_ms,
            "cleanup_started": cleanup_started is not None,
            "cleanup_acknowledged": cleanup_finished is not None,
            "cleanup_elapsed_ms": ((cleanup_finished - cleanup_started) * 1_000
                                   if cleanup_finished is not None else None),
            "post_action_receipt_ms": ((now - action_finished) * 1_000
                                      if action_finished is not None else None),
            "request_elapsed_ms": (now - started) * 1_000,
            "deadline_receipt_error": deadline_receipt_error,
        }

    def report_deadline(now, source):
        nonlocal deadline_reported, deadline_receipt_error
        if deadline_reported:
            return
        deadline_reported = True
        print(f"Inventor-actielimiet bereikt na {action_timeout_ms} ms. "
              "Opruiming van de native fixture gaat door.", flush=True)
        if on_deadline is not None:
            try:
                on_deadline({**timing(now), "deadline_source": source})
            except OSError as error:
                # Even an output failure must not interrupt the native cleanup drain.
                deadline_receipt_error = str(error)

    while True:
        now = monotonic()
        waiting_for_action = action_started is not None and action_finished is None and not host_timeout
        if waiting_for_action:
            action_stop = action_started + action_timeout_ms / 1_000
            if now >= action_stop:
                host_timeout = True
                idle_stop = now + inactivity
                waiting_for_action = False
                report_deadline(now, "host_action_clock")
        stop = min(hard_stop, action_stop if waiting_for_action else idle_stop)
        if now >= stop:
            state = timing(now)
            state["receipt_unconfirmed"] = True
            limit = "totale duur" if stop == hard_stop else "inactiviteit"
            raise NativeTransportDeadline(f"Externe Inventor-adapterwatchdog bereikte de limiet voor {limit}", state)
        try:
            line = responses.get(timeout=stop - now)
        except Empty:
            continue
        now = monotonic()
        if now >= hard_stop:
            state = timing(now)
            state["receipt_unconfirmed"] = True
            raise NativeTransportDeadline("Externe Inventor-adapterwatchdog bereikte de limiet voor totale duur", state)
        if waiting_for_action and now >= action_stop:
            host_timeout = True
            report_deadline(now, "host_action_clock")
        if line is None:
            state = timing(now)
            state["receipt_unconfirmed"] = True
            raise NativeTransportDeadline("Inventor-adapter sloot zonder het verwachte ontvangstbewijs", state)
        message = line.rstrip("\r\n")
        prefix, _, detail = message.partition(" ")
        if prefix == NATIVE_ACTION_CLOCK:
            phase, _, payload = detail.partition(" ")
            if phase == "action_started" and action_started is None and payload == str(action_timeout_ms):
                action_started = now
                print("Inventor: de exacte tekenactie is gestart.", flush=True)
            elif phase == "action_finished" and action_started is not None and action_finished is None:
                native_elapsed = float(payload)
                if not isfinite(native_elapsed) or native_elapsed < 0 or not payload.isascii():
                    raise ValueError("Ongeldige native actieduur in klokbericht")
                action_finished = now
                if native_elapsed >= action_timeout_ms:
                    report_deadline(now, "native_stopwatch")
            else:
                raise ValueError("Ongeldige volgorde of actielimiet in native klokbericht")
            milestones.append({"stage": phase, "request_elapsed_ms": (now - started) * 1_000})
        elif prefix == NATIVE_AUDIT_PROGRESS and all(" " <= character <= "~" for character in detail):
            milestones.append({"stage": detail, "request_elapsed_ms": (now - started) * 1_000})
            if detail in ("prior drawing open complete", "isolated live graph complete", "ETW gate ready",
                          "Defender gate ready", "read-only completeness start", "read-only completeness complete",
                          "baseline audit complete", "source preparation complete", "native cleanup complete"):
                print(f"Inventor: {detail} na {now - started:.1f} s.", flush=True)
            if detail == "native cleanup start":
                cleanup_started = now
            elif detail == "native cleanup complete" and cleanup_started is not None:
                cleanup_finished = now
            if on_progress is not None:
                on_progress(detail)
                now = monotonic()
        else:
            return line, timing(now)
        idle_stop = now + inactivity


@contextmanager
def _native_session(command, deadline, *, drawing_progress=False, action_timeout_ms=None, on_action_deadline=None,
                    close_timeout=5, on_progress=None):
    responses = Queue()
    process = Popen(command, stdin=PIPE, stdout=PIPE, text=True, encoding="utf-8",
                    errors="strict", env=_windows_shell_env())
    pending = False
    next_request = 0
    try:
        def read():
            try:
                for line in process.stdout:
                    responses.put(line)
            finally:
                responses.put(None)

        reader = Thread(target=read, name="inventor-native-receipts", daemon=True)
        reader.start()

        def request(action):
            nonlocal pending, next_request
            if pending:
                raise RuntimeError("Er loopt nog een native aanvraag zonder bevestigd ontvangstbewijs")
            number = next_request
            next_request += 1
            started = monotonic()
            process.stdin.write(action + "\n")
            process.stdin.flush()
            pending = True
            transport = None
            if action_timeout_ms is not None:
                notify = (lambda state: on_action_deadline(action, number, state)) if on_action_deadline else None
                try:
                    line, transport = _drawing_response(responses, started, deadline, action_timeout_ms, notify,
                                                        on_progress)
                except NativeTransportDeadline as error:
                    error.action_transport["request_number"] = number
                    raise
            elif drawing_progress:
                hard_stop = started + DRAWING_REQUEST_MAX_SECONDS
                idle_stop = started + deadline
                while True:
                    remaining = min(hard_stop, idle_stop) - monotonic()
                    try:
                        if remaining <= 0:
                            raise Empty
                        line = responses.get(timeout=remaining)
                    except Empty as error:
                        limit = "totale duur" if hard_stop <= idle_stop else "inactiviteit"
                        raise TimeoutError(f"Externe Inventor-adapterwatchdog bereikte de limiet voor {limit}") from error
                    now = monotonic()
                    if now >= hard_stop:
                        raise TimeoutError("Externe Inventor-adapterwatchdog bereikte de limiet voor totale duur")
                    if line is None:
                        break
                    message = line.rstrip("\r\n")
                    prefix, _, detail = message.partition(" ")
                    if prefix != NATIVE_AUDIT_PROGRESS or not all(" " <= character <= "~" for character in detail):
                        break
                    idle_stop = now + deadline
            else:
                try:
                    line = responses.get(timeout=deadline)
                except Empty as error:
                    raise TimeoutError("Externe Inventor-adapterwatchdog bereikte de limiet") from error
            if line is None:
                raise EOFError("Inventor-adapter sloot zonder het verwachte ontvangstbewijs")
            response = json.loads(line.removeprefix("\ufeff"))
            if not isinstance(response, dict) or response.get("request") != action:
                raise ValueError("Onjuiste aanvraagcode in het Inventor-ontvangstbewijs")
            pending = False
            if transport is not None:
                transport["request_number"] = number
                response["action_transport"] = transport
            return response

        yield request
    finally:
        if (action_timeout_ms is None or not pending) and process.poll() is None:
            with suppress(OSError):
                process.stdin.write("quit\n")
                process.stdin.flush()
        with suppress(OSError):
            process.stdin.close()
        try:
            process.wait(timeout=close_timeout)
        except TimeoutExpired:
            if action_timeout_ms is None:
                # Preserve legacy wrapper shutdown. This is the PowerShell bridge, not Inventor.
                process.kill()
                with suppress(TimeoutExpired):
                    process.wait(timeout=5)
            else:
                print("Inventor-adapter blijft actief om eigen documenten veilig op te ruimen.", flush=True)
        else:
            reader.join(timeout=1)
            if not reader.is_alive():
                process.stdout.close()


def _verify_top_isolation(proof, closure, manifest):
    if not isinstance(proof, dict):
        raise ValueError("Ongeldig native topbewijs")
    counts = (proof.get("module_count"), proof.get("occurrence_count"), proof.get("unique_definition_count"))
    if (proof.get("verified") is not True or proof.get("kinematic_isolation") is not True
            or any(type(proof.get(key)) is not int or proof[key] != 0 for key in TOP_KINEMATICS)
            or counts != (manifest["modules"], manifest["leaf_occurrences"], manifest["unique_definitions"])):
        raise ValueError("Geen native bewijs voor de volledige topstructuur en geïsoleerde modules")
    reported = proof["module_identities"]
    if not isinstance(reported, dict):
        raise ValueError("Ongeldige native topverwijzingen")
    actual = {path: _native_identity(identity) for path, identity in reported.items()}
    expected = {path: entry["native_identity"] for path, entry in closure["files"].items()
                if path.startswith("modules/")}
    if actual != expected:
        raise ValueError("Native topverwijzingen komen niet overeen met de geverifieerde modulebestanden")
    top = _native_identity(proof["top_identity"])
    if top in {entry["native_identity"] for entry in closure["files"].values()}:
        raise ValueError("De top deelt een native identiteit met een onderdeel of module")
    return proof


def _assembly_trial(report, closure, verified_top):
    fixture = report["fixture"]
    trial, = report["trials"]
    if fixture["spec_sha256"] != contracts.contract_sha256(contracts.ASSEMBLY) or trial["status"] != "strict_candidate":
        raise ValueError(trial.get("reason") or "De native exacte doelbody was niet uitgesteld")
    start, end = trial["start"], trial["end"]
    loaded = tuple(start.get(key) for key in ("application_loaded_before_target_lookup", "application_loaded_after_target_lookup",
                                               "application_loaded_after_target_open_property"))
    if (trial.get("route") != "selective" or trial["full_promotion_ms"] is not None
            or start.get("is_open_express") is not True or start.get("has_view") is not False
            or (start.get("target_in_documents_lookup") is not False and start.get("target_open_property") is not False)
            or start.get("target_lookup_hresult") or start.get("target_open_property_hresult")
            or any(type(count) is not int for count in loaded) or len(set(loaded)) != 1
            or end.get("target_open_property") is not True or end.get("is_open_express") is not True):
        raise ValueError("Selectieve verborgen Express-edit of doelbodyresidentie is niet aangetoond")

    manifest = contracts.manifest(contracts.ASSEMBLY)["fixture"]
    evidence = trial["evidence"]
    proof = evidence["scoped_isolation"]
    if not isinstance(proof, dict):
        raise ValueError("Ongeldig native modulebewijs")
    target = manifest["target_joint"]["occurrence"]
    before = {f"m00000:{item['name']}": item["offset_mm"] for item in manifest["roles"]}
    before[target] = (45, 20, 22)
    after = {**before, target: (47, 20, 22)}
    if (proof.get("verified") is not True or proof.get("tracked_leaf_count") != len(before)
            or proof.get("top_transform_unchanged") is not True or proof.get("extra_module_opens") != 0
            or any(type(proof.get(key)) is not int or proof[key] != 0 for key in TOP_KINEMATICS)
            or any(not contracts._vector(proof.get(key), (0, 0, 0)) for key in ("top_before_mm", "top_after_mm"))
            or proof.get("opened_modules_before") != [] or proof.get("opened_modules_after") != ["m00000"]
            or proof.get("changed_occurrences") != [target]):
        raise ValueError("De geselecteerde native module is niet aantoonbaar afgezonderd bewerkt")
    for state, expected in (("before_transforms", before), ("after_transforms", after)):
        positions = proof[state]
        if (not isinstance(positions, dict) or positions.keys() != expected.keys()
                or any(not contracts._vector(positions[key], value) for key, value in expected.items())):
            raise ValueError(f"Niet alle native moduletransformaties komen overeen: {state}")
    if not closure:
        raise ValueError("De volledige verzameling native bronbestanden is niet gekwalificeerd")
    if verified_top is None:
        verified_top = _verify_top_isolation(evidence["top_isolation"], closure, manifest)
    # The full counts and global scope are supported by the verified topology
    # and actual local transform witness, not by an all-leaf scan in each block.
    evidence = {**evidence, "modules": verified_top["module_count"], "occurrences": verified_top["occurrence_count"],
                "unique_definitions": verified_top["unique_definition_count"],
                "after": {**evidence["after"], "changed_occurrences": proof["changed_occurrences"]}}
    diagnostic = {key: trial[key] for key in ("start", "end", "full_promotion_ms")}
    diagnostic.update(selected_module_witness=proof, validation_method=ASSEMBLY_VALIDATION,
                      closure_sha256=closure["closure_sha256"])
    return trial["elapsed_ms"], evidence, {"build": report["inventor_build"]}, diagnostic


def _native_trial(task, report, closure=None, verified_top=None, expected_sources=None):
    if task == contracts.ASSEMBLY:
        return _assembly_trial(report, closure, verified_top)

    if (report["status"] != "ok" or report["sheet_count"] != 20 or report["view_count"] != 120
            or not all(report.get(key) is True for key in (
                "native_top_scope_verified", "native_saved_baseline_verified", "native_update_verified"))):
        raise ValueError("Het native IDW heeft geen bewijs van de volledige exacte topassemblage en update")
    inventory = report["native_top_inventory"]
    binding = report["native_inventory_binding"]
    specification = contracts.manifest(contracts.ASSEMBLY)["fixture"]
    modules = specification["modules"]
    if (not closure or not expected_sources or not isinstance(inventory, dict)
            or inventory.get("modules") != modules or inventory.get("verified_native_direct_links") != modules
            or inventory.get("leaf_occurrences") != specification["leaf_occurrences"]
            or inventory.get("recursive_documents") != modules + specification["unique_definitions"]
            or inventory.get("closure_sha256") != closure["closure_sha256"]
            or str(inventory.get("inventory_sha256", "")).lower() != expected_sources["drawing_inventory"]
            or not _drawing_binding_matches(binding, expected_sources)):
        raise ValueError("Het native IDW bewijst geen directe links naar de geverifieerde tekenfixture")
    evidence = report["evidence"]
    if "baseline" in report:
        evidence = {**evidence, "baseline": report["baseline"]}
    diagnostic = {key: report[key] for key in ("source_update_ms", "saved_prior_readiness",
                                               "deferred_readiness", "exact_readiness")}
    for key in ("action_diagnostics", "source_update_phases_ms", "active_sheet_before_update", "post_action_completeness"):
        if key in report:
            diagnostic[key] = report[key]
    diagnostic.update(native_top_inventory=inventory, native_inventory_binding=binding,
                      closure_sha256=closure["closure_sha256"], validation_method=DRAWING_VALIDATION)
    return report["duration_ms"], evidence, report["runtime"], diagnostic


def _native_row(task, request, action, output, block, order, expected_sources, expected_instance=None, *,
                closure=None, verified_top=None, expected_baseline_sha=None, expected_top_audit_sha=None,
                action_clock=False, update_route="document", full_drawing_baseline=False):
    response = None
    transport = None
    limit_ms = action_limit_ms(task, full_drawing_baseline)

    def record_resolution(status):
        if not transport or not (transport["host_action_timeout"] or transport["action_timed_out"]):
            return
        number = transport.get("request_number")
        if type(number) is not int:
            return
        _write_json(output / f"native-action-deadline-{number:06d}-resolution.json",
                    {"request": action, "request_number": number, "status": status, **transport})

    try:
        response = request(action)
        report = response.get("report", {})
        if full_drawing_baseline:
            _write_json(output / "native-full-baseline-receipt.json", response)
        transport = response.get("action_transport")
        if transport:
            transport["cleanup_confirmed"] = transport["cleanup_acknowledged"] and not report.get("close_warning")
        if transport and (transport["action_timed_out"] or
                          transport["host_action_timeout"] and not transport["finish_observed"]):
            raise NativeTransportDeadline("Inventor overschreed de geregistreerde actiegrens", transport)
        if response["status"] != "ok":
            if report.get("status") == "timeout":
                raise TimeoutError(report.get("error", "Inventor bereikte de exacte deadline"))
            raise ValueError(report.get("error") or response.get("error") or "Inventor verwierp de native proef")
        case = "assembly" if task == contracts.ASSEMBLY else "drawing"
        if response.get("case") != case or response.get("source_sha256") != expected_sources:
            raise ValueError("Het native ontvangstbewijs komt niet overeen met de geregistreerde bronbestanden")
        instance = response.get("process_instance")
        if (not isinstance(instance, str) or len(instance) != 64
                or any(character not in "0123456789abcdef" for character in instance)
                or expected_instance is not None and instance != expected_instance):
            raise ValueError("Het native ontvangstbewijs gebruikt een onbekende of gewijzigde Inventor-sessie")
        elapsed, evidence, runtime, diagnostic = _native_trial(task, report, closure, verified_top, expected_sources)
        if task == contracts.DRAWING:
            if report.get("update_route", "document") != update_route:
                raise ValueError("De native tekening gebruikte een andere updateroute")
            diagnostic["update_route"] = update_route
            if action_clock:
                if (not transport or not transport["start_observed"] or not transport["finish_observed"]
                        or not transport["cleanup_confirmed"]
                        or not isclose(elapsed, transport["native_action_elapsed_ms"], abs_tol=1e-3)):
                    raise ValueError("De native actieperiode of veilige opruiming is niet aantoonbaar")
                diagnostic["action_transport"] = transport
            baseline_sha = report.get("baseline_witness_sha256")
            reused = report.get("baseline_witness_reused")
            inventory = diagnostic["native_top_inventory"]
            top_audit_sha = inventory.get("warm_native_direct_witness_sha256")
            pinned = "pinned_baseline_manifest" in expected_sources
            should_reuse = action == "measure" or pinned
            origin = report.get("baseline_witness_origin")
            if ((action == "warm" and pinned and origin != "pinned")
                    or (action == "measure" and (pinned or origin is not None) and origin != "session")
                    or (action == "warm" and not pinned and origin == "pinned")):
                raise ValueError("De native baseline is afkomstig uit een ongekwalificeerde bron")
            if (any(not isinstance(digest, str) or len(digest) != 64
                    or any(character not in "0123456789abcdef" for character in digest)
                    for digest in (baseline_sha, top_audit_sha))
                    or response.get("baseline_witness_sha256") != baseline_sha
                    or response.get("warm_native_direct_witness_sha256") != top_audit_sha
                    or reused is not should_reuse or inventory.get("verification_reused") is not should_reuse):
                raise ValueError("Het native tekenbewijs vermeldt geen geldige baseline- en topkoppeling")
            module_count = contracts.manifest(contracts.ASSEMBLY)["fixture"]["modules"]
            selected = {view["module"] for view in contracts.manifest(contracts.DRAWING)["fixture"]["views"].values()}
            if (inventory.get("native_direct_descriptor_count") != module_count
                    or inventory.get("live_selected_native_direct_links") != (len(selected) if should_reuse else module_count)
                    or (should_reuse and inventory.get("live_selected_module_ids") != sorted(selected))):
                raise ValueError("Het native tekenbewijs verifieerde een onjuist aantal actuele modulekoppelingen")
            diagnostic.update(baseline_witness_sha256=baseline_sha, baseline_witness_reused=reused,
                              baseline_witness_origin=origin,
                              warm_native_direct_witness_sha256=top_audit_sha)
            if action == "warm":
                baseline = evidence.get("baseline")
                if not isinstance(baseline, dict) or not baseline:
                    raise ValueError("De kwalificatie mist het volledige native baselinebewijs")
                warm_top = baseline.get("direct_top_inventory")
                if (not isinstance(warm_top, dict) or any(warm_top.get(key) != inventory.get(key) for key in (
                        "modules", "leaf_occurrences", "recursive_documents", "verified_native_direct_links",
                        "closure_sha256", "inventory_sha256"))):
                    raise ValueError("De native topcontrole hoort niet bij het gekwalificeerde baselinebewijs")
                diagnostic["baseline_normalized_sha256"] = sha256(
                    contracts.canonical_json(baseline).encode("utf-8")).hexdigest()
            elif baseline_sha != expected_baseline_sha or top_audit_sha != expected_top_audit_sha:
                raise ValueError("De gemeten tekening gebruikt een ander baseline- of topbewijs dan de kwalificatie")
        if not isfinite(elapsed) or elapsed <= 0:
            raise ValueError("Ongeldige native tijd")
        if elapsed >= limit_ms:
            raise TimeoutError("De native proef overschreed de geregistreerde actiegrens")
        quality = contracts.validate(task, evidence)
        fingerprint_evidence = sha256(contracts.canonical_json(evidence).encode("utf-8")).hexdigest()
        status = "ok" if quality["equivalent"] else "failed"
        record_resolution("native_action_on_time" if status == "ok" else status)
        return _row(task, block, order, "inventor", status,
                    duration_ms=elapsed, timeout_ms=limit_ms, correctness=quality["equivalent"], quality=quality,
                    fixture_sha256=expected_sources[case], source_sha256=response["source_sha256"],
                    native_process_instance=instance, adapter_runtime=runtime, diagnostics=diagnostic,
                    peak_private_bytes=response.get("peak_private_bytes"),
                    memory_scope=response.get("memory_scope"), memory_status=response.get("memory_status"),
                    memory_sample_period_ms=response.get("memory_sample_period_ms"),
                    memory_sample_count=response.get("memory_sample_count"),
                    evidence_sha256=fingerprint_evidence), evidence
    except (KeyError, TypeError, ValueError, OSError, EOFError) as error:
        if isinstance(error, NativeTransportDeadline):
            transport = error.action_transport
        if response is not None:
            _write_json(output / f"native-rejection-{block}.json", response)
        timeout = isinstance(error, TimeoutError)
        if isinstance(error, NativeTransportDeadline):
            timeout = (transport["action_timed_out"] or
                       transport["host_action_timeout"] and not transport["finish_observed"])
        duration = None
        if timeout:
            observed = transport.get("native_action_elapsed_ms") if transport else None
            if observed is None and response is not None:
                observed = response.get("report", {}).get("action_elapsed_at_timeout_ms")
            duration = max(limit_ms, observed) if isinstance(observed, (float, int)) else limit_ms
        status = "timeout" if timeout else "failed"
        record_resolution(status)
        diagnostic = {"action_transport": transport} if transport else {}
        if full_drawing_baseline and response is not None:
            diagnostic["post_action_completeness"] = response.get("report", {}).get("post_action_completeness")
        return _row(task, block, order, "inventor", status,
                    duration_ms=duration, timeout_ms=limit_ms, notes=str(error),
                    **({"diagnostics": diagnostic} if diagnostic else {})), None


def _drawing_parity(opus, inventor):
    left, right = opus["views"], inventor["views"]
    proof = contracts.compare_drawing_projection(left, right)
    expected = contracts.manifest(contracts.DRAWING)["fixture"]["views"]
    frames_match = set(left) == set(right) == set(expected) and all(
        r.get("status") == "exact"
        and all(contracts._vector(r.get(key), specification[key]) for key in ("direction", "up"))
        and contracts._close(r.get("scale"), specification["scale"], 1e-6)
        and set(r.get("scope", ())) == set(specification["scope"])
        and contracts._section_matches(r.get("section"), specification["section"])
        for name, specification in expected.items() for r in (left[name], right[name])
    )
    own_dimensions, other_dimensions = opus["dimensions_mm"], inventor["dimensions_mm"]
    dimensions_match = set(own_dimensions) == set(other_dimensions) and all(
        isclose(value, other_dimensions[key], rel_tol=0, abs_tol=1e-6)
        for key, value in own_dimensions.items()
    )
    native_balloons = inventor.get("native_balloons", inventor.get("balloons", {}))
    native_assignments = {sheet: {item["occurrence"]: item["definition"]} for sheet, item in native_balloons.items()}
    annotations = {
        "exact_frames_and_scope_match": frames_match,
        "dimensions_match": dimensions_match,
        "bom_quantities_match": opus["bom_by_sheet"] == inventor.get("bom_quantities"),
        "balloon_assignments_match": opus["balloon_parts_by_occurrence"] == native_assignments,
    }
    return {**proof, "equivalent": proof["equivalent"] and all(annotations.values()), **annotations}


def _qualify(task, own, other, output):
    rows = {"opus": own[0], "inventor": other[0]}
    result = {"ok": all(row["status"] == "ok" for row in rows.values()), "rows": rows}
    if result["ok"] and task == contracts.DRAWING:
        try:
            result["baseline"] = _drawing_parity(own[1]["baseline"], other[1]["baseline"])
            result["edited"] = _drawing_parity(own[1], other[1])
            result["ok"] = result["baseline"]["equivalent"] and result["edited"]["equivalent"]
        except (KeyError, TypeError, ValueError) as error:
            result.update(ok=False, reason=f"Ontbrekend vergelijkingsbewijs voor de tekening: {error}")
    for name, witness in (("opus", own[1]), ("inventor", other[1])):
        if witness is not None:
            _write_json(output / f"{name}-qualification-witness.json", witness)
    _write_json(output / "qualification.json", result)
    return result


def run_paired(task, trials, source, fixture, drawing, plan, output, deadline, *,
               pinned_baseline=None, update_route="document", qualify_only=False, observe_drawing_waits=False,
               trace_control=None, full_drawing_baseline=False, defender_action_gate=None):
    if trace_control is not None and (task != contracts.DRAWING or not qualify_only or not observe_drawing_waits):
        raise ValueError("De ETW-venstermeting vereist één afzonderlijke tekenkwalificatie.")
    if full_drawing_baseline and (task != contracts.DRAWING or not qualify_only or trace_control is not None
                                 or observe_drawing_waits or update_route not in ("document", "sheets")):
        raise ValueError("De volledige baseline vereist één aparte document- of bladproef zonder ETW.")
    if defender_action_gate is not None and not full_drawing_baseline:
        raise ValueError("De gezamenlijke Defender-controle hoort bij de volledige tekenbaseline.")
    limit_ms = action_limit_ms(task, full_drawing_baseline)
    output.mkdir(parents=True, exist_ok=True)
    if any((output / name).exists() for name in ("results.jsonl", "qualification.json", "protocol.json")):
        raise FileExistsError(f"Kies een nieuwe uitvoermap: {output}")
    assembly = task == contracts.ASSEMBLY
    closure_kind = "assembly" if assembly else "drawing"
    paths = _native_source_paths(task, fixture, drawing, plan, pinned_baseline)
    try:
        expected_sources = {role: _file_sha256(path) for role, path in paths.items()}
        closure = (_assembly_closure(fixture, expected_sources) if assembly
                   else _drawing_closure(fixture, paths, expected_sources))
        _write_json(output / f"{closure_kind}-closure-admission.json", closure)
    except (KeyError, ValueError, TypeError, OSError) as error:
        _write_json(output / "qualification.json", {"ok": False, "stage": "source admission", "reason": str(error)})
        print(f"{task}: broncontrole geweigerd: {error}", flush=True)
        return False
    fingerprints = {"opus_source": _file_sha256(source), "inventor_native": expected_sources[closure_kind],
                    "inventor_fixture_manifest": expected_sources["fixture"],
                    "inventor_closure": closure["closure_sha256"],
                    "inventor_sources_by_role": expected_sources}
    if not assembly:
        fingerprints.update(drawing_source=expected_sources["assembly"], bolt=expected_sources["bolt"],
                            drawing_plan=expected_sources["plan"],
                            **{key: expected_sources[key] for key in ("drawing_inventory", "drawing_source_binding",
                                                                     "canonical_assembly")})
    run_id = str(uuid4())
    config = _configurations([task])
    config["scenarios"][task]["timeout_ms"] = limit_ms
    config.update(run_id=run_id, fingerprints=fingerprints, scheduled_trials=0 if qualify_only else trials,
                  qualification_only=qualify_only, same_local_host=True,
                  formal_reference_environment_verified=False, request_watchdog_seconds=deadline)
    if not assembly:
        config["inventor_request_watchdog"] = {
            "inactivity_seconds": deadline, "maximum_seconds": DRAWING_REQUEST_MAX_SECONDS,
            "untimed_audit_progress_prefix": NATIVE_AUDIT_PROGRESS, "exact_update_limit_ms": limit_ms,
            "action_clock_prefix": NATIVE_ACTION_CLOCK,
            "early_deadline_receipt": "native-action-deadline-<request_number>.json",
        }
        config["inventor_update_route"] = update_route
        if observe_drawing_waits:
            config["inventor_wait_observation"] = True
        if trace_control is not None:
            config["inventor_etw_setter_window"] = True
        if full_drawing_baseline:
            config["full_drawing_baseline"] = True
    _write_json(output / "protocol.json", config)
    measured = []
    command = _native_command(task, fixture, drawing, plan, expected_sources, pinned_baseline=pinned_baseline,
                              update_route=update_route, observe_drawing_waits=observe_drawing_waits,
                              trace_control=trace_control, full_drawing_baseline=full_drawing_baseline)
    action_clock_ms = None if assembly else limit_ms

    def record_action_deadline(action, request_number, state):
        status = "host_deadline_unconfirmed" if state["deadline_source"] == "host_action_clock" else "timeout"
        receipt = {"run_id": run_id, "request": action, "request_number": request_number, "status": status,
                   "observed_utc": datetime.now(timezone.utc).isoformat(), **state}
        _write_json(output / f"native-action-deadline-{request_number:06d}.json", receipt)

    result_stream = (nullcontext(None) if qualify_only else output.joinpath("results.jsonl").open("x", encoding="utf-8"))
    with (result_stream as stream,
          TemporaryDirectory(prefix=".paired-native-", dir=output) as workspace):
        workspace = Path(workspace)
        baseline = _stage_opus_source(source, workspace, fingerprints["opus_source"])
        own = (_row(task, 0, 0, "opus", "failed", timeout_ms=limit_ms,
                    notes="De gezamenlijke Defender-poort is niet geopend."), None)

        def measure_opus():
            return _measure(task, opus, 0, 0, fingerprints["opus_source"], timeout_ms=limit_ms)

        def on_progress(detail):
            nonlocal own
            if detail == "Opus Defender gate opened":
                own = defender_action_gate(measure_opus)

        with (_native_session(command, deadline, drawing_progress=not assembly,
                              action_timeout_ms=action_clock_ms, on_action_deadline=record_action_deadline,
                              close_timeout=135 if full_drawing_baseline else 5,
                              on_progress=on_progress if defender_action_gate else None) as request,
              prepare_opus(task, workspace, baseline, sample_memory=True,
                           qualify_baseline=(task == contracts.DRAWING)) as opus):
            print(f"{task}: verifieer beide fixtures en de exacte uitvoer vóór de meetreeks", flush=True)
            if defender_action_gate is None:
                own = measure_opus()
            native = _native_row(task, request, "warm", output, 0, 1, expected_sources, closure=closure,
                                 action_clock=not assembly, update_route=update_route,
                                 full_drawing_baseline=full_drawing_baseline)
            qualification = _qualify(task, own, native, output)
            if qualification["ok"] and not qualify_only:
                expected_runtime = native[0]["adapter_runtime"]
                expected_instance = native[0]["native_process_instance"]
                expected_baseline_sha = (native[0]["diagnostics"]["baseline_witness_sha256"]
                                         if not assembly else None)
                expected_top_audit_sha = (native[0]["diagnostics"]["warm_native_direct_witness_sha256"]
                                          if not assembly else None)
                top = native[1].get("top_isolation") if assembly else None
                known_parity = {}
                schedule = Random(1729)
                for block in range(1, trials + 1):
                    order = ("opus", "inventor") if schedule.randrange(2) == 0 else ("inventor", "opus")
                    actual = {}
                    for index, app in enumerate(order):
                        if app == "opus":
                            previous = actual.get("inventor")
                            transport = previous[0].get("diagnostics", {}).get("action_transport") if previous else None
                            if transport and not transport.get("cleanup_confirmed"):
                                actual[app] = _row(task, block, index, app, "failed",
                                                   notes="Niet gestart omdat de native opruiming niet is bevestigd"), None
                            else:
                                actual[app] = _measure(task, opus, block, index, fingerprints["opus_source"])
                        else:
                            actual[app] = _native_row(task, request, "measure", output, block, index,
                                                      expected_sources, expected_instance, closure=closure,
                                                      verified_top=top, expected_baseline_sha=expected_baseline_sha,
                                                      expected_top_audit_sha=expected_top_audit_sha,
                                                      action_clock=not assembly, update_route=update_route)
                        row = actual[app][0]
                        if row.get("adapter_runtime", expected_runtime) != expected_runtime:
                            row.update(status="non_equivalent", notes="Inventor-build of sessie veranderde")
                    if task == contracts.DRAWING and all(actual[app][0]["status"] == "ok" for app in order):
                        signature = tuple(actual[app][0]["evidence_sha256"] for app in ("opus", "inventor"))
                        if signature not in known_parity:
                            try:
                                known_parity[signature] = _drawing_parity(actual["opus"][1], actual["inventor"][1])
                            except (KeyError, TypeError, ValueError) as error:
                                known_parity[signature] = {"equivalent": False, "reason": str(error)}
                        parity = known_parity[signature]
                        if not parity["equivalent"]:
                            for app in order:
                                _write_json(output / f"{app}-unequal-witness-{block}.json", actual[app][1])
                                actual[app][0].update(status="non_equivalent", cross_engine_parity=parity)
                    for app in order:
                        row = {**actual[app][0], "run_id": run_id}
                        measured.append(row)
                        stream.write(contracts.canonical_json(row) + "\n")
                        stream.flush()
                        print(f"{block}/{trials} {app} {row['status']} {row['duration_ms']} ms", flush=True)
                    if any(row["status"] != "ok" for row in measured[-2:]):
                        break
    integrity = None
    if qualification["ok"]:
        transport_records = (row.get("diagnostics", {}).get("action_transport") for row in measured)
        if any(transport and not transport.get("cleanup_confirmed") for transport in transport_records):
            integrity = {"ok": False, "admitted_sha256": closure["closure_sha256"],
                         "reason": "Native opruiming is nog niet bevestigd"}
        else:
            try:
                final = (_assembly_closure(fixture, expected_sources) if assembly
                         else _drawing_closure(fixture, paths, expected_sources))
                integrity = {"ok": final["closure_sha256"] == closure["closure_sha256"],
                             "admitted_sha256": closure["closure_sha256"], "final_sha256": final["closure_sha256"]}
            except (KeyError, TypeError, ValueError, OSError) as error:
                integrity = {"ok": False, "admitted_sha256": closure["closure_sha256"], "reason": str(error)}
        _write_json(output / f"{closure_kind}-closure-final.json", integrity)
    qualified = qualification["ok"] and (integrity is None or integrity["ok"])
    if qualify_only:
        qualification.update(ok=qualified, qualification_only=True, measured_blocks=0,
                             local_gate_only=True, formal_reference_environment_verified=False,
                             **{f"{closure_kind}_closure_integrity": integrity})
        _write_json(output / "qualification.json", qualification)
        return qualified
    result = summarize(measured, {task: _requirements(descriptive_only=not qualified)[task]})
    result.update(local_gate_only=True, formal_reference_environment_verified=False, run_id=run_id,
                  qualification_passed=qualified)
    result[f"{closure_kind}_closure_integrity"] = integrity
    result["validation_method"] = ASSEMBLY_VALIDATION if assembly else DRAWING_VALIDATION
    _write_json(output / "summary.json", result)
    return qualified and len(measured) == 2 * trials and all(r["status"] == "ok" for r in measured)


def main():
    cli = ArgumentParser(description=__doc__)
    cli.add_argument("--task", required=True, choices=(contracts.ASSEMBLY, contracts.DRAWING))
    cli.add_argument("--source", type=Path, default=ROOT / "phase2/.fixtures/large.opusasm")
    cli.add_argument("--fixture", required=True, type=Path)
    cli.add_argument("--drawing", type=Path)
    cli.add_argument("--pinned-baseline-manifest", type=Path)
    cli.add_argument("--update-route", choices=("document", "automatic", "sheets"), default="document")
    cli.add_argument("--observe-drawing-waits", action="store_true")
    cli.add_argument("--plan", type=Path, default=ROOT / "phase4/data/drawing/protocol.json")
    cli.add_argument("--output", required=True, type=Path)
    cli.add_argument("--trials", type=int, default=60)
    cli.add_argument("--qualify-only", action="store_true")
    cli.add_argument("--request-timeout", type=int, default=900)
    args = cli.parse_args()
    if args.trials < 1 or args.request_timeout < 1:
        cli.error("Trial count and watchdog need positive values.")
    if args.task == contracts.DRAWING and args.drawing is None:
        cli.error("A registered native .idw drawing is required.")
    if args.task != contracts.DRAWING and (args.pinned_baseline_manifest is not None or args.update_route != "document"
                                          or args.observe_drawing_waits):
        cli.error("Pinned drawing evidence and updateroutes apply only to the drawing task.")
    if not run_paired(args.task, args.trials, args.source.resolve(), args.fixture.resolve(),
                      args.drawing.resolve() if args.drawing else None, args.plan.resolve(),
                      args.output.resolve(), args.request_timeout,
                      pinned_baseline=args.pinned_baseline_manifest.resolve() if args.pinned_baseline_manifest else None,
                      update_route=args.update_route, qualify_only=args.qualify_only,
                      observe_drawing_waits=args.observe_drawing_waits):
        raise SystemExit(2)


if __name__ == "__main__":
    main()
