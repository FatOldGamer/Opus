"""Keep cancellable STEP properties on the pinned OCCT algorithms."""

from argparse import ArgumentParser
from hashlib import sha256
from pathlib import Path
import re


SOURCE_HASHES = {
    'BRepBndLib.hxx': 'e4b5fe5b691e9669c51c06dac9d40b05b4129b5f25085e39e69fd9597a813c8c',
    'BRepBndLib.cxx': '6b4985eb864a1f1a1783d831d7cf6529579530d9a761859a9c3d88e7cc9d7b7f',
    'BRepGProp.hxx': 'f7064074d856a469c112726afd47bf7be689a48c1896162f59ac1349d80466a2',
    'BRepGProp.cxx': '13933a2f7545aa80fa92fdf4d339652e314eb58631f8b51f51a7b15570aa8ba7',
}
CHECKPOINT = 'opus_step_property_checkpoint'


def insert_checkpoints(text, start, end, expected):
    head, body = text.split(start, 1)
    body, tail = body.split(end, 1)
    # All selected explorers retain the pinned traversal and integration order.
    loop = r'(^( +)for \([^\n]*\bex2?\.More\(\)[^\n]*\n +\{)'
    body, count = re.subn(loop, rf'\1\n\2  {CHECKPOINT}();', body, flags=re.MULTILINE)
    if count != expected:
        raise ValueError(f'Expected {expected} OCCT property loops, found {count}')
    return head + start + body + end + tail


def build_sources(source, output, check):
    output.mkdir(parents=True, exist_ok=True)
    for name, digest in SOURCE_HASHES.items():
        stem = Path(name).stem
        data = (source / stem / name).read_bytes()
        if sha256(data).hexdigest() != digest:
            raise ValueError(f'Requalify the cancellable properties against the changed OCCT source {name}')
        text = data.decode('utf-8').replace('\r\n', '\n')
        # Rename standalone identifiers and the private header, not other OCCT types.
        text = re.sub(rf'\b{stem}\b', f'Opus{stem}', text)
        if name.endswith('.hxx'):
            text = text.replace('Standard_EXPORT ', '')
        elif stem == 'BRepBndLib':
            text = insert_checkpoints(text, 'void OpusBRepBndLib::AddOptimal(', '\n// function : CanUseEdges', 5)
        else:
            text = insert_checkpoints(text, 'static gp_Pnt roughBaryCenter(',
                                      'void OpusBRepGProp::LinearProperties(', 2)
            text = insert_checkpoints(text, 'static double volumePropertiesFaces(',
                                      'static double volumeProperties(', 1)
            text = insert_checkpoints(text, 'static double surfaceProperties(',
                                      'void OpusBRepGProp::SurfaceProperties(', 1)
        if name.endswith('.cxx'):
            text = f'void {CHECKPOINT}();\n\n' + text
        target = output / f'Opus{name}'
        if check:
            if target.read_text(encoding='utf-8') != text:
                raise ValueError(f'Generated OCCT properties out of date: {target}')
        else:
            target.write_text(text, encoding='utf-8', newline='\n')


if __name__ == '__main__':
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('source', type=Path)
    parser.add_argument('output', type=Path)
    parser.add_argument('--check', action='store_true')
    args = parser.parse_args()
    build_sources(args.source, args.output, args.check)
