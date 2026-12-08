"""Verify the restored E8 receipt against its original log, traces and tagged source."""

import argparse
from hashlib import file_digest, sha256
import json
from pathlib import Path
import re
from subprocess import check_output
import sys
from zipfile import ZipFile

from audit.formal import ROOT, _ignored_new, clean_commit, sha256 as file_sha256


OLD_COMMIT = 'db1c4382a1088334df5d384e4a56f5eeb6b224f0'
OLD_RESULT = ROOT / 'audit/results/e8.json'
OLD_TRACE = ROOT / 'audit/results/e8-worker-traces.zip'
LFS = re.compile(rb'^version https://git-lfs\.github\.com/spec/v1\noid sha256:([a-f0-9]{64})\nsize \d+\n$')


def verify():
    current = clean_commit()
    tagged = check_output(['git', 'rev-list', '-1', 'ronde/e8'], cwd=ROOT, text=True).strip()
    if tagged != OLD_COMMIT:
        raise RuntimeError('E8-tag wijst naar een andere meetversie')
    restored = json.loads(OLD_RESULT.read_bytes())
    with ZipFile(OLD_TRACE) as evidence:
        records = evidence.read('SHA256SUMS').decode('utf-8').splitlines()
        original_recovered = {}
        for checksum, name in (entry.split('  ', 1) for entry in records):
            with evidence.open(name) as stream:
                digest = file_digest(stream, sha256).hexdigest()
            if digest != checksum:
                raise RuntimeError(f'E8-archieflid gewijzigd: {name}')
            original_recovered[name] = digest
        if original_recovered['round-e8-inner.json'] != restored['original_measurement_sha256']:
            raise RuntimeError('E8-ruwe JSON wijkt af van het herstelde ontvangstbewijs')
        if original_recovered['e8-formal.log'] != restored['command_log_sha256']:
            raise RuntimeError('E8-uitvoerlog wijkt af van het herstelde ontvangstbewijs')
        original = json.loads(evidence.read('round-e8-inner.json'))
        if any(value != restored[key] for key, value in original.items()):
            raise RuntimeError('Het E8-meetresultaat is inhoudelijk gewijzigd')
        with evidence.open('memory-outcomes.ndjson') as stream:
            completed = 0
            for completed, line in enumerate(stream, 1):
                row = json.loads(line)
                if row != {'id': completed - 1, 'outcome': 'ok'}:
                    raise RuntimeError(f'Onverwachte E8-evaluatie {completed}')
    sources = {}
    for path, digest in restored['formal_source_sha256'].items():
        blob = check_output(['git', 'show', f'{OLD_COMMIT}:{path}'], cwd=ROOT)
        if match := LFS.fullmatch(blob):
            actual, mode = match[1].decode('ascii'), 'Git LFS content digest'
        else:
            actual, mode = sha256(blob).hexdigest(), 'Git object bytes'
        tagged_digest = actual
        if actual != digest and b'\r\n' not in blob and b'\n' in blob:
            checkout_digest = sha256(blob.replace(b'\n', b'\r\n')).hexdigest()
            if checkout_digest == digest:
                actual, mode = checkout_digest, 'Git object with original CRLF checkout newlines'
        sources[path] = {'expected_sha256': digest, 'verified_sha256': actual,
                         'git_blob_content_sha256': tagged_digest, 'method': mode, 'equal': digest == actual}
    checks = {'same_measurement_commit': restored['git_commit'] == OLD_COMMIT,
              'all_source_hashes_from_tag_confirmed': all(row['equal'] for row in sources.values()),
              'original_result_equals_preserved_payload': True,
              'all_full_evaluations_verified': completed == original['memory']['completed_full_evaluations'] == 100000,
              'canary_filter_verifiable': False}
    if clean_commit() != current:
        raise RuntimeError('De bronversie wijzigde tijdens verificatie')
    return {'audit_step': 'e9_e8_receipt_verification', 'git_commit': current, 'dirty': False,
            'measured_git_commit': OLD_COMMIT, 'verified_archive_members': original_recovered,
            'restored_receipt_sha256': file_sha256(OLD_RESULT), 'evidence_archive_sha256': file_sha256(OLD_TRACE),
            'verification_source_sha256': file_sha256(Path(__file__)), 'completed_full_evaluations': completed,
            'source_blobs': sources, 'checks': checks,
            'canary_filter': 'niet vast te stellen, de oorspronkelijke E8-canary schreef geen spoor',
            'reproduction_argv': [sys.executable, '-B', '-m', 'audit.recover_e8', *sys.argv[1:]]}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    path = _ignored_new(args.output)
    result = verify()
    with path.open('x', encoding='utf-8', newline='\n') as stream:
        json.dump(result, stream, indent=2, allow_nan=False)
        stream.write('\n')
    print(result['checks'], flush=True)
