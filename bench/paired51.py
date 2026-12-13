"""ADR-008 paired process blocks. This module has no OCCT or Windows dependency."""
from collections import defaultdict
from decimal import Decimal
import random
from statistics import median

CASES = ("early", "late", "cold", "analyzer12", "batch8/1", "batch8/8")
MODELS = [f"M0{m}-{v}" for m in range(1, 7) for v in range(2)]


def schedule(index, cases, seed):
    """Alternate primary A1/B pair. A2, a fresh A/A control, always comes last."""
    rng = random.Random(f"{seed}/{index}")
    groups = {}
    edits = [key for key in ("early", "late", "cold") if key in cases]
    if edits:
        groups["plate"] = edits
    if "analyzer12" in cases:
        groups["validation"] = MODELS.copy()
    for key in ("batch8/1", "batch8/8"):
        if key in cases:
            groups[key] = [key]
    names = list(groups)
    rng.shuffle(names)
    order = ("B", "A1", "A2") if index % 2 else ("A1", "B", "A2")
    for group in names:
        rng.shuffle(groups[group])
        for arm in order:
            yield group, arm, groups[group]


def interval(values, plan):
    rng = random.Random(plan["seed"])
    n = plan["resamples"]
    samples = sorted(median(rng.choices(values, k=len(values))) for _ in range(n))
    return dict(median=median(values), ci95=[samples[int(.025*n)], samples[int(.975*n)]])


def verdict(ratio, count, plan):
    """Limits are strict. A narrow interval alone is not evidence of a regression."""
    limit = plan["regression_limit"]
    low, high = ratio["ci95"]
    if ratio["median"] > limit and low > 1:
        return "regressie"
    if Decimal(str(high)) - Decimal(str(low)) > 2 * (Decimal(str(limit)) - 1):
        return "verdubbelen" if count == plan["paired_blocks"] else "niet vast te stellen"
    return "geen regressie vastgesteld"


def metrics(block, arm):
    values = {}
    for trial in block["trials"]:
        if trial["arm"] != arm:
            continue
        rows = trial["rows"]
        if trial["group"] == "validation":
            # As in M5.0, sum all 12 analyzer clocks within each process,
            # then take the ratio of sums in the same block.
            for model in MODELS:
                values[model] = rows[model]["trace"][0]
            values["analyzer12"] = sum(values[m] for m in MODELS)
            values["end12"] = sum(rows[m]["elapsed_ms"] for m in MODELS)
        else:
            values.update({key: row["elapsed_ms"] for key, row in rows.items()})
    return values


def summarize(blocks, plan, allocator):
    pairs = defaultdict(list)
    for block in blocks:
        a, b, control = [metrics(block, k) for k in ("A1", "B", "A2")]
        for case in a:
            pairs[case].append((a[case], b[case], control[case]))
    summary = {}
    for key, samples in pairs.items():
        ratio = interval([b/a for a, b, _ in samples], plan)
        status = "informatie"
        if not allocator and key in CASES:
            status = verdict(ratio, len(samples), plan)
        summary[key] = dict(
            n=len(samples), A1_ms=median(x[0] for x in samples),
            B_ms=median(x[1] for x in samples), A2_ms=median(x[2] for x in samples),
            B_A1=ratio, A2_A1=interval([c/a for a, _, c in samples], plan),
            status=status,
        )
    return summary


def extension(summary):
    return [k for k in CASES if summary.get(k, {}).get("status") == "verdubbelen"]
