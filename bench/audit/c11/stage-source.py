"""Materialize the isolated C11 native source tree without editing Opus source."""

from hashlib import sha256
import json
from pathlib import Path


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
SOURCE = ROOT / 'phase0/native_threads'
DESTINATION = HERE / 'src'


def stage():
    parents = sorted(path for path in SOURCE.iterdir()
                     if path.is_file() and (path.suffix == '.hpp' or path.name in ('CMakeLists.txt', 'main.cpp')))
    for path in parents:
        if path.name != 'main.cpp':
            continue
        original = path.read_text(encoding='utf-8')
        include = '#include "c8_probe.hpp"'
        next_case = '        if (command == "--c8-measure") {'
        if original.count(include) != 1 or original.count(next_case) != 1:
            raise RuntimeError('Expected C8 integration points are absent from this native source')
        updated = original.replace(include, include + '\n#include "c11_probe.hpp"').replace(
            next_case, '        if (command == "--c11-measure") {\n'
                       '            return opus_c11_probe::run(argc, argv);\n'
                       '        }\n' + next_case)
        break
    else:
        raise RuntimeError('No native driver found')

    DESTINATION.mkdir(exist_ok=False)
    for path in parents:
        target = DESTINATION / path.name
        if path.name == 'main.cpp':
            target.write_text(updated, encoding='utf-8', newline='\n')
        else:
            target.write_bytes(path.read_bytes())
    (DESTINATION / 'c11_probe.hpp').write_bytes((HERE / 'c11_probe.hpp').read_bytes())
    sources = {path.name: sha256(path.read_bytes()).hexdigest() for path in sorted(DESTINATION.iterdir())}
    (HERE / 'source-manifest.json').write_text(json.dumps(sources, indent=2) + '\n', encoding='utf-8')


if __name__ == '__main__':
    stage()
