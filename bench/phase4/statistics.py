"""Paired, block-bootstrap timing analysis for the Opus/Inventor benchmark."""

from collections import Counter, defaultdict
from dataclasses import asdict, dataclass
from hashlib import sha256
from math import ceil, isfinite
from random import Random
from statistics import median


BOOTSTRAP_SEED = 1729
BOOTSTRAP_RESAMPLES = 10_000
APPS = ("opus", "inventor")
STATUSES = ("ok", "timeout", "failed", "non_equivalent", "unsupported")


@dataclass(frozen=True)
class Requirement:
    """Select the registered timing endpoint and condition for a task."""

    kind: str = "descriptive"
    min_pairs: int = 60
    endpoint: str | None = None
    condition: str | None = None


def percentile(values, probability):
    """Nearest-rank sample percentile. A single observation returns itself."""
    if not 0 < probability <= 1:
        raise ValueError("Percentile probability must be in (0, 1]")
    ordered = sorted(values)
    if not ordered or not all(isfinite(value) for value in ordered):
        raise ValueError("Percentile needs at least one finite observation")
    return ordered[ceil(probability * len(ordered)) - 1]


def _p95_ratio(opus, inventor):
    return percentile(opus, .95) / percentile(inventor, .95)


def bootstrap_ratio(blocks, *, resamples=BOOTSTRAP_RESAMPLES, seed=BOOTSTRAP_SEED):
    """Return ratio of marginal p95s and the paired 95% percentile interval.

    A block is ``(opus_durations, inventor_durations)`` and must contain
    equal positive numbers of finite, positive durations in both streams.
    Each draw copies the entire chosen block, including both systems.
    """
    if type(resamples) is not int or resamples < 1:
        raise ValueError("Bootstrap needs a positive integer repetition count")
    blocks = tuple((tuple(opus), tuple(inventor)) for opus, inventor in blocks)
    if len(blocks) < 2 or any(not opus or len(opus) != len(inventor) for opus, inventor in blocks):
        raise ValueError("Bootstrap needs at least two complete, balanced paired blocks")
    if any(not isfinite(value) or value <= 0 for block in blocks for stream in block for value in stream):
        raise ValueError("Bootstrap needs finite, positive durations")
    observed = _p95_ratio([value for opus, _ in blocks for value in opus],
                          [value for _, inventor in blocks for value in inventor])
    ratios = []
    rng = Random(seed)
    for _ in range(resamples):
        opus_values, inventor_values = [], []
        for _ in range(len(blocks)):
            opus, inventor = blocks[rng.randrange(len(blocks))]
            opus_values.extend(opus)
            inventor_values.extend(inventor)
        ratios.append(_p95_ratio(opus_values, inventor_values))
    return {"p95_ratio": observed, "confidence_level": .95,
            "interval": [percentile(ratios, .025), percentile(ratios, .975)],
            "blocks": len(blocks), "resamples": resamples, "seed": seed}


