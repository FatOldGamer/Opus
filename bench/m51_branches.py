"""M5.1 b/c. On a clean Windows checkout run with a NEW .json path.
--smoke exercises all worker counts without reading clocks or writing a result.
--replay checks an archive including geometry, port keys, order and statistics.
"""
import argparse
from collections import Counter
import ctypes
from hashlib import sha256
import itertools
import json
import math
import os
from pathlib import Path
import platform
import random
from statistics import median
import subprocess
import time

from paired51 import interval

ROOT = Path(__file__).resolve().parents[1]
RULES = ROOT/"bench/audit/criteria/m51.json"
PLAN = json.loads(RULES.read_bytes())
SOURCE = ROOT/"evidence/m4.6"
FIXTURE = SOURCE/"fixtures.json"
EXE = ROOT/"product/target/release/examples"/("opus-branches.exe" if os.name == "nt" else "opus-branches")
DOCS = [1, 2, 3]
LABELS = {"A1": 1, **{str(n): n for n in PLAN["branch_workers"] if n != 1}, "A2": 1}


def check(condition, message):
    if not condition:
        raise ValueError(message)


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def git(*args):
    return subprocess.check_output(["git", *args], cwd=ROOT, text=True).strip()


def pre_load():
    def ticks():
        idle, kernel, user = (ctypes.c_ulonglong() for _ in range(3))
        check(ctypes.windll.kernel32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kernel),
                                                  ctypes.byref(user)), "GetSystemTimes")
        return [idle.value, kernel.value+user.value]
    a = ticks()
    time.sleep(.3)
    b = ticks()
    return dict(before=a, after=b, busy_pct=100*(1-(b[0]-a[0])/(b[1]-a[1])))


