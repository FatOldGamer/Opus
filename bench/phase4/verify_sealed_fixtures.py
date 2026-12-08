"""Verify Git checkout bytes against the audit and native drawing seals."""

import argparse
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import subprocess
import sys


FIXTURE = Path("phase4/live-fixtures/assembly-large")
DRAWING_DIR = Path("phase4/large-final/drawing")
DRAWING = DRAWING_DIR / "build-000001/assembly-drawing.idw"
PLAN = Path("phase4/data/drawing/protocol.json")
BASELINE_MANIFEST = DRAWING_DIR / "qualification-baseline.json"
QUALIFIED_PROTOCOL = DRAWING_DIR / "qualification-optimization/sheets-03/protocol.json"
SOURCE_PATHS = {
    "drawing": DRAWING,
    "plan": PLAN,
    "bolt": FIXTURE / "parts/bolt-0000.ipt",
    "assembly": FIXTURE / "drawing-source.iam",
    "fixture": FIXTURE / "fixture.json",
    "canonical_assembly": FIXTURE / "assembly.iam",
    "drawing_inventory": FIXTURE / "state/drawing-inventory.json",
    "drawing_source_binding": FIXTURE / "state/drawing-source-binding.json",
}
BASELINE_ROLES = ("native_receipt", "build_receipt", "parity_proof")
CHECKSUM_LINE = re.compile(r"([0-9a-f]{64}) [ *](.+)")
SHA256 = re.compile(r"[0-9a-f]{64}")


def json_file(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def file_hash(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def relative_path(name):
    path = PurePosixPath(name.replace("\\", "/"))
    if path.is_absolute() or ":" in name or ".." in path.parts or not path.parts:
        raise ValueError(f"Ongeldig pad in het zegel: {name}")
    return Path(*path.parts)


def measure_pins(root):
    result = {}
    manifests = sorted((root / "audit").glob("SHA256SUMS*"))
    manifests += sorted((root / "audit/results").glob("SHA256SUMS*"))
    if not manifests:
        raise ValueError("Er zijn geen auditmanifesten met SHA-256 gevonden.")
    for manifest in manifests:
        for line in manifest.read_text(encoding="utf-8-sig").splitlines():
            match = CHECKSUM_LINE.fullmatch(line)
            if match is None:
                raise ValueError(f"Ongeldige SHA-256-regel in {manifest.name}: {line}")
            digest, name = match.groups()
            path = relative_path(name)
            if path.parts[0] != "audit":
                path = manifest.parent.relative_to(root) / path
            if result.setdefault(path, digest) != digest:
                raise ValueError(f"Verschillende zegels voor {path.as_posix()}")
    return result


def drawing_pins(root):
    manifest = json_file(root / BASELINE_MANIFEST)
    if manifest["schema"] != "opus.phase4.drawing-qualification-baseline.v1":
        raise ValueError("Onbekend formaat voor het uitgangsmanifest van de tekening.")
    artifacts = {
        DRAWING_DIR / relative_path(manifest[role]): manifest["artifact_sha256"][role]
        for role in BASELINE_ROLES
    }
    native_receipt = DRAWING_DIR / relative_path(manifest["native_receipt"])
    receipt = json_file(root / native_receipt)
    source_hashes = receipt["source_sha256"]
    closure_hash = receipt["report"]["native_top_inventory"]["closure_sha256"]
    if set(source_hashes) != set(SOURCE_PATHS):
        raise ValueError("De vastgelegde bronrollen wijken af van het tekencontract.")
    fingerprints = json_file(root / QUALIFIED_PROTOCOL)["fingerprints"]
    expected = fingerprints["inventor_sources_by_role"].copy()
    artifacts[BASELINE_MANIFEST] = expected.pop("pinned_baseline_manifest")
    if expected != source_hashes or fingerprints["inventor_closure"] != closure_hash:
        raise ValueError("Het kwalificatieprotocol wijst naar een andere native fixture.")
    for digest in (*source_hashes.values(), *artifacts.values(), closure_hash):
        if not isinstance(digest, str) or not SHA256.fullmatch(digest):
            raise ValueError("Ongeldige SHA-256 in het uitgangsbewijs van de tekening.")
    return artifacts, source_hashes, closure_hash


def verify_hashes(root, pins):
    failures = []
    for path, digest in sorted(pins.items()):
        try:
            actual = file_hash(root / path)
        except OSError as error:
            failures.append(f"{path.as_posix()}: {error}")
            continue
        if actual != digest:
            failures.append(f"{path.as_posix()}: verwacht {digest}, gevonden {actual}")
    if failures:
        raise ValueError("\n".join(failures))


def text_attributes(root, paths):
    names = sorted({path.as_posix() for path in paths})
    if not names:
        return {}
    request = ("\0".join(names) + "\0").encode("utf-8")
    response = subprocess.run(
        ["git", "check-attr", "-z", "--stdin", "text"], cwd=root,
        input=request, capture_output=True, check=True,
    ).stdout.decode("utf-8").split("\0")
    if response[-1] != "" or len(response) != 3 * len(names) + 1:
        raise ValueError("Git gaf onvolledige attributen terug.")
    found = {name: value for name, attr, value in zip(response[0::3], response[1::3], response[2::3])
             if attr == "text"}
    if set(found) != set(names):
        raise ValueError("Git gaf attributen voor andere bestandspaden terug.")
    return found


def verify_attributes(root, paths):
    violations = [f"{name}: text={value}" for name, value in text_attributes(root, paths).items()
                  if value != "unset"]
    if violations:
        raise ValueError("Verzegelde bestanden missen het attribuut -text:\n" + "\n".join(violations))


def verify_drawing(root, artifacts, source_hashes, closure_hash):
    # Use the same independent bytes and closure check as production admission.
    # Import from the tested checkout rather than the checkout supplying this command.
    sys.path.insert(0, str(root))
    from phase4.paired_native import _drawing_closure

    verify_hashes(root, artifacts)
    sources = {role: root / path for role, path in SOURCE_PATHS.items()}
    closure = _drawing_closure(root / FIXTURE, sources, source_hashes)
    if closure["closure_sha256"] != closure_hash:
        raise ValueError(f"Native fixturezegel wijkt af: {closure['closure_sha256']}")
    return {
        FIXTURE / path
        for name in closure["files"]
        for path in (relative_path(name), Path("state") / relative_path(name).with_suffix(".json"))
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path.cwd())
    args = parser.parse_args()
    root = args.root.resolve()
    try:
        audit = measure_pins(root)
        artifacts, sources, closure_hash = drawing_pins(root)
        paths = set(audit) | set(artifacts) | set(SOURCE_PATHS.values())
        verify_attributes(root, paths)
        verify_hashes(root, audit)
        native_members = verify_drawing(root, artifacts, sources, closure_hash)
        verify_attributes(root, native_members)
    except (OSError, ValueError, TypeError, KeyError, subprocess.CalledProcessError) as error:
        parser.exit(1, f"{error}\n")
    print(f"{len(paths | native_members)} bestanden geregistreerd en byte-exact. Native fixturezegel {closure_hash}.")


if __name__ == "__main__":
    main()
