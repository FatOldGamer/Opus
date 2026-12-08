"""Pair every legacy observation with the sealed ADR-002 report and audit runner validation."""
import hashlib
import json
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from contracts.portable import validate

TAG = 'mijlpaal/contracten-adr002'
SEALS = {
    False: ('contracts-after-r1.json','83561dc426fa36a41d3231eb247a8ba55da8758c4a8c91a030749a917c80c17e'),
    True: ('contracts-after-injection-r1.json','42e03b666a72de2ceec65d7a4693cf4792568e9865833350be7a57374ea4a461'),
}


def rows(report):
    result = {}
    for family, group in report['contracts'].items():
        for case in group['cases']:
            key = case['id']
            if key in result or key.split('/')[0] != family:
                raise ValueError(f'Onverwacht case-ID {key}')
            result[key] = case
    return result


def compare(path):
    payload = Path(path).read_bytes()
    report = json.loads(payload)
    name, seal = SEALS[report['injected']]
    baseline = (ROOT / 'evidence/contracts-20261208' / name).read_bytes()
    if hashlib.sha256(baseline).hexdigest() != seal:
        raise ValueError('Bronzegel wijkt af')
    previous = json.loads(baseline)
    old, new = rows(previous), rows(report)
    if (report['dirty'] or report['adapter']!='legacy' or list(old)!=list(new) or len(new)!=67 or
        report['seed']!=previous['seed'] or report['passed']!=previous['passed']):
        raise ValueError('Ongeldige herproef')
    checked = []
    rejected = []
    for key, before in old.items():
        current = new[key]
        family, name = key.split('/')
        if report['contracts'][family]['passed'] != previous['contracts'][family]['passed']:
            raise ValueError(f'{family}: contractstatus')
        for field in (set(before)|set(current))-{'seconds','case_sha256'}:
            if field not in before or field not in current or before[field]!=current[field]:
                raise ValueError(f'{key}: {field}')
        case_path = f'contracts/{family}/cases/{name}.json'
        expected = ROOT / f'contracts/{family}/expected/{name}.json'
        for file, field in [(ROOT / case_path,'case_sha256'),(expected,'expected_sha256')]:
            if hashlib.sha256(file.read_bytes()).hexdigest() != current[field]:
                raise ValueError(f'{key}: huidig bestand verschilt van run')
        if before['case_sha256'] != current['case_sha256']:
            # Negative controls come from the original case bytes, never from a hand-picked malformed stand-in.
            historical = subprocess.check_output(['git','show',f'{TAG}:{case_path}'],cwd=ROOT)
            if hashlib.sha256(historical).hexdigest()!=before['case_sha256']:
                raise ValueError(f'{key}: oude invoer kon niet onafhankelijk worden herleid')
            try:
                validate(family,json.loads(historical))
            except ValueError:
                rejected.append(key)
            else:
                raise ValueError(f'{key}: verwijzing naar oude fixture is toegelaten')
        checked.append(key)
    return {'baseline':seal,'report_sha256':hashlib.sha256(payload).hexdigest(),'git_commit':report['git_commit'],
            'dirty':report['dirty'],'case_pairs':checked,'old_selectors_rejected':rejected,
            'passed_cases':sum(c['passed'] for c in new.values()),
            'failed_cases':[k for k,c in new.items() if not c['passed']]}


if __name__=='__main__':
    print(json.dumps(compare(sys.argv[1]),ensure_ascii=False,indent=2))
