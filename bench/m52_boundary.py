"""Verify reference naming and ADR-012 kernel containment on the tracked tree."""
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

NATIVE = (r'\b(?:opus[-_]occt[-_]sys|occt[-_]shim|occt[-_]sys|opencascade)\b'
          r'|\b(?:TopoDS|TopExp|TopAbs|BRep\w*|NCollection|Geom\w*|gp|Standard|Poly|STEPControl)_\w+'
          r'|\b(?:Handle|handle)\s*[(<]\s*(?:Geom|TopoDS|Standard|Poly)_')
EXPORT = (r'\bpub\s+(?:(?:unsafe|async|const|extern)\s+)*(use|type|fn|struct|enum|trait|'
          r'union|static|const|\w+(?=\s*:(?!:)))\b[^;{}]*')
SOURCE_SUFFIXES = ('.rs', '.h', '.hpp', '.hxx', '.c', '.cc', '.cpp', '.cxx')


def use_names(tree, prefix=()):
    """Expand Rust use groups, including self and as-renames."""
    if "{" not in tree:
        path, _, name = tree.partition(" as ")
        parts = prefix + tuple(re.findall(r'\w+|\*', path))
        if parts and parts[-1] == "self":
            parts = parts[:-1]
        if parts:
            yield parts, name.strip() or parts[-1]
        return
    root, group = tree.split("{", 1)
    prefix += tuple(re.findall(r'\w+', root))
    start = depth = 0
    for i, char in enumerate(group):
        if depth == 0 and char in ",}":
            item = group[start:i].strip()
            if item:
                yield from use_names(item, prefix)
            if char == "}":
                return
            start = i + 1
        depth += int(char == "{") - int(char == "}")


def aliases(source, roots):
    # Collect to a fixed point. Rust imports need not precede the interface.
    names = set(roots)
    imports = []
    for m in re.finditer(r'\b(?:use|extern\s+crate)\s+([^;]+);', source):
        imports.extend(use_names(" ".join(m[1].split())))
    links = [(set(parts), name) for parts, name in imports if name != "_"]
    links.extend((set(re.findall(r'\w+', m[2])), m[1]) for m in re.finditer(
        r'\btype\s+(\w+)[^;={}]*=\s*([^;{}]+);', source))
    while True:
        found = {name for deps, name in links if deps & names}
        if found <= names:
            return names
        names |= found


def block_end(source, start):
    depth = 0
    for i in range(start, len(source)):
        depth += int(source[i] == "{") - int(source[i] == "}")
        if not depth:
            return i
    raise ValueError(f"unclosed Rust block at {start}")


def public_items(source):
    # Public methods of private worker structs do not cross the crate boundary.
    hidden = set(re.findall(r'\b(?:struct|enum|union)\s+(\w+)', source))
    hidden -= set(re.findall(r'\bpub\s+(?:struct|enum|union)\s+(\w+)', source))
    internal = []
    for m in re.finditer(r'\bimpl\s*([^{};]+)\{', source):
        header = m[1]
        target = header.split(" for ")[-1]
        if re.match(r'\s*(?:<[^>]*>\s*)?(?:' + '|'.join(sorted(hidden)) + r')\b', target) and hidden:
            internal.append((m.end(), block_end(source, m.end()-1)))
        elif " for " in header:
            yield m.start(), header
    for m in re.finditer(EXPORT, source):
        if any(lo <= m.start() < hi for lo, hi in internal):
            continue
        if m[1] == "use":
            yield m.start(), source[m.start():source.index(";", m.start())]
            continue
        if m[1] in ("static", "const"):
            # Only the exposed type matters. A private initializer can call native code.
            yield m.start(), m[0].partition("=")[0]
            continue
        yield m.start(), m[0]
        if m[1] in ("enum", "trait") and source[m.end():m.end()+1] == "{":
            end = block_end(source, m.end())
            yield m.end(), source[m.end():end]


