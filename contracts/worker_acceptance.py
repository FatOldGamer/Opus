"""Qualify one drop-in kernel executable with the unchanged 67-case client.

Run from a clean checkout after the normal release build. Only run trusted
executables. The copied adapter cannot accidentally reach a second worker.
"""
import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import subprocess as sp
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
SUFFIX = ".exe" if os.name == "nt" else ""
WORKER = "opus-kernel-worker" + SUFFIX
CLIENT = "opus-contract-adapter" + SUFFIX
CONTRACTS = ROOT / "contracts"
POLICY = CONTRACTS / "deviations" / "worker-2.1.json"


def git(*args):
    return sp.check_output(["git", *args], cwd=ROOT, text=True, encoding="utf-8").strip()


def require(condition, message):
    if not condition:
        raise ValueError(message)


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def classify(report, rules):
    rows = [r for g in report["contracts"].values() for r in g["cases"]]
    require(len(rows) == len({x["id"] for x in rows}) == rules["answers"], "coverage")
    unsupported = sorted(r["id"] for r in rows if r.get("status") == "unsupported")
    failed = sorted(r["id"] for r in rows if not r["passed"] and r["id"] not in unsupported)
    extra = sorted(set(unsupported)-set(rules["unsupported"]))
    return dict(passed=sum(r["passed"] for r in rows), failed=failed, unsupported=unsupported,
                unexpected_unsupported=extra, registered=report["registered_failures"],
                profile_accepted=not failed and not extra,
                all_implemented=not unsupported and not failed)


def run(directory, binary, target):
    rev = git("rev-parse","HEAD")
    require(not git("status","--porcelain") and not directory.exists(), "clean checkout and new output")
    rules = json.loads(POLICY.read_bytes())
    sources = {p:digest(ROOT/p) for p in git("ls-files","contracts","product").splitlines()}
    directory.mkdir(parents=True)
    with tempfile.TemporaryDirectory() as tmp:
        release = Path(tmp)/"release"
        release.mkdir()
        shutil.copy2(target/CLIENT,release/CLIENT)
        shutil.copy2(binary,release/WORKER)
        for lib in target.glob("*.dll"):
            shutil.copy2(lib,release/lib.name)
        deployed = {p.name:digest(p) for p in release.iterdir()}
        require(deployed[WORKER]==digest(binary) and deployed[CLIENT]==digest(target/CLIENT),"deployment")
        checks = {}
        for case, flags in [("actual",[]),("injected",["--inject-volume-error"])]:
            out=directory/(case+".json")
            result=sp.run([sys.executable,"-B",CONTRACTS/"run.py","--adapter","rust","--out",out,*flags],
                cwd=ROOT,env={**os.environ,"CARGO_TARGET_DIR":tmp,"OPUS_COMPUTE_SLOTS":"1"})
            report=json.loads(out.read_bytes())
            require(report["git_commit"]==rev and not report["dirty"] and report["seed"]==1729,
                    "changed git state or seed")
            summary=classify(report,rules)
            checks[case]=dict(**summary,sha256=digest(out),returncode=result.returncode)
        files = {p.name:digest(p) for p in release.iterdir()}
        require(files==deployed,"changed worker")
    require(not git("status","--porcelain") and git("rev-parse","HEAD")==rev
            and all(digest(ROOT/name)==value for name,value in sources.items()),"changed inputs")
    positive=checks["actual"]
    negative=checks["injected"]
    success=(positive["profile_accepted"] and positive["returncode"] in (0,3)
             and negative["failed"]==["C03/plate"] and negative["returncode"]==1
             and negative["unsupported"]==positive["unsupported"])
    result=dict(git_commit=rev,dirty=False,run_id=directory.name,passed=success,tests=checks,
                policy=rules,inputs=sources,programs=deployed)
    with (directory/"summary.json").open("x",encoding="utf-8",newline="\n") as f:
        json.dump(result,f,indent=2,allow_nan=False)
        f.write("\n")
    print(json.dumps(checks))
    require(success,"conformance failure")


if __name__=="__main__":
    cli=argparse.ArgumentParser(description=__doc__)
    cli.add_argument("out",type=Path)
    cli.add_argument("--target",type=Path,default=ROOT/"product/target/release")
    cli.add_argument("--worker",type=Path)
    args=cli.parse_args()
    run(args.out.resolve(),(args.worker or args.target/WORKER).resolve(),args.target.resolve())
