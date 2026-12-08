"""Generate serial OCCT 8.0.1 validation variants with cooperative checkpoints."""

from argparse import ArgumentParser
from hashlib import sha256
from pathlib import Path
import re


SOURCE_HASHES = {
    'BRepCheck_Analyzer.hxx': '193f4ba62d6c504836251f9253e6dedda592055da4155349a5a469424285a7a6',
    'BRepCheck_Analyzer.cxx': '21c8215f25b7966de5c131f357cbd37d29ded95c1655024d5017871aeb4a5f7d',
    'BRepCheck_Face.hxx': 'cc70257333a53e4d500f8ed550ff2443dc9ef3953c7e2bce9b3737cbc64820f0',
    'BRepCheck_Face.cxx': 'b6ebf3f92d932afa710236cf4a491275489c6f158b1701665f670cd396234d74',
}
SYMBOLS = (('BRepCheck_Analyzer', 'OpusE5Analyzer'), ('BRepCheck_Face', 'OpusE5Face'),
           ('BRepCheck_ParallelAnalyzer', 'OpusE5SequentialRunner'))
CHECK = 'opus_e5_validation_checkpoint();'


def insert_start(text, signature):
    if text.count(signature + '\n{') != 1:
        raise ValueError(f'Unexpected OCCT function signature {signature}')
    return text.replace(signature + '\n{', signature + '\n{\n  ' + CHECK, 1)


def instrument(name, text):
    for before, after in SYMBOLS:
        text = text.replace(before, after)
    if name.endswith('.hxx'):
        text = text.replace('Standard_EXPORT ', '')
        if 'Face' in name:
            text = text.replace('  DEFINE_STANDARD_RTTIEXT(OpusE5Face, BRepCheck_Result)\n', '')
        else:
            text = text.replace('const bool          theIsParallel = false,\n                     ', '')
            text = text.replace('myIsParallel(theIsParallel)', 'myIsParallel(false)')
            text = text.replace('  void SetParallel(const bool theIsParallel) { myIsParallel = theIsParallel; }\n', '')
        return text

    text = 'void opus_e5_validation_checkpoint();\n\n' + text
    text, loops = re.subn(r'(?m)^([ ]*for \([^\n]*\n([ ]*)\{)$', r'\1\n\2  ' + CHECK, text)
    if loops < 8:
        raise ValueError(f'Cannot add enough checkpoint loops in {name}')
    if 'Face' in name:
        text = text.replace('IMPLEMENT_STANDARD_RTTIEXT(OpusE5Face, BRepCheck_Result)\n', '')
        for operation in ('IntersectWires', 'ClassifyWires', 'OrientationOfWires'):
            text = insert_start(text, f'BRepCheck_Status OpusE5Face::{operation}(const bool Update)')
    else:
        text, locks = re.subn(
            r'(?m)^[ ]*std::unique_lock<std::mutex> aLock\(.*myMutex.*\);\n'
            r'[ ]*if \(.*->IsParallel\(\)\)\n[ ]*\{\n[ ]*aLock.lock\(\);\n[ ]*\}\n', '', text)
        if locks != 2:
            raise ValueError('The serial validation runner cannot use SDK-private lock members')
        text = re.sub(r'occ::down_cast<OpusE5Face>\((\w+)\)', r'static_cast<OpusE5Face*>(\1.get())', text)
        text = re.sub(r'const occ::handle<OpusE5Face>([ ]+aFaceRes)', r'auto*\1', text)
        text = insert_start(text, 'void OpusE5Analyzer::Put(const TopoDS_Shape& theShape, const bool B)')
        text = insert_start(text, 'bool OpusE5Analyzer::IsValid(const TopoDS_Shape& S) const')
        text = text.replace('    for (int aShapeIter = myArray[theVectorIndex].Lower();', '    ' + CHECK
                            + '\n    for (int aShapeIter = myArray[theVectorIndex].Lower();')
        text = text.replace('      const TopoDS_Shape&                  aShape', '      ' + CHECK
                            + '\n      const TopoDS_Shape&                  aShape')
        text = text.replace('  OSD_Parallel::For(0, aArrayOfArray.Length(), aParallelAnalyzer, !myIsParallel);',
                            '  for (int index = 0; index < aArrayOfArray.Length(); ++index)\n  {\n    '
                            + CHECK + '\n    aParallelAnalyzer(index);\n  }')
    return text


def generate(source, output):
    output.mkdir(parents=True, exist_ok=True)
    for name, expected in SOURCE_HASHES.items():
        raw = (source / name).read_bytes()
        if sha256(raw).hexdigest() != expected:
            raise ValueError(f'{name} does not match the pinned OCCT source tag V8_0_1')
        replacement = name.replace('BRepCheck_', 'OpusE5')
        text = instrument(name, raw.decode().replace('\r\n', '\n'))
        (output / replacement).write_text(text, encoding='utf-8')


if __name__ == '__main__':
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('source', type=Path)
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    generate(args.source, args.output)
