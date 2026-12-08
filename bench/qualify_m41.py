"""Qualify the M4.1 release binary and both protocol routes in a clean checkout."""
import argparse
import hashlib
from importlib.metadata import version
import json
from pathlib import Path
import platform
import subprocess
import sys
import sysconfig
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'legacy'))

from contracts.run import rust_binary
from phase0.verify import native_brep


def digest(data):
    return hashlib.sha256(data).hexdigest()


def require(value, message):
    if not value:
        raise ValueError(message)


def main(supported=(), extra_check=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path, help='new directory outside the tracked tree')
    out = parser.parse_args().output.resolve()
    git = lambda *args: subprocess.check_output(['git', *args], cwd=ROOT, text=True).strip()
    require(not git('status', '--porcelain'), 'A formal qualification requires a clean checkout')
    commit = git('rev-parse', 'HEAD')
    out.mkdir(parents=True, exist_ok=False)
    ids = [f'{p.parents[1].name}/{p.stem}' for p in sorted((ROOT/'contracts').glob('C??/cases/*.json'))]
    require(len(ids) == len(set(ids)) == 67, 'Wrong milestone corpus')
    keys = ('case_sha256', 'expected_sha256')
    inputs = []
    summary = {}
    for adapter, code in [('legacy', 1), ('rust', 3)]:
        path = out / f'{adapter}.json'
        command = [sys.executable, '-B', str(ROOT/'contracts/run.py'), '--adapter', adapter, '--out', str(path)]
        actual = subprocess.run(command, cwd=ROOT).returncode
        require(actual == code, f'{adapter} exit {actual}, expected {code}')
        report = json.loads(path.read_bytes())
        require(report['git_commit'] == commit and report['dirty'] is False, 'Source changed during run')
        rows = [r for g in report['contracts'].values() for r in g['cases']]
        require([r['id'] for r in rows] == ids, f'{adapter}: replies differ from corpus')
        inputs.append([(r['id'], *(r[k] for k in keys)) for r in rows])
        if adapter == 'rust':
            def implemented_case(row):
                return row['id'] in supported or row['id'][:3] in supported
            implemented = [r for r in rows if implemented_case(r)]
            remaining = [r for r in rows if not implemented_case(r)]
            require(all(r['passed'] and 'observed' in r and 'error' not in r and not r['differences']
                        for r in implemented), f"Failed implementation: {[r['id'] for r in implemented if not r['passed']]}")
            require(all(r.get('error') == {'type':'unsupported'} and r.get('status') == 'unsupported'
                        and r['passed'] is False and 'observed' not in r and not r['differences']
                        for r in remaining), 'Invalid unsupported reply')
            require(report['counts'] == {'passed':len(implemented),'failed':0,'unsupported':len(remaining)}
                    and report['passed'] is False, 'Incorrect unsupported accounting')
        else:
            registered = {r['id'] for r in json.loads((ROOT/'contracts/deviations/legacy.json').read_bytes())}
            failures = {r['id'] for r in rows if not r['passed']}
            require(failures == registered and report['counts'] == {'passed':62,'failed':5,'unsupported':0},
                    f'Legacy discrepancies changed: {failures ^ registered}')
        summary[adapter] = {'answers':len(rows), **report['counts'], 'exit':actual,
                            'registered_failures':report['registered_failures']}
    require(inputs[0] == inputs[1], 'The adapters received different input or oracle files')
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    boxes = []
    executable = rust_binary()
    for i, dims in enumerate([(10, 20, 30), (7.25, 11.5, 19.75)], 1):
        legacy = native_brep(SimpleNamespace(shape=BRepPrimAPI_MakeBox(*dims).Shape()))
        (out/f'box-{i}-legacy.brep').write_bytes(legacy)
        path = out/f'box-{i}-rust.brep'
        reported = subprocess.check_output([executable, '--box-brep', *map(str,dims), path], text=True).strip()
        rust = path.read_bytes()
        same = legacy == rust and bool(legacy)
        boxes.append({'dimensions_mm':dims, 'legacy_bytes':len(legacy), 'rust_bytes':len(rust),
                      'legacy_sha256':digest(legacy), 'rust_sha256':digest(rust),
                      'adapter_reported_sha256':reported, 'byte_equal':same})
        require(same and reported == digest(rust), f'Different B-rep on box {i}')
    require(boxes[0]['rust_sha256'] != boxes[1]['rust_sha256'], 'Dimension control failed')
    dlls = Path(sysconfig.get_paths()['purelib'])/'cadquery_ocp_novtk.libs'
    extra = extra_check(executable, out, commit) if extra_check else {}
    require(not git('status', '--porcelain'), 'Source tree changed')
    record = {'git_commit':commit, 'dirty':False, 'platform':platform.platform(),
              'rustc':subprocess.check_output(['rustc','--version'], text=True).strip(),
              'adapter_sha256':digest(executable.read_bytes()), 'ocp_wheel':version('cadquery-ocp-novtk'),
              'kernel_dll_sha256':{p.name:digest(p.read_bytes()) for p in sorted(dlls.glob('TK*.dll'))},
              'boxes':boxes, 'adapters':summary, **extra}
    (out/'qualification.json').write_text(json.dumps(record, indent=2)+'\n', encoding='utf8', newline='\n')
    sums = ''.join(f'{digest(p.read_bytes())}  {p.name}\n' for p in sorted(out.iterdir()))
    (out/'SHA256SUMS').write_text(sums, encoding='ascii', newline='\n')
    for name, result in summary.items():
        print(name, {k:v for k,v in result.items() if k != 'registered_failures'})
    for box in boxes:
        print(box['dimensions_mm'], box['rust_sha256'], box['rust_bytes'])


if __name__ == '__main__':
    main()
