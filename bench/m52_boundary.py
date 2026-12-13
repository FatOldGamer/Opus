"""Verify the M5.2 language boundary and archive all inspected source hashes."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import subprocess

ROOT = Path(__file__).resolve().parents[1]
SHIM = "product/kernel/occt-shim"
FORBIDDEN = (r'(?i)front_bottom|rear_top|front_top|frontbottom|reartop|\bopus_ports\b'
             r'|\brefs\b|"(?:face|edge|top|bottom|start|end|swept)(?::|")|→')
ENUM = r'\b(?:enum\s+Edge|Edge::(?:FrontBottom|RearTop)|opus_ports)\b'


def git(*args):
    return subprocess.check_output(["git", *args], cwd=ROOT, text=True, encoding="utf8").strip()


def inspect():
    paths = git("ls-files", "product").splitlines()
    files = [p for p in paths if p.startswith(SHIM + "/") or p.endswith(".rs")]
    if not any(p.endswith("/topology.hxx") for p in files):
        raise ValueError("untracked or missing topology source")
    hits = []
    hashes = {}
    for path in files:
        source = (ROOT / path).read_bytes()
        hashes[path] = hashlib.sha256(source).hexdigest()
        pattern = FORBIDDEN if path.startswith(SHIM + "/") else ENUM
        for line, text in enumerate(source.decode("utf8").splitlines(), 1):
            if re.search(pattern, text):
                hits.append([path, line, text])
    return {"shim_pattern": FORBIDDEN, "rust_pattern": ENUM, "sha256": hashes, "matches": hits}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("out", type=Path)
    args = parser.parse_args()
    revision = git("rev-parse", "HEAD")
    if git("status", "--porcelain"):
        raise ValueError("require_clean_commit")
    result = inspect()
    if git("status", "--porcelain") or revision != git("rev-parse", "HEAD"):
        raise ValueError("source changed")
    with args.out.open("x", encoding="utf8", newline="\n") as out:
        json.dump(dict(git_commit=revision, dirty=False, **result), out, indent=2)
        out.write("\n")
    print(len(result["sha256"]), "files,", len(result["matches"]), "matches")
    if result["matches"]:
        raise ValueError(result["matches"])
