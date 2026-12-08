"""Qualify geometry against the sealed C03/C04 oracles; digest equality is diagnostic."""
import json
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch

from qualify_m41 import ROOT, digest, main, native_brep, require
from qualify_m42 import verify_files

# Import the unchanged protocol translator exactly as in the legacy subprocess.
sys.path.insert(0, str(ROOT/'contracts/adapters'))
import legacy as prototype


def legacy_trace(case, temp):
    """Observe the native result immediately after each real evaluation/measurement."""
    records = []
    document = 'document' in case
    module, name = (prototype.model, 'evaluate') if document else (prototype.features, 'measure')
    original = getattr(module, name)

    def capture(*args, **kwargs):
        result = original(*args, **kwargs)
        stage = result.stage if document else args[0]
        data = native_brep(stage)
        records.append({'sha256':digest(data), 'bytes':len(data)})
        return result

    with patch.object(module, name, capture):
        observation = prototype.part(case, temp)
    return observation, records


def geometry(executable, out, commit):
    extra = verify_files(executable, out, commit)
    reports = {adapter:json.loads((out/f'{adapter}.json').read_bytes()) for adapter in ('rust','legacy')}
    pairs = []
    for family, count in [('C03',6),('C04',3)]:
        rust_rows, legacy_rows = (reports[a]['contracts'][family]['cases'] for a in ('rust','legacy'))
        require(len(rust_rows) == len(legacy_rows) == count, f'{family}: incomplete corpus')
        for rust, legacy in zip(rust_rows, legacy_rows, strict=True):
            key = rust['id']
            require(rust['passed'] and legacy['passed'] and key == legacy['id'], key)
            case = json.loads((ROOT/'contracts'/family/'cases'/(key.split('/')[1]+'.json')).read_bytes())
            actual, records = legacy_trace(case, out)
            require(json.loads(json.dumps(actual)) == legacy['observed'], f'{key}: legacy replay differs')
            diagnostic = rust['observed']['diagnostic']
            targets = [('result',diagnostic)] if family == 'C03' else [(r,diagnostic[r]) for r in ('initial','incremental','full')]
            for (route, trace), ref in zip(targets, records, strict=True):
                require(len(trace['sha256']) == 64 and ref['bytes'] > 0 and trace['bytes'] > 0, key)
                pairs.append({'id':key, 'route':route, 'rust':trace, 'legacy':ref,
                              'equal_digest':ref['sha256'] == trace['sha256']})
    injected = out/'rust-injected.json'
    fault = subprocess.run([sys.executable,'-B',str(ROOT/'contracts/run.py'),'--adapter','rust',
                            '--inject-volume-error','--out',str(injected)], cwd=ROOT)
    require(fault.returncode == 1, 'Injected volume offset did not fail')
    report = json.loads(injected.read_bytes())
    failures = [r for g in report['contracts'].values() for r in g['cases'] if not r['passed'] and r.get('status')!='unsupported']
    require(report['git_commit'] == commit and not report['dirty'] and len(failures)==1 and
            failures[0]['id']=='C03/plate' and [d['field'] for d in failures[0]['differences']]==['volume'],
            'Wrong failure after Rust volume injection')
    result={'git_commit':commit, 'dirty':False,'pairs':pairs,'matching':sum(p['equal_digest'] for p in pairs),
            'compared':len(pairs), 'scope':'Each final result plus the three pre-edit bodies; equal digest is diagnostic.'}
    (out/'brep-comparison.json').write_text(json.dumps(result, indent=2)+'\n', encoding='utf8', newline='\n')
    print(f"C03 6/6; C04 3/3; {result['matching']}/{len(pairs)} matching B-rep digests; one injected volume error detected")
    return {**extra, 'geometry':'brep-comparison.json'}


if __name__ == '__main__':
    main(supported=('C01','C03','C04','C08'), extra_check=geometry)
