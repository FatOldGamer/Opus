"""Check completeness, ordinary host evidence and drawing parity after a baseline round."""

import argparse
from datetime import datetime
from hashlib import sha256
import json
from pathlib import Path
from random import Random
import re
from statistics import median

from .run_inventor_full_baseline import sha
from .statistics import percentile


def load(path):
    return json.loads(path.read_bytes())


def optional(path):
    return load(path) if path.is_file() else {}


def stamp(value):
    return datetime.fromisoformat(value)


def sealed_bytes(path, expected):
    if not isinstance(expected, str) or len(expected) != 64:
        return None
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return None
    return data if sha256(data).hexdigest() == expected else None


def protocol_fixture(directory):
    try:
        digest = load(directory / "proof/protocol.json")["fingerprints"]["opus_source"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return digest if isinstance(digest, str) and re.fullmatch(r"[a-f0-9]{64}", digest) else None


def conditions(directory, start, end, *, journal_bytes=None):
    if journal_bytes is None:
        journal_bytes = (directory / "host-conditions.jsonl").read_bytes()
    journal = [json.loads(line) for line in journal_bytes.splitlines()]
    meta = journal[0]
    samples = [row for row in journal if row["type"] == "sample" and start <= stamp(row["utc"]) <= end]
    statuses = [row["status"] for row in journal if row["type"] == "defender_status"
                and start <= stamp(row["status"]["checked_utc"]) <= end]
    good = [item["values"].get("RealTimeProtectionEnabled") for item in statuses if item["available"]]
    metrics = {}
    for key in ("physical_total_bytes", "physical_available_bytes", "page_file_used_bytes", "page_inputs_per_second"):
        numeric = [r[key] for r in samples if r[key] is not None]
        metrics[key] = {"samples": len(numeric), "min": min(numeric, default=None), "max": max(numeric, default=None)}
    exclusions = meta["defender_exclusions"]
    return {
        "ordinary_user_token": meta["windows_administrator_token"] is False,
        "sample_count": len(samples), "metrics": metrics,
        "defender_status_samples": len(statuses), "defender_enabled_samples": good.count(True),
        "defender_disabled_samples": good.count(False),
        "defender_unknown_samples": len(statuses) - good.count(True) - good.count(False),
        "defender_exclusions_read": exclusions["available"],
        "defender_exclusions_error": exclusions.get("error") or exclusions.get("unavailable_reason"),
    }


def arm(directory):
    proof = directory / "proof"
    control = directory / "control"
    p = load(directory / "provenance.json")
    restoration = optional(directory / "verified-restoration.json")
    qualification = sealed_bytes(proof / "qualification.json", restoration.get("qualification_sha256"))
    journal = sealed_bytes(directory / "host-conditions.jsonl", restoration.get("host_conditions_sha256"))
    seal_issues = [name for name, data in (("qualification.json", qualification), ("host-conditions.jsonl", journal))
                   if data is None]
    quality = json.loads(qualification) if qualification is not None else {}
    inventor, opus = (quality.get("rows", {}).get(app, {}) for app in ("inventor", "opus"))
    fixture = protocol_fixture(directory)
    if qualification is not None and (fixture is None or fixture != opus.get("fixture_sha256")):
        seal_issues.append("Opus-fixture in protocol.json en qualification.json")
    start, end = (optional(control / f"action-{name}.json") for name in ("start", "return"))
    opus_done = optional(control / "opus-action-complete.json")
    host = None
    if start and end and journal is not None:
        host_start = opus_done.get("started_utc", start["utc"])
        host = conditions(directory, stamp(host_start), stamp(end["utc"]), journal_bytes=journal)
    complete = optional(control / "completeness.json")
    snapshot = complete.get("snapshot", {})
    annotations = snapshot.get("annotations", {})
    endpoints_off = bool(start and end and all(record["defender"].get("realtime_enabled") is False
                                             for record in (start, end)))
    condition_matches = start and end and not p["required_realtime_off"] or bool(
        opus_done.get("status") == "ok" and opus_done["defender_at_start"].get("realtime_enabled") is False
        and endpoints_off and stamp(opus_done["returned_utc"]) <= stamp(start["utc"])
        and host and host["defender_disabled_samples"] and not host["defender_enabled_samples"]
        and not host["defender_unknown_samples"])
    seals = restoration.get("seals_confirmed") and restoration.get("application_closed")
    hashes = seals and not seal_issues
    receipt_hashes = restoration.get("control_receipt_sha256", {})
    needed = ["owned-session-start.json", "owned-session-closed.json", "action-start.json", "action-return.json",
              "completeness.json"]
    if p["required_realtime_off"]:
        needed.extend(("defender-off-confirmed.json", "opus-action-complete.json"))
    hashes = hashes and all(name in receipt_hashes and sha(control / name) == receipt_hashes[name] for name in needed)
    accepted = bool(quality.get("ok") and condition_matches and hashes and complete
                    and not complete["after_ceiling"] and snapshot.get("all_views_exact")
                    and annotations.get("all_sheets_ready") and host
                    and host["ordinary_user_token"] and all(m["samples"] for m in host["metrics"].values()))
    return {
        "git_commit": p["git_commit"], "dirty": False,
        "run_id": p["run_id"], "block": p["block"], "route": p["route"],
        "required_realtime_off": p["required_realtime_off"], "realtime_condition_matches": bool(condition_matches),
        "pid": optional(control / "owned-session-start.json").get("pid"), "opus_fixture_sha256": fixture,
        "inventor_status": inventor.get("status", "not measured"), "inventor_ms": inventor.get("duration_ms"),
        "opus_ms": opus.get("duration_ms"), "parity": quality.get("ok") if inventor.get("status") == "ok" else None,
        "accepted": accepted, "reason": ("Ontbrekend bestand of ongeldige SHA-256: " + ", ".join(seal_issues)
                                        if seal_issues else inventor.get("notes") or quality.get("reason")),
        "exact": snapshot.get("exact_count"), "pending": snapshot.get("pending_view_ids"),
        "unknown": snapshot.get("unknown_view_ids"), "annotation_sheets_ready": annotations.get("ready_count"),
        "snapshot_after_ceiling": complete["after_ceiling"] if complete else None, "host": host,
    }


def summarize(directories):
    rows = [arm(path) for path in directories]
    if len({row["opus_fixture_sha256"] for row in rows if row["accepted"]}) > 1:
        raise ValueError("De gekwalificeerde meetarmen gebruiken verschillende Opus-fixtures.")
    if len({(row["block"], row["route"]) for row in rows}) != len(rows):
        raise ValueError("Gebruik één gekwalificeerde arm per route en blok.")
    observed_pids = [row["pid"] for row in rows if row["pid"] is not None]
    if len(set(observed_pids)) != len(observed_pids):
        raise ValueError("Een eigen Inventor-proces is hergebruikt.")
    ratios = {}
    for route in ("document", "sheets"):
        group = [row for row in rows if row["route"] == route and row["accepted"]]
        if len(group) < 3 or len({(row["git_commit"], row["required_realtime_off"]) for row in group}) != 1:
            ratios[route] = {"status": "niet vast te stellen", "valid_blocks": len(group)}
            continue
        values = [row["inventor_ms"] / row["opus_ms"] for row in group]
        rng = Random(1729)
        boot = [median(rng.choices(values, k=len(values))) for _ in range(5000)]
        ratios[route] = {"status": "gemeten", "valid_blocks": len(values), "inventor_over_opus": median(values),
                         "interval_95": [percentile(boot, .025), percentile(boot, .975)]}
    return {"runs": rows, "ratios": ratios}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("run", nargs="+", type=Path)
    args = parser.parse_args()
    result = summarize(args.run)
    with args.out.open("x", encoding="utf-8", newline="\n") as stream:
        json.dump(result, stream, indent=2, ensure_ascii=False)
        stream.write("\n")


if __name__ == "__main__":
    main()
