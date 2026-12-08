"""Reconstruct the original tracked prototype layout in a new directory."""
from pathlib import Path
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]


def main(destination):
    target = Path(destination).resolve()
    if target.is_relative_to(ROOT):
        raise ValueError('Gebruik een nieuw pad buiten deze checkout')
    names = subprocess.check_output(['git', 'ls-tree', '-rz', '--name-only', 'prototype/eind-python'], cwd=ROOT)
    sources = []
    for raw in names.split(b'\0'):
        if not raw:
            continue
        name = Path(raw.decode())
        roots = [ROOT / s for s in ('legacy', 'bench', 'evidence/store', 'evidence', '')]
        src = next((base / name for base in roots if (base / name).is_file()), None)
        if src is None:
            raise FileNotFoundError(name)
        sources.append((src, target / name))
    target.mkdir(parents=True, exist_ok=False)
    for src, dst in sources:
        dst.parent.mkdir(parents=True, exist_ok=True)
        if dst.name in ('.gitattributes', '.gitignore') and dst.parent == target:
            payload = subprocess.check_output(['git', 'show', 'prototype/eind-python:' + dst.name], cwd=ROOT)
            dst.write_bytes(payload)
        else:
            shutil.copyfile(src, dst)


if __name__ == '__main__':
    main(sys.argv[1])
