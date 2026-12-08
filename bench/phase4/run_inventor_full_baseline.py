"""Run one guarded arm of the full 120-view Inventor baseline."""

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
from hashlib import file_digest
import json
from pathlib import Path
import subprocess
import sys
from time import monotonic, sleep
from zipfile import ZipFile

from . import paired_native


ROOT = Path(__file__).resolve().parents[1]
GUARD_ARCHIVE = ROOT / "audit/results/inventor-drawing-route-reproduction-r5-r6.zip"
PREP = ROOT / ".cache/fixture-seal-prep"
COPY = ROOT / ".cache/inventor-isolated/drawing-r1"
CHECKOUT = PREP / "fresh-checkout-r1"
ORIGINAL = Path("D:/Codex/Opus")
SOURCE = ORIGINAL / "phase2/.fixtures/large.opusasm"
PRIOR = PREP / "inventor-result-r6/isolated-project-restored.json"


def sha(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def save(path, data):
    with path.open("x", encoding="utf-8", newline="\n") as stream:
        json.dump(data, stream, indent=2, ensure_ascii=False)
        stream.write("\n")


def load(path):
    return json.loads(path.read_bytes())


def opus_in_defender_window(control, measure):
    defender = load(control / "defender-off-confirmed.json")
    if not defender["available"] or defender["realtime_enabled"] is not False:
        raise ValueError("De gedeelde Defender-instelling is nog niet bevestigd.")
    start = datetime.now(timezone.utc).isoformat()
    result = measure()
    pending = control / "opus-action-complete.pending"
    save(pending, {"started_utc": start, "returned_utc": datetime.now(timezone.utc).isoformat(),
                   "status": result[0]["status"], "timed_update_ms": result[0]["duration_ms"],
                   "defender_at_start": defender})
    pending.rename(control / "opus-action-complete.json")
    return result


def clean_commit():
    if subprocess.check_output(["git", "status", "--porcelain"], cwd=ROOT, text=True):
        raise ValueError("De formele baseline vereist een schone werkboom.")
    return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()


def replace(path, changes):
    body = path.read_text(encoding="utf-8-sig")
    for before, after in changes:
        if body.count(before) != 1:
            raise ValueError(f"Ongeldige isolatiehaak in {path.name}: {before}")
        body = body.replace(before, after)
    path.write_text(body, encoding="utf-8-sig", newline="\n")


def render(guard, target):
    original_scratch = guard.SCRATCH
    guard.SCRATCH = target.parent / "guard-source"
    guard.SCRATCH.mkdir()
    try:
        with ZipFile(GUARD_ARCHIVE) as archive:
            for name in ("inventor_copy_audit.ps1", "inventor_isolated_project.ps1"):
                (guard.SCRATCH / name).write_bytes(archive.read(name))
        guard.render_adapters(ROOT, target)
    finally:
        guard.SCRATCH = original_scratch
    for name in ("inventor_owned_process.ps1", "inventor_baseline_gate.ps1", "inventor_baseline_readiness.ps1"):
        (target / name).write_bytes((ROOT / "phase4" / name).read_bytes())
    get_config = "$config = Get-Content -LiteralPath (Join-Path $PSScriptRoot 'isolation-context.json') -Raw -Encoding UTF8 | ConvertFrom-Json"
    replace(target / "inventor_isolated_project.ps1", (
        ("$Arguments.TimeoutMs -ne 180000", "$Arguments.TimeoutMs -ne 1800000 -or -not $Arguments.FullDrawingBaseline"),
        ("één kwalificatie met een actiegrens van 180 s", "één baselinearm met het veiligheidsplafond van 1800 s"),
        (get_config, get_config + "\n    $config.expected_pid = $Arguments.DiagnosticProcessId"),
        ("$app = [Runtime.InteropServices.Marshal]::GetActiveObject('Inventor.Application')",
         "$app = $Arguments.BoundDrawingApplication\n    Assert-OwnedInventorProcess -Owned $ownedDrawingProcess -Application $app -RequireEmpty"),
        ("$priorPath = $prior.FullFileName", "$priorPath = $prior.FullFileName\n    $config.expected_prior_project = $priorPath"),
        ("$project.Activate()", "$project.Activate($false)"),
        ("$prior.Activate()", "$prior.Activate($false)"),
    ))
    get_config = "$isolation = Get-Content -LiteralPath (Join-Path $PSScriptRoot 'isolation-context.json') -Raw -Encoding UTF8 | ConvertFrom-Json"
    replace(target / "inventor_drawing.ps1", ((get_config, get_config + "\n    $isolation.expected_pid = $DiagnosticProcessId"),))


@contextmanager
def collect_host(directory):
    log = directory / "host-conditions.jsonl"
    ready = directory / "host-conditions-ready.json"
    stop = directory / "host-conditions-stop"
    shell = Path(paired_native.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    command = [str(shell), "-NoProfile", "-NonInteractive", "-File", str(ROOT / "phase4/inventor_host_conditions.ps1"),
               "-Output", str(log), "-ReadyFile", str(ready), "-StopFile", str(stop),
               "-DefenderStatusSeconds", "15"]
    with (directory / "host-conditions.log").open("xb") as messages:
        process = subprocess.Popen(command, stdout=messages, stderr=subprocess.STDOUT)
        try:
            # Windows must initialize the collector and its counters before the first sample.
            deadline = monotonic() + 90
            while not ready.is_file() and process.poll() is None and monotonic() < deadline:
                sleep(0.1)
            if not ready.is_file():
                raise RuntimeError("De gewone gastheermeter bevestigde geen eerste monster.")
            yield log
        finally:
            stop.touch(exist_ok=False)
            try:
                status = process.wait(timeout=45)
            except subprocess.TimeoutExpired as error:
                raise RuntimeError("De gastheermeter bevestigde zijn afsluiting nog niet.") from error
            if status:
                raise RuntimeError(f"De gewone gastheermeter gaf exitcode {status}.")


def run(args):
    sys.path.insert(0, str(GUARD_ARCHIVE))
    import qualify_route_isolated as guard

    commit = clean_commit()
    run_directory = (PREP / f"inventor-full-baseline-{args.run_id}").resolve()
    run_directory.mkdir()
    artifacts = run_directory / "proof"
    control = run_directory / "control"
    control.mkdir()
    if args.require_operator_confirmation:
        save(control / "operator-confirmation-required.json", {"run_id": args.run_id})
    print(f"{args.run_id}: controleer de bronzegels en de geïsoleerde proefkopie.", flush=True)
    previous = load(PRIOR)
    if previous["documents_left_open"] != 0:
        raise ValueError("De eerdere geïsoleerde proef is niet veilig afgesloten.")
    setup, pins = guard.context(COPY.resolve(), CHECKOUT.resolve(), [ORIGINAL.resolve()],
                                artifacts, previous["inventor_pid"], Path(previous["active_project"]))
    guard.verify_drawing(ROOT, *pins)
    if (control / "cancel-before-action.json").exists():
        print(f"{args.run_id}: voorbereiding vóór de start afgebroken.", flush=True)
        return False
    artifacts.mkdir()
    target = artifacts / "guarded-native"
    render(guard, target)
    save(target / "isolation-context.json", setup)
    runner_source = [ROOT / "audit/criteria/ronde-inventor-baseline-20261204.json", Path(__file__), GUARD_ARCHIVE,
                     ROOT / "phase4/paired_native.py", ROOT / "phase4/inventor_host_conditions.ps1",
                     ROOT / "phase4/benchmark.py", ROOT / "phase4/opus_adapter.py", ROOT / "phase4/contracts.py",
                     ROOT / "phase4/summarize_full_inventor_baseline.py",
                     *sorted(p for p in target.iterdir() if p.suffix == ".ps1")]
    save(run_directory / "provenance.json", {
        "git_commit": commit, "dirty": False, "run_id": args.run_id, "block": args.block, "route": args.route,
        "safety_ceiling_ms": 1800000, "required_realtime_off": args.defender_off,
        "require_operator_confirmation": args.require_operator_confirmation,
        "drawing_closure_sha256": pins[2], "source_sha256": {p.relative_to(ROOT).as_posix(): sha(p) for p in runner_source},
    })
    native_command = paired_native._native_command

    def command(*operands, **options):
        argv = native_command(*operands, **options)
        argv[argv.index("-File") + 1] = str(target / "inventor_native_serve.ps1")
        argv.extend(("-BaselineControl", str(control)))
        if args.defender_off:
            argv.append("-RequireRealtimeOff")
        return argv

    paired_native._native_command = command
    try:
        with collect_host(run_directory):
            qualified = paired_native.run_paired(
                paired_native.contracts.DRAWING, 1, SOURCE.resolve(), COPY / guard.FIXTURE,
                COPY / guard.DRAWING, COPY / guard.PLAN, artifacts, 900,
                pinned_baseline=COPY / guard.BASELINE_MANIFEST, update_route=args.route,
                qualify_only=True, full_drawing_baseline=True,
                defender_action_gate=(lambda measure: opus_in_defender_window(control, measure)) if args.defender_off else None,
            )
    finally:
        paired_native._native_command = native_command
        (artifacts / "native-host-returned").touch(exist_ok=False)
        before, after = (artifacts / f"isolated-project-{name}.json" for name in ("start", "restored"))
        start_owned = control / "owned-session-start.json"
        closed_owned = control / "owned-session-closed.json"
        if start_owned.is_file() and (not closed_owned.is_file() or not load(closed_owned)["exit_confirmed"]):
            raise RuntimeError("De eigen Inventor-proefsessie bevestigde nog geen afsluiting. Start geen volgende arm.")
        if before.is_file():
            if not after.is_file() or load(after)["documents_left_open"] != 0:
                raise RuntimeError("Inventor bevestigde nog geen veilig projectherstel. Start geen volgende arm.")
            if load(before)["prior_project"].casefold() != load(after)["active_project"].casefold():
                raise RuntimeError("Het eerdere project is in de eigen proefsessie niet hersteld.")
            for root in sorted({ROOT, ORIGINAL.resolve(), CHECKOUT.resolve(), COPY.resolve()}):
                guard.verify_drawing(root, *pins)
            if clean_commit() != commit:
                raise RuntimeError("De meetcommit is tijdens de arm gewijzigd.")
            qualification_path = artifacts / "qualification.json"
            receipts = {p.name: sha(p) for p in sorted(control.glob("*.json"))}
            save(run_directory / "verified-restoration.json", {
                "git_commit": commit, "dirty": False, "seals_confirmed": True, "application_closed": True,
                "host_conditions_sha256": sha(run_directory / "host-conditions.jsonl"),
                "qualification_sha256": sha(qualification_path) if qualification_path.is_file() else None,
                "control_receipt_sha256": receipts,
            })
    return qualified


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--route", choices=("document", "sheets"), required=True)
    cli.add_argument("--block", type=int, choices=(1, 2, 3), required=True)
    cli.add_argument("--run-id", required=True, choices=[f"r{i}" for i in range(8, 25)])
    cli.add_argument("--defender-off", action="store_true")
    cli.add_argument("--require-operator-confirmation", action="store_true")
    args = cli.parse_args()
    if args.require_operator_confirmation and not args.defender_off:
        cli.error("--require-operator-confirmation vereist --defender-off.")
    return 0 if run(args) else 2


if __name__ == "__main__":
    raise SystemExit(main())