def _seed(base, key):
    # Keep group output reproducible when unrelated groups are added or reordered.
    digest = sha256(f"{base}\0{key}".encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big")


def _duration_summary(values):
    if not values:
        return {"n": 0, "p50_ms": None, "p95_ms": None, "min_ms": None, "max_ms": None}
    return {"n": len(values), "p50_ms": median(values), "p95_ms": percentile(values, .95),
            "min_ms": min(values), "max_ms": max(values)}


def _validated_row(row, index):
    names = ("scenario", "app", "status", "manifest_sha256", "endpoint", "condition")
    if any(not isinstance(row.get(name), str) or not row[name] for name in names):
        raise ValueError(f"Row {index} has missing or invalid identity fields")
    if row["app"] not in APPS or row["status"] not in STATUSES:
        raise ValueError(f"Row {index} has unknown application or status")
    if type(row.get("block")) is not int or row["block"] < 0:
        raise ValueError(f"Row {index} needs a nonnegative integer block")
    if type(row.get("order")) is not int or row["order"] not in (0, 1):
        raise ValueError(f"Row {index} needs execution order 0 or 1")
    correctness = row.get("correctness")
    if correctness is not None and type(correctness) is not bool:
        raise ValueError(f"Row {index} has an invalid correctness result")
    duration = row.get("duration_ms")
    if duration is not None and (type(duration) not in (int, float) or not isfinite(duration) or duration < 0):
        raise ValueError(f"Row {index} has an invalid duration")
    memory = row.get("peak_private_bytes")
    if memory is not None and (type(memory) is not int or memory < 0):
        raise ValueError(f"Row {index} has invalid private-memory data")
    return row


def _scope(row):
    return row["manifest_sha256"], row["endpoint"], row["condition"]


def _time_ok(row):
    duration = row.get("duration_ms")
    return duration is not None and duration > 0


def _complete(row):
    return row["status"] == "ok" and row.get("correctness") is True and _time_ok(row)


def _runtime_issue(row):
    if row.get("correctness") is False:
        return "incorrect"
    if row["status"] != "ok":
        return row["status"]
    if row.get("correctness") is not True:
        return "correctness_unverified"
    if not _time_ok(row):
        return "invalid_timing"
    return None


def _pair_blocks(rows, alternative_scopes):
    by_block = defaultdict(list)
    for row in rows:
        by_block[row["block"]].append(row)
    first = Counter()
    matched, issues = [], []
    for block, records in sorted(by_block.items()):
        counts = Counter(row["app"] for row in records)
        if any(count > 1 for count in counts.values()):
            issues.append({"block": block, "reason": "duplicate_app_observation"})
            continue
        missing = next((app for app in APPS if app not in counts), None)
        if missing is not None:
            scopes = alternative_scopes.get((block, missing), set())
            issues.append({"block": block, "missing_app": missing,
                           "reason": "counterpart_scope_mismatch" if scopes else "unmatched_app",
                           "counterpart_scopes": [list(scope) for scope in sorted(scopes)]})
            continue
        if {row["order"] for row in records} != {0, 1}:
            issues.append({"block": block, "reason": "unmatched_execution_order"})
            continue
        first[next(row["app"] for row in records if row["order"] == 0)] += 1
        if all(_complete(row) for row in records):
            durations = {row["app"]: row["duration_ms"] for row in records}
            matched.append(((durations["opus"],), (durations["inventor"],)))
    return matched, issues, {app: first[app] for app in APPS}


def _state(status, reason, passed=None, eligible=False):
    return {"status": status, "reason": reason, "passed": passed, "eligible": eligible}


def _assessment(requirement, scope_matches, counts, block_issues, pairs, first, comparison):
    if not scope_matches:
        return _state("scope_not_registered", "Endpoint or condition differs from the registered requirement.")
    if requirement.kind == "descriptive":
        return _state("descriptive_only", "No formal performance gate was registered for this scope.")
    if counts["incorrect"]:
        return _state("failed_correctness", "At least one run failed the geometry or output oracle.", False)
    if counts["failed"]:
        return _state("failed_execution", "At least one run reported an execution failure.", False)
    if counts["unsupported"]:
        return _state("unsupported", "At least one application reported that this workflow is unsupported.")
    if counts["timeout"]:
        return _state("inconclusive_timeout", "A timeout is right-censored. Completed-pair timings cannot decide this gate.")
    if counts["non_equivalent"] or block_issues:
        return _state("unmatched", "At least one observation lacks an equivalent paired result.")
    if counts["correctness_unverified"] or counts["invalid_timing"]:
        return _state("unverified", "At least one run lacks a positive timing or a validated result.")
    if pairs < requirement.min_pairs:
        return _state("insufficient_pairs", f"Need {requirement.min_pairs} complete paired blocks; found {pairs}.")
    if not all(first.values()):
        return _state("execution_order_unverified", "Both applications need observations executed first.")
    ratio = comparison["p95_ratio"]
    if requirement.kind == "primary":
        passed = ratio <= .75 and comparison["bootstrap"]["interval"][1] < 1
        reason = "Primary gate requires p95 ratio <= 0.75 and the two-sided 95% interval upper bound < 1.0."
    else:
        passed = ratio <= 1.10
        reason = "Simple-workflow gate requires p95 ratio <= 1.10."
    return _state("passed" if passed else "failed_performance", reason, passed, True)


def _summarize_scope(key, rows, requirement, alternative_scopes, resamples, seed):
    fingerprint, endpoint, condition = key
    scope_matches = ((requirement.endpoint is None or requirement.endpoint == endpoint) and
                     (requirement.condition is None or requirement.condition == condition))
    pairs, structural, first = _pair_blocks(rows, alternative_scopes)
    outcomes, counts = [], Counter()
    per_app = {}
    for app in APPS:
        app_rows = [row for row in rows if row["app"] == app]
        memory = [row["peak_private_bytes"] for row in app_rows if row.get("peak_private_bytes") is not None]
        valid_memory = [row["peak_private_bytes"] for row in app_rows if _complete(row) and
                        row.get("peak_private_bytes") is not None]
        per_app[app] = {
            "observations": len(app_rows),
            "statuses": {status: sum(row["status"] == status for row in app_rows) for status in STATUSES},
            "timeouts": sum(row["status"] == "timeout" for row in app_rows),
            "timeout_fraction": (sum(row["status"] == "timeout" for row in app_rows) / len(app_rows)
                                 if app_rows else None),
            "completed_timing": _duration_summary([row["duration_ms"] for row in app_rows
                                                    if row["status"] == "ok" and _time_ok(row)]),
            "correct_completed_timing": _duration_summary([row["duration_ms"] for row in app_rows if _complete(row)]),
            "peak_private_bytes": {"observed_n": len(memory), "max_observed": max(memory, default=None),
                                   "correct_completed_n": len(valid_memory),
                                   "max_correct_completed": max(valid_memory, default=None)},
        }
    for row in sorted(rows, key=lambda row: (row["block"], row["order"], row["app"])):
        issue = _runtime_issue(row)
        if issue is not None:
            counts[issue] += 1
            # Raw timeout values are kept as observed bounds, never imputed into the latency sample.
            outcomes.append({"block": row["block"], "app": row["app"], "status": row["status"],
                             "reason": issue, "duration_ms": row.get("duration_ms"),
                             "correctness": row.get("correctness"), "notes": row.get("notes")})
    opus = [datum for group, _ in pairs for datum in group]
    inventor = [datum for _, group in pairs for datum in group]
    clean = not counts and not structural
    inference = bootstrap_ratio(pairs, resamples=resamples, seed=seed) if clean and len(pairs) >= 2 else None
    comparison = {"complete_correct_pairs": len(pairs), "opus": _duration_summary(opus),
                  "inventor": _duration_summary(inventor), "p95_ratio": _p95_ratio(opus, inventor) if pairs else None,
                  "bootstrap": inference,
                  "descriptive_subset_only": not clean}
    return {"scope": {"manifest_sha256": fingerprint, "endpoint": endpoint, "condition": condition},
            "registered_scope": scope_matches, "per_app": per_app, "execution_first_counts": first,
            "comparison": comparison, "structural_issues": structural, "run_issues": outcomes,
            "assessment": _assessment(requirement, scope_matches, counts, structural, len(pairs), first, comparison)}


def _requirements(requirements):
    parsed = {}
    for name, requirement in requirements.items():
        if not isinstance(name, str) or not name:
            raise ValueError("A registered scenario must have a nonempty name")
        item = requirement if isinstance(requirement, Requirement) else Requirement(**requirement)
        if item.kind not in ("primary", "simple", "descriptive") or type(item.min_pairs) is not int or item.min_pairs < 1:
            raise ValueError(f"Invalid requirement for scenario {name!r}")
        if item.kind != "descriptive" and item.min_pairs < 60:
            raise ValueError(f"Formal scenario {name!r} needs at least 60 paired blocks")
        parsed[name] = item
    return parsed


def summarize(rows, requirements, *, resamples=BOOTSTRAP_RESAMPLES, seed=BOOTSTRAP_SEED):
    """Describe raw JSONL-shaped records and assess only registered, clean paired scopes.

    Each record represents one application's half of a block. The shared
    manifest fingerprint, endpoint and condition are required to agree. A
    caller records per-application result validation in ``correctness``.
    Private-memory metrics remain observed per-application bytes with no
    inferred cross-application difference. The return value is JSON-ready.
    """
    if type(resamples) is not int or resamples < 1:
        raise ValueError("Bootstrap needs a positive integer repetition count")
    registered = _requirements(requirements)
    by_scenario = defaultdict(lambda: defaultdict(list))
    scopes = defaultdict(lambda: defaultdict(set))
    for index, raw in enumerate(rows, 1):
        row = _validated_row(raw, index)
        scenario, scope = row["scenario"], _scope(row)
        by_scenario[scenario][scope].append(row)
        scopes[scenario][(row["block"], row["app"])].add(scope)

    scenarios = {}
    formal = []
    for name in sorted(set(registered) | set(by_scenario)):
        requirement = registered.get(name, Requirement())
        groups = [_summarize_scope(key, records, requirement, scopes[name], resamples,
                                  _seed(seed, repr((name, key))))
                  for key, records in sorted(by_scenario[name].items())]
        matching = [group for group in groups if group["registered_scope"]]
        if not groups:
            state = _state("missing", "No observations were supplied for the scenario.")
        elif requirement.kind == "descriptive":
            state = _state("descriptive_only", "No formal performance gate was registered for this scenario.")
        elif not matching:
            state = _state("unmatched", "No observed scope matches the registered endpoint and condition.")
        elif len(matching) != 1:
            state = _state("ambiguous_scope", "Multiple observed scopes match one registered requirement.")
        else:
            state = matching[0]["assessment"]
        if requirement.kind != "descriptive":
            formal.append(state["passed"])
        scenarios[name] = {"requirement": asdict(requirement), "groups": groups, "assessment": state}

    if False in formal:
        overall = _state("failed", "At least one registered task failed.", False)
    elif formal and all(passed is True for passed in formal):
        overall = _state("passed", "All registered tasks passed.", True, True)
    else:
        overall = _state("not_validated", "At least one registered task is unavailable or inconclusive, or no gate was registered.")
    return {"schema": "opus.phase4.statistics.v1",
            "method": {"p50": "median", "p95": "nearest rank", "ratio": "p95(Opus)/p95(Inventor)",
                       "confidence": "two-sided 95% percentile interval after paired block resampling",
                       "bootstrap_seed": seed, "bootstrap_resamples": resamples,
                       "timeouts": "right-censored; counts and elapsed bounds retained; no imputation",
                       "memory": "reported per application without a cross-application ratio"},
            "scenarios": scenarios, "overall": overall}
