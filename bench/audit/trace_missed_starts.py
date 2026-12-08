"""Reconstruct missed plate starts from the three sealed E10 matrix repetitions."""

import argparse
from itertools import groupby
import json
from pathlib import Path

from audit.formal import ROOT, clean_commit, sha256


def diagnose(cell):
    rows = cell["rows"]
    missing = lambda index: rows[index]["worker_first_native_step"] is None
    streaks = []
    for absent, group in groupby(range(len(rows)), key=missing):
        indexes = list(group)
        if not absent:
            continue
        prior = rows[indexes[0] - 1] if indexes[0] else cell["predecessor"]
        cleanup = (prior.get("cancel_report") or {}).get("worker_cleanup") or {}
        offers = []
        for index in indexes:
            row = rows[index]
            attempts = row["startup_timing"]["attempts"]
            offers.append({
                "index": index, "ingress_ns": row["ingress_ns"], "newer_edit_ns": row["newer_edit_ns"],
                "ready_reserve_pids": row["ready_reserve_pids_at_ingress"], "attempts": attempts,
                "outcome": row["outcome"], "cancelled_before_dispatch": bool(attempts)
                and row["newer_edit_ns"] is not None and row["outcome"]["status"] == "cancelled"
                and all(a["dispatched_ns"] >= row["newer_edit_ns"] for a in attempts),
            })
        streaks.append({"offers": offers, "preceding_cleanup": cleanup, "all_dispatch_to_replacement":
                        bool(cleanup.get("new_pid")) and all(item["attempts"] and all(
                            a["worker_pid"] == cleanup["new_pid"] and a["dispatched_ns"] >= cleanup["pool_full_ns"]
                            for a in item["attempts"]) for item in offers)})
    return {"reserve_depth": cell["reserve_depth"], "offers": len(rows), "streaks": streaks}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    commit = clean_commit()
    manifest = ROOT / "audit/SHA256SUMS-audit-vervolg-20261203"
    expected = {p: digest for digest, p in (line.split(None, 1) for line in manifest.read_text().splitlines() if line.strip())}
    sealed, results = {}, {}
    for run in ("r6", "r7", "r8"):
        name = f"audit/results/e10-{run}.json"
        digest = sha256(ROOT / name)
        if digest != expected[name]:
            raise ValueError(f"Changed E10 input: {name}")
        data = json.loads((ROOT / name).read_bytes())
        if data.get("dirty") is not False:
            raise ValueError(f"Unqualified E10 input: {name}")
        sealed[name] = digest
        cells = [diagnose(c) for c in data["matrix"]["cells"] if c["family"] == "plate150" and c["cadence_ms"] == 500]
        if sorted(c["reserve_depth"] for c in cells) != [1, 2, 3, 4] or any(c["offers"] != 32 for c in cells):
            raise ValueError("Incomplete matrix")
        results[run] = {"measurement_commit": data["git_commit"], "cells": cells}
    if clean_commit() != commit:
        raise RuntimeError("Checkout changed")
    with args.out.open("x", encoding="utf-8", newline="\n") as out:
        json.dump({"git_commit": commit, "dirty": False, "input_sha256": sealed, "source_sha256": {
            "audit/trace_missed_starts.py": sha256(Path(__file__)), "audit/formal.py": sha256(ROOT / "audit/formal.py"),
            manifest.name: sha256(manifest)}, "runs": results}, out, indent=2)
        out.write("\n")


if __name__ == "__main__":
    main()
