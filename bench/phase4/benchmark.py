"""Run registered Phase 4 cases and retain failed or unavailable observations."""

from argparse import ArgumentParser
from contextlib import contextmanager, suppress
from hashlib import file_digest, sha256
import json
from os import environ
from pathlib import Path
from queue import Empty, Queue
from random import Random
from subprocess import PIPE, Popen, TimeoutExpired, run as run_process
from tempfile import TemporaryDirectory
from threading import Thread
from uuid import uuid4

from . import contracts
from .opus_adapter import OperationTimeout, prepare_opus
from .statistics import Requirement, summarize


ROOT = Path(__file__).resolve().parents[1]
CONDITIONS = {
    contracts.SIMPLE: "prepared-native-part-open; warm-os-cache; exact-api",
    contracts.SMALL_PLATE: "prepared-native-part-open; warm-os-cache; exact-api",
    contracts.PLATE: "prepared-native-part-open; warm-os-cache; exact-api",
    contracts.ASSEMBLY: "prepared-native-lightweight-manifest; target-exact-deferred; warm-os-cache; exact-api",
    contracts.DRAWING: "prepared-native-drawing; prior-exact-views; changed-source-ready; warm-os-cache; exact-api",
}
TIMEOUT_MS = {contracts.SIMPLE: 20_000, contracts.PLATE: 180_000,
              contracts.SMALL_PLATE: 60_000,
              contracts.ASSEMBLY: 120_000, contracts.DRAWING: 180_000}


def _identity(scenario):
    return {"scenario": scenario, "manifest_sha256": contracts.contract_sha256(scenario),
            "endpoint": contracts.manifest(scenario)["endpoint"], "condition": CONDITIONS[scenario]}


def _requirements(*, descriptive_only=False):
    return {task: Requirement("descriptive" if descriptive_only or task == contracts.SIMPLE
                              else ("primary" if task in contracts.PRIMARY_TASKS else "simple"),
                              contracts.MINIMUM_PAIRED_BLOCKS, **{
                                  name: _identity(task)[name] for name in ("endpoint", "condition")})
            for task in contracts.TASKS}


def _write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")