def design():
    # Balanced Latin squares. In 20 blocks each arm starts four times and
    # every ordered pair occurs four times as immediate neighbours.
    rng = random.Random(PLAN["seed"])
    labels = list(LABELS)
    n = len(labels)
    count = PLAN["branch_blocks"]
    check(n == 5 and count % (2*n) == 0, "odd-order balanced design")
    orders = []
    for _ in range(count//(2*n)):
        rng.shuffle(labels)
        for offset in range(n):
            order = [labels[(offset+j) % n] for j in (0, 1, -1, 2, -2)]
            orders.extend([order, order[::-1]])
    rng.shuffle(orders)
    adjacent = Counter((a, b) for order in orders for a, b in zip(order, order[1:]))
    check(len(adjacent) == n*(n-1) and set(adjacent.values()) == {count//n}, "order imbalance")
    permutations = list(itertools.permutations(DOCS))
    docs = (permutations*(count//len(permutations))) + [tuple(DOCS), tuple(reversed(DOCS))]
    check(len(docs) == count, "document coverage")
    rng.shuffle(docs)
    return list(zip(orders, docs, strict=True))


def inspect(row, doc, workers, reference, *, smoke=False, worker_allocator=False):
    check(row["workers"] == workers and row["id"] == doc and row["pid"] > 0, "worker or document")
    check(row["worker_allocator"] is worker_allocator, "allocator")
    if smoke or doc == 0:
        check(row["elapsed_ms"] is None, "unexpected clock")
    else:
        check(0 < row["elapsed_ms"] < 180000, "clock")
    width = 128 + doc*32
    branches = row["branches"]
    check(len(branches) == 4, "branch count")
    for j, branch in enumerate(branches):
        check(0 <= branch["lane"] < workers, "lane")
        m = branch["measure"]
        radius = (6+j)/4
        volume = 10*(width*80 - 16*math.pi*radius**2)
        holes = [(width*(2*k+1)/16, 5+10*j+40*r, radius) for k in range(8) for r in range(2)]
        check(m["valid"] and (m["solids"], m["edges"], m["faces"]) == (1, 60, 22), "topology")
        check(abs(m["volume"] - volume) <= 1e-6, ("volume", doc, j))
        check(all(math.dist(a, b) <= 1e-7 for a, b in zip(holes, m["holes"], strict=True)),
              ("hole locations", doc, j))
        signature = tuple(branch[k] for k in ("brep_sha256", "ports_sha256", "bytes", "port_bytes"))
        check(all(len(bytes.fromhex(h)) == 32 for h in signature[:2]) and min(signature[2:]) > 0,
              "empty branch or invalid hash")
        check(reference.setdefault((doc, j), signature) == signature, ("B-rep or port keys", doc, j))
    check(len({b["brep_sha256"] for b in branches}) == len(branches), "duplicate branch")


def process(exe, workers, docs, reference, *, smoke=False, worker_allocator=False):
    cmd = [exe, FIXTURE, str(workers)]
    if smoke:
        cmd.append("--smoke")
    if worker_allocator:
        cmd.append("--worker-allocator")
    env = dict(os.environ, OPUS_COMPUTE_SLOTS=str(workers))
    data = "".join(f"{i}\n" for i in docs)
    completed = subprocess.run(cmd, input=data, text=True, encoding="utf-8", stdout=subprocess.PIPE,
                               env=env, timeout=180, check=True)
    rows = [json.loads(line) for line in completed.stdout.splitlines()]
    check(len({r["pid"] for r in rows}) == 1, "process changed")
    for doc, row in zip(docs, rows, strict=True):
        inspect(row, doc, workers, reference, smoke=smoke, worker_allocator=worker_allocator)
    return rows


def summary(blocks):
    result = {}
    for doc in DOCS:
        def elapsed(label):
            return [next(row["elapsed_ms"] for row in block["arms"][label] if row["id"] == doc)
                    for block in blocks]
        ref = elapsed("A1")
        stats = {}
        for label in LABELS:
            times = elapsed(label)
            ratios = [a/t for a, t in zip(ref, times, strict=True)]
            stats[label] = dict(ms=interval(times, PLAN), A1_over_arm=interval(ratios, PLAN),
                                blocks=len(ratios), workers=LABELS[label])
            if doc == 1 and label in PLAN["speedup_min"]:
                threshold = PLAN["speedup_min"][label]
                stats[label].update(target=threshold, passed=median(ratios) >= threshold)
        result[f"D{doc}"] = stats
    return result


def replay(record):
    check(record["dirty"] is False and record["plan"] == PLAN, "dirty checkout or changed plan")
    check(record["sha256"][FIXTURE.relative_to(ROOT).as_posix()] == digest(FIXTURE), "model")
    refs = {}
    for index, (block, (labels, docs)) in enumerate(zip(record["blocks"], design(), strict=True)):
        check(block["index"] == index and list(block["arms"]) == labels, "process order")
        for label in labels:
            rows = block["arms"][label]
            check(len({r["pid"] for r in rows}) == 1, "process")
            for doc, row in zip([0, *docs], rows, strict=True):
                inspect(row, doc, LABELS[label], refs)
    check(record["summary"] == summary(record["blocks"]), "statistics mismatch")
    print("verified", len(record["blocks"]), "blocks,", len(DOCS), "timed documents")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", nargs="?", type=Path)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--replay", action="store_true")
    modes.add_argument("--smoke", action="store_true")
    parser.add_argument("--worker-allocator", "--require-local", action="store_true")
    parser.add_argument("--exe", type=Path, default=EXE)
    args = parser.parse_args()
    seals = {name: h for h, name in (line.split(maxsplit=1)
             for line in (SOURCE/"SHA256SUMS").read_text().splitlines())}
    check(digest(FIXTURE) == seals[FIXTURE.name], "M4.6 fixture seal")
    if args.replay:
        check(args.output and not args.worker_allocator, "supply an existing result")
        replay(json.loads(args.output.read_bytes()))
        return
    exe = args.exe.resolve()
    refs = {}
    if args.smoke:
        check(not args.output, "smoke has no file output")
        for workers in PLAN["branch_workers"]:
            process(exe, workers, DOCS, refs, smoke=True, worker_allocator=args.worker_allocator)
        print("verified", len(DOCS), "documents,", len(refs), "branch signatures at", PLAN["branch_workers"])
        return

    check(args.output and not args.output.exists() and args.output.parent.is_dir(), "new file required")
    check(os.name == "nt" and not args.worker_allocator, "Windows stock qualification")
    check(not git("status", "--porcelain"), "require_clean_commit")
    check("OPUS_LOCAL_CUT" not in os.environ, "default local cut")
    check(not any(k.startswith("OPUS_PROBE_") for k in os.environ), "remove diagnostic overrides")
    commit = git("rev-parse", "HEAD")
    dll, = exe.parent.glob("TKernel-*.dll")
    stock = json.loads((ROOT/"evidence/m5.0/controle.json").read_bytes())["variants"]["stock"]["tkernel"]
    check(digest(dll) == stock, "expected M5.0 stock TKernel")
    binary = {p.name: digest(p) for p in (exe, dll)}
    files = git("ls-files", "product", "bench/m51_branches.py", "bench/m51_branches.rs",
                "bench/paired51.py", "bench/audit/criteria/m51.json", "evidence/m4.6/fixtures.json",
                "evidence/m4.6/SHA256SUMS", "evidence/m5.0/controle.json").splitlines()
    report = dict(git_commit=commit, dirty=False, run_id=args.output.stem, plan=PLAN,
                  cpu=os.environ.get("PROCESSOR_IDENTIFIER"), logical_processors=os.cpu_count(),
                  platform=platform.platform(), binary=binary, sha256={k:digest(ROOT/k) for k in files},
                  primary="D1", control="A1/A2", blocks=[])
    start = time.perf_counter()
    for i, (labels, docs) in enumerate(design()):
        block = dict(index=i, preload=pre_load(), arms={})
        for label in labels:
            block["arms"][label] = process(exe, LABELS[label], [0, *docs], refs)
        report["blocks"].append(block)
        print("block", i+1, "verified", flush=True)
    report["duration_s"] = time.perf_counter()-start
    report["summary"] = summary(report["blocks"])
    check(not git("status", "--porcelain") and git("rev-parse", "HEAD") == commit, "checkout changed")
    check(binary == {p.name: digest(p) for p in (exe, dll)}, "binary changed")
    with args.output.open("x", encoding="utf-8", newline="\n") as f:
        json.dump(report, f, allow_nan=False, separators=(",", ":"))
        f.write("\n")
    print(args.output, digest(args.output), report["duration_s"])
    print("D1", report["summary"]["D1"])


if __name__ == "__main__":
    main()
