"""Generate and enforce the audited OCCT source/version binding for E6."""

from argparse import ArgumentParser
from hashlib import sha256
from pathlib import Path
import re
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from phase0.rust_e5.prepare_validation import SOURCE_HASHES, instrument


VERSION = (8, 0, 1)


def version(header):
    text = header.read_text(encoding='utf-8')
    matches = tuple(re.search(rf'^#define OCC_VERSION_{part}\s+(\d+)\s*$', text, re.M)
                    for part in ('MAJOR', 'MINOR', 'MAINTENANCE'))
    actual = tuple(int(match[1]) for match in matches) if all(matches) else ()
    if actual != VERSION or re.search(r'^\s*#define\s+OCC_VERSION_DEVELOPMENT\s+\S+', text, re.M):
        raise ValueError(f'OCCT {actual} cannot build E6. Generate and requalify validation for that version.')


def build_sources(source, sdk, generated, check):
    version(sdk / 'include/Standard_Version.hxx')
    generated.mkdir(parents=True, exist_ok=True)
    for name, expected in SOURCE_HASHES.items():
        raw = (source / name).read_bytes()
        if sha256(raw).hexdigest() != expected:
            raise ValueError(f'Changed official OCCT source {name}. Generate and requalify E6 against it.')
        path = generated / name.replace('BRepCheck_', 'OpusE6')
        edited = instrument(name, raw.decode().replace('\r\n', '\n'))
        edited = edited.replace('OpusE5', 'OpusE6').replace('opus_e5', 'opus_e6')
        notice = '// Opus E6: renamed serial analyzer with cooperative cancellation checkpoints.\n'
        edited = notice + edited
        if check:
            if not path.is_file() or path.read_text(encoding='utf-8') != edited:
                raise ValueError(f'Generated OCCT source out of date or altered: {path.name}.')
        else:
            path.write_text(edited, encoding='utf-8', newline='\n')


if __name__ == '__main__':
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('source', type=Path)
    parser.add_argument('sdk', type=Path)
    parser.add_argument('generated', type=Path)
    parser.add_argument('--check', action='store_true')
    args = parser.parse_args()
    build_sources(args.source, args.sdk, args.generated, args.check)