def kernel_hits(path, source, roots=("opus_occt_sys",)):
    if path == 'product/Cargo.toml' or path.startswith('product/kernel/occt-sys/'):
        return []
    if not path.startswith('product/kernel/'):
        return [[path, source.count('\n', 0, m.start()) + 1, m.group()]
                for m in re.finditer(NATIVE, source)]
    if not path.endswith('.rs'):
        return []
    # Lexical guard on handwritten source. It does not expand Rust macros.
    cleaned = re.sub(r'//[^\n]*|/\*.*?\*/|"(?:\\.|[^"\\])*"',
                     lambda m: re.sub(r'[^\n]', ' ', m[0]), source, flags=re.DOTALL)
    names = aliases(cleaned, roots)
    hits = []
    if "*" in names:
        hits.append([path, 1, "wildcard import from native crate"])
    for pos, item in public_items(cleaned):
        leaks = sorted(names.intersection(re.findall(r'\w+', item)))
        if leaks:
            hits.append([path, source.count('\n', 0, pos) + 1, ", ".join(leaks)])
    return hits


def negative_checks():
    lib = 'product/kernel/src/lib.rs'
    probes = [
        ('product/features/src/lib.rs', 'use opus_occt_sys as native;'),
        ('product/scheduler/Cargo.toml', 'alias={package="opus-occt-sys"}'),
        ('product/cli/adapter.hxx', 'void show(const TopoDS_Shape&);'),
        (lib, 'pub use\n opus_occt_sys::worker::WorkerStats;'),
        (lib, 'use opus_occt_sys as native; pub fn f() -> native::part::Shape {}'),
        (lib, 'use opus_occt_sys::part::{self, Shape as Raw}; pub struct Bad { pub shape: Raw }'),
        (lib, 'use opus_occt_sys::part::{self, Shape}; type X = Shape; pub type Y = X;'),
        (lib, 'use opus_occt_sys as sys; use sys::part as p; pub enum E { Raw(p::Shape) }'),
        (lib, 'use opus_occt_sys::part::{Shape as S}; pub trait T { fn a(&self) -> S; }'),
        (lib, 'use opus_occt_sys::Error as Err; impl From<Err> for KernelError {}'),
        (lib, 'impl From<opus_occt_sys::Error> for KernelError {}'),
        (lib, 'use opus_occt_sys::part::*; pub fn leak() -> Shape {}'),
    ]
    detected = [path for path, snippet in probes if kernel_hits(path, snippet)]
    if len(detected) != len(probes):
        raise ValueError("missed kernel boundary leak", [s for p, s in probes if not kernel_hits(p, s)])
    if not kernel_hits(lib, 'pub use vendor::Shape;', ("vendor",)):
        raise ValueError("missed crate rename")
    private = ('use opus_occt_sys::part::Shape as S; pub struct Body { shape: S } '
               'pub static SIZE: usize = opus_occt_sys::size(); '
               'pub(crate) struct Hidden(S); impl Hidden { pub fn raw(&self) -> &S { &self.0 } }')
    if kernel_hits(lib, private):
        raise ValueError("private implementation is not a public leak")
    return detected


def git(*args):
    return subprocess.check_output(["git", *args], cwd=ROOT, text=True, encoding="utf8").strip()


def inspect():
    paths = git("ls-files", "product").splitlines()
    files = [p for p in paths if p.startswith(SHIM + "/") or
             p.endswith(SOURCE_SUFFIXES) or p.endswith('/Cargo.toml')]
    if not any(p.endswith("/topology.hxx") for p in files):
        raise ValueError("untracked or missing topology source")
    hits = []
    hashes = {}
    roots = {"opus_occt_sys"}
    manifest = (ROOT / "product/kernel/Cargo.toml").read_text(encoding="utf-8")
    roots.update(key.replace("-", "_") for key in re.findall(
        r'''(?m)^([\w-]+)\s*=\s*\{[^}]*package\s*=\s*['"]opus-occt-sys['"]''', manifest))
    for path in files:
        source = (ROOT / path).read_bytes()
        hashes[path] = hashlib.sha256(source).hexdigest()
        hits.extend(kernel_hits(path, source.decode("utf8"), roots))
        pattern = FORBIDDEN if path.startswith(SHIM + "/") else ENUM
        for line, text in enumerate(source.decode("utf8").splitlines(), 1):
            if re.search(pattern, text):
                hits.append([path, line, text])
    return {"shim_pattern": FORBIDDEN, "rust_pattern": ENUM,
            "native_pattern": NATIVE, "kernel_export_pattern": EXPORT,
            "negative_checks": negative_checks(), "sha256": hashes, "matches": hits}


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