def _file_sha256(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def _row(task, block, order, app, status, **data):
    return {**_identity(task), "block": block, "order": order, "app": app, "status": status,
            "duration_ms": None, "correctness": None, "peak_private_bytes": None,
            "timeout_ms": TIMEOUT_MS[task], **data}


def _measure(task, run, block, order, fixture_sha256, *, timeout_ms=None):
    if timeout_ms is None:
        timeout_ms = TIMEOUT_MS[task]
    try:
        record = run(timeout_ms)
        evidence = record.pop("evidence")
        quality = contracts.validate(task, evidence)
        digest = sha256(contracts.canonical_json(evidence).encode("utf-8")).hexdigest()
        notes = None if quality["equivalent"] else "Onafhankelijke correctheidscontrole faalde"
        return _row(task, block, order, "opus", "ok" if quality["equivalent"] else "failed",
                    correctness=quality["equivalent"], quality=quality, evidence_sha256=digest,
                    fixture_sha256=fixture_sha256, timeout_ms=timeout_ms, notes=notes, **record), evidence
    except OperationTimeout as error:
        return _row(task, block, order, "opus", "timeout",
                    timeout_ms=timeout_ms, notes=str(error), duration_ms=error.elapsed_ms), None
    except Exception as error:
        return _row(task, block, order, "opus", "failed", timeout_ms=timeout_ms, notes=f"{type(error).__name__}: {error}"), None


def _configurations(tasks):
    return {"seed": 1729, "paired_minimum": contracts.MINIMUM_PAIRED_BLOCKS,
            "paired_interactive_minimum": 100, "scenarios": {
                task: {**_identity(task), "timeout_ms": TIMEOUT_MS[task],
                       "input": contracts.manifest(task)} for task in tasks}}


def _inventor_command(task, fixture, action):
    count = str(contracts.manifest(task)["fixture"]["cut_features"])
    powershell = Path(environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    return [str(powershell), "-NoProfile", "-NonInteractive", "-Sta", "-File",
            str(ROOT / "phase4/inventor_adapter.ps1"), "-Action", action,
            "-Fixture", str(fixture.resolve()), "-Holes", count, "-Trials", "1",
            "-AttachOnly", "-HideDocument"]


def _windows_shell_env():
    return {name: value for name, value in environ.items() if name.upper() != "PSMODULEPATH"}


def _inventor_plate(task, fixture, report_path, block, order, *, warm_up=False):
    command = [*_inventor_command(task, fixture, "run-plate"), "-ReportFile", str(report_path.resolve())]
    if not warm_up:
        command.append("-SkipWarmup")
    try:
        process = run_process(command, capture_output=True, env=_windows_shell_env(),
                              timeout=(TIMEOUT_MS[task] / 1000) + 90, check=False)
    except TimeoutExpired:
        return _row(task, block, order, "inventor", "timeout",
                    notes="Externe COM-watchdog bereikte de limiet inclusief opstartmarge")
    if not report_path.is_file():
        return _row(task, block, order, "inventor", "failed",
                    notes=f"Geen adapterrapport ontvangen. Exitcode {process.returncode}.")
    receipt = json.loads(report_path.read_text(encoding="utf-8-sig"))
    return _inventor_receipt(task, block, order, receipt, process.returncode)


def _inventor_receipt(task, block, order, receipt, returncode=0):
    if returncode != 0 or receipt.get("status") != "ok" or receipt.get("inventor_measurement") is not True:
        status = "unsupported" if receipt.get("status") == "blocked" else "failed"
        return _row(task, block, order, "inventor", status,
                    notes="Inventor-adapter leverde geen geldige native meting", adapter_receipt=receipt)
    if receipt.get("document_visibility") != "hidden":
        return _row(task, block, order, "inventor", "non_equivalent",
                    notes="Inventor-document draaide niet met de geregistreerde weergaveconditie")
    quality = contracts.validate(task, receipt["evidence"])
    sample, = receipt["samples"]
    correct = quality["equivalent"] and sample.get("correct") is True
    partly_timed_out = sample["exact_ms"] >= TIMEOUT_MS[task]
    status = "timeout" if partly_timed_out else ("ok" if correct else "failed")
    return _row(task, block, order, "inventor", status,
                duration_ms=sample["exact_ms"], correctness=correct,
                quality=quality, peak_private_bytes=sample.get("peak_private_bytes"),
                memory_sample_count=sample.get("memory_sample_count"),
                memory_scope="OS private commit sampled immediately before, during and after exact update",
                fixture_sha256=receipt["fixture_sha256"], adapter_runtime=receipt["runtime"])


@contextmanager
def _plate_requests(task, fixture, directory, persistent):
    if not persistent:
        def request(block, order, *, warm_up=False):
            return _inventor_plate(task, fixture, directory / f"inventor-{block}.json", block, order,
                                   warm_up=warm_up)
        yield request
        return

    response_lines = Queue()
    with Popen(_inventor_command(task, fixture, "serve-plate"), stdin=PIPE, stdout=PIPE,
               text=True, encoding="utf-8", errors="replace", env=_windows_shell_env()) as process:
        def read_responses():
            try:
                for line in process.stdout:
                    response_lines.put(line)
            finally:
                response_lines.put(None)

        reader = Thread(target=read_responses, name="inventor-json-receipts", daemon=True)
        reader.start()

        def request(block, order, *, warm_up=False):
            token = "warm" if warm_up else "measure"
            try:
                process.stdin.write(token + "\n")
                process.stdin.flush()
                line = response_lines.get(timeout=(TIMEOUT_MS[task] / 1000) + 90)
                if line is None:
                    raise EOFError("Inventor-adapter sloot de responsstroom")
                receipt = json.loads(line.removeprefix("\ufeff"))
            except Empty:
                return _row(task, block, order, "inventor", "timeout",
                            notes="Externe COM-watchdog bereikte de limiet inclusief opstartmarge")
            except (OSError, EOFError, ValueError) as error:
                return _row(task, block, order, "inventor", "failed",
                            notes=f"Inventor-adaptercommunicatie mislukte: {error}")
            return _inventor_receipt(task, block, order, receipt)

        try:
            yield request
        finally:
            with suppress(OSError):
                process.stdin.write("quit\n")
                process.stdin.flush()
            try:
                process.wait(timeout=5)
            except TimeoutExpired:
                process.kill()
                process.wait()
            reader.join(timeout=5)


def collect_plate_pair(task, trials, output, fixture, *, persistent=False, first_block=1):
    """Schedule a same-host plate comparison through an already licensed Inventor."""
    if not fixture.is_file():
        raise ValueError("Gebruik een met de native Inventor-adapter opgebouwde uitgangsfixture.")
    output.mkdir(parents=True, exist_ok=True)
    schedule = Random(1729)
    for _ in range(first_block - 1):
        schedule.randrange(2)
    run_id = str(uuid4())
    observations = []
    configuration = _configurations([task])
    configuration.update({"run_id": run_id, "mode": "same-host-native-plate",
                          "scheduled_first_block": first_block,
                          "scheduled_last_block": first_block + trials - 1,
                          "inventor_transport": "persistent COM adapter" if persistent else "COM adapter per trial",
                          "presentation": "hidden Inventor document; headless Opus exact model",
                          "memory": "OS private commit, sampled on the timed action with 5 ms nominal interval",
                          "formal_reference_environment_verified": False})
    with (output / "results.jsonl").open("x", encoding="utf-8") as out:
        _write_json(output / "protocol.json", configuration)
        def append(row):
            row["run_id"] = run_id
            out.write(contracts.canonical_json(row) + "\n")
            out.flush()
            observations.append(row)

        with (TemporaryDirectory(prefix=".phase4-", dir=output) as paths,
              _plate_requests(task, fixture, Path(paths), persistent) as inventor):
            directory = Path(paths)
            print(f"{task}: opwarmproef Inventor", flush=True)
            warm = inventor(0, 0, warm_up=True)
            if warm["status"] != "ok":
                append(warm)
                print(f"  Inventor-opwarmproef: {warm['status']}", flush=True)
            else:
                from dataclasses import asdict
                from phase1.fixtures import plate

                count = contracts.manifest(task)["fixture"]["cut_features"]
                identity = sha256(contracts.canonical_json(asdict(plate(count))).encode("utf-8")).hexdigest()
                configuration.update({"inventor": warm["adapter_runtime"],
                                      "inventor_fixture_sha256": warm["fixture_sha256"],
                                      "opus_fixture_sha256": identity})
                _write_json(output / "protocol.json", configuration)
                print(f"{task}: native Opus-uitgangstoestand en opwarmproef", flush=True)
                with prepare_opus(task, directory, None, sample_memory=True) as opus:
                    opus(TIMEOUT_MS[task])
                    for block in range(first_block, first_block + trials):
                        apps = ("opus", "inventor") if schedule.randrange(2) == 0 else ("inventor", "opus")
                        for order, app in enumerate(apps):
                            if app == "opus":
                                row, _ = _measure(task, opus, block, order, identity)
                            else:
                                row = inventor(block, order)
                                if (row["status"] == "ok" and
                                        (row["fixture_sha256"] != warm["fixture_sha256"] or
                                         row["adapter_runtime"] != warm["adapter_runtime"])):
                                    row.update(status="non_equivalent",
                                               notes="Inventor-build, sessieconditie of uitgangsbestand wijzigde")
                            append(row)
                            print(f"{block}/{first_block + trials - 1} {app} {row['status']} {row['duration_ms']} ms",
                                  flush=True)
                        if any(row["status"] != "ok" for row in observations[-2:]):
                            break
    _write_json(output / "summary.json", summarize(observations, _requirements(descriptive_only=True)))
    return len(observations) == 2 * trials and all(row["status"] == "ok" for row in observations)


def collect_opus(tasks, trials, output, source, *, inventor_blocked=None):
    """Use an immutable starting state on each retry; source paths are never edited."""
    output.mkdir(parents=True, exist_ok=True)
    random = Random(1729)
    observations = []
    with (output / "results.jsonl").open("x", encoding="utf-8") as out:
        _write_json(output / "protocol.json", {**_configurations(tasks), "mode": "opus-only"})
        def append(row):
            out.write(contracts.canonical_json(row) + "\n")
            out.flush()
            observations.append(row)

        for task in tasks:
            print(f"{task}: eerste exacte toestand voorbereiden", flush=True)
            if inventor_blocked:
                append(_row(task, 0, 0, "inventor", "unsupported",
                            notes=inventor_blocked, attempted_stage="application_startup"))
            try:
                if task in (contracts.ASSEMBLY, contracts.DRAWING):
                    fixture_sha256 = _file_sha256(source)
                else:
                    from dataclasses import asdict
                    from phase1.fixtures import plate

                    count = contracts.manifest(task)["fixture"]["cut_features"]
                    fixture_sha256 = sha256(contracts.canonical_json(asdict(plate(count))).encode("utf-8")).hexdigest()
                with TemporaryDirectory(prefix=".phase4-", dir=output) as folder:
                    with prepare_opus(task, Path(folder), source) as runner:
                        for block in range(1, trials + 1):
                            # In an Opus-only series this is the preassigned order slot.
                            order = random.randrange(2)
                            row, evidence = _measure(task, runner, block, order, fixture_sha256)
                            append(row)
                            if block == 1 and evidence is not None:
                                _write_json(output / f"{task}-witness.json", evidence)
                            print(f"  {block}/{trials} {row['status']} {row['duration_ms']} ms", flush=True)
                            if row["status"] == "failed":
                                break
            except Exception as error:
                append(_row(task, 0, 1, "opus", "failed", attempted_stage="setup_or_cleanup",
                            notes=f"{type(error).__name__}: {error}"))
                print(f"  voorbereiding of opruimen mislukt: {error}", flush=True)
            _write_json(output / "summary.json", summarize(observations, _requirements()))


def main():
    cli = ArgumentParser(description=__doc__)
    modes = cli.add_subparsers(dest="command", required=True)
    collect = modes.add_parser("opus")
    collect.add_argument("--task", action="append", choices=contracts.TASKS, required=True)
    collect.add_argument("--trials", type=int, default=10)
    collect.add_argument("--source", type=Path, default=ROOT / "phase2/.fixtures/large.opusasm")
    collect.add_argument("--output", type=Path, required=True)
    collect.add_argument("--inventor-blocked")
    paired = modes.add_parser("paired-plate")
    paired.add_argument("--task", choices=(contracts.SIMPLE, contracts.SMALL_PLATE, contracts.PLATE),
                        required=True)
    paired.add_argument("--fixture", type=Path, required=True)
    paired.add_argument("--trials", type=int, default=60)
    paired.add_argument("--persistent-inventor", action="store_true")
    paired.add_argument("--first-block", type=int, default=1)
    paired.add_argument("--output", type=Path, required=True)
    summarize_cli = modes.add_parser("summarize")
    summarize_cli.add_argument("inputs", type=Path, nargs="+")
    summarize_cli.add_argument("--output", type=Path, required=True)
    options = cli.parse_args()
    if options.command == "opus":
        if options.trials < 1 or len(set(options.task)) != len(options.task):
            cli.error("Use a positive trial count and specify every task at most once.")
        collect_opus(options.task, options.trials, options.output, options.source,
                     inventor_blocked=options.inventor_blocked)
    elif options.command == "paired-plate":
        if options.trials < 1 or options.first_block < 1:
            cli.error("Use a positive trial count and first block number.")
        if not collect_plate_pair(options.task, options.trials, options.output, options.fixture,
                                  persistent=options.persistent_inventor, first_block=options.first_block):
            raise SystemExit(2)
    else:
        observations = [json.loads(line) for source in options.inputs
                        for line in source.read_text(encoding="utf-8").splitlines() if line.strip()]
        # Arbitrarily imported records cannot prove same-host chronological pairing.
        _write_json(options.output, summarize(observations, _requirements(descriptive_only=True)))


if __name__ == "__main__":
    main()
