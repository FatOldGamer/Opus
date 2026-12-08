"""Re-identify held-out natural edges, freeze the plan, then run OCCT on fresh copies."""

import argparse
from collections import Counter, defaultdict
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import FunctionType
from zipfile import ZipFile


ROOT = Path(subprocess.check_output(['git', 'rev-parse', '--show-toplevel'], text=True).strip())
RESULTS = ROOT / 'audit/results'
CRITERIA = ROOT / 'audit/criteria/ronde-audit-20261203.json'
ARCHIVE = RESULTS / 'f54-r2-sources.zip'
F52_COMMIT = '67b51b9517259a435750f70ae403a963b7cc985f'
F52_MODULES = ('phase50/baseline', 'phase5/step_edges', 'phase5/step_baseline', 'phase5/f52_classification',
               'phase5/f52_edge_io', 'phase5/f52_statistics')
OPERATIONS = ('fillet', 'chamfer')
MARKER = 'OPUS_F54 '


def read(path):
    return json.loads(path.read_bytes())


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def write(path, data):
    with path.open('x', encoding='utf-8', newline='\n') as stream:
        json.dump(data, stream, indent=2, allow_nan=False)
        stream.write('\n')


def materialize(directory, f52):
    """Re-use the exact classifier, topology witness, operation and geometry gate."""
    for module in F52_MODULES:
        name = module + '.py'
        payload = subprocess.check_output(['git', 'show', f'{F52_COMMIT}:{name}'], cwd=ROOT)
        if sha256(payload).hexdigest() != f52['formal_source_sha256'][name]:
            raise ValueError(f'Historical module hash differs: {name}')
        target = directory / name
        target.parent.mkdir(exist_ok=True, parents=True)
        target.write_bytes(payload)
    if digest(ARCHIVE) != 'c7398605aa9fa3b859ebc92586b896b34ee06110ddcd06be4a6ce50e455589ae':
        raise ValueError('Historical selection archive differs')
    with ZipFile(ARCHIVE) as archive:
        (directory / 'heldout_mixed.py').write_bytes(archive.read('heldout_mixed.py'))
    sys.path.insert(0, str(directory))


def cohorts(cache, f52):
    from heldout_mixed import known_edges, legacy_candidates

    f51 = read(RESULTS / 'phase51.json')
    used = known_edges(f51, f52)
    prior = list(legacy_candidates(f52, used))
    imports = {m['document']['sha256']: m['import'] for m in f52['mechanical_corpus']['inventory']
               if m['admission'] == 'admitted'}
    jobs = {}
    for entry in prior:
        part, edge = entry['document'], entry['prior_metadata']
        source = part['sha256']
        jobs.setdefault(source, {
            'cohort': 'voron_printer_comparison', 'family': part['product_family'], 'source_sha256': source,
            'source': part['source'], 'license': part['licence'], 'license_source': part['license_source'],
            'path': str(cache / 'f52-dev' / part['local_file']),
            'body_sha256': imports[source]['native_unmeshed_brep_sha256'], 'edges': [],
        })['edges'].append({'edge_id': edge['edge_id'], 'prior_metadata': edge})
    inventory = read(RESULTS / 'f54-edge-inventory-r2.json')
    provenance = {d['sha256']: d for d in read(RESULTS / 'f54-corpus-provenance-r1.json')['documents']}
    for edge in inventory['mixed_challenge']['cases']:
        source = edge['source_sha256']
        if (source, edge['edge_id']) in used:
            raise ValueError('Archived FabWave edge has an earlier operation or scheduled diagnosis')
        doc = provenance[source]
        jobs.setdefault(source, {
            'cohort': 'fabwave_standard_part', 'family': edge['family'], 'source_sha256': source,
            'source': doc['source'], 'member': doc['member'], 'license': doc['deposit_license'],
            'license_source': doc['license_evidence'], 'path': str(cache / 'f54-dev/fabwave-step' / doc['file']),
            'body_sha256': edge['native_body_sha256'], 'edges': [],
        })['edges'].append({'edge_id': edge['edge_id'], 'edge_geometry_sha256': edge['edge_geometry_sha256']})
    local_nist = {doc['sha256'] for doc in read(cache / 'phase50-nist/corpus.json')['documents']}
    seen = {doc['sha256'] for doc in read(RESULTS / 'phase50.json')['models']}
    exclusions = {'nist_distinct_sources': len(local_nist), 'nist_contained_in_prior_F50': len(local_nist & seen),
                  'nist_not_in_F50': len(local_nist - seen), 'prior_edge_keys': len(used)}
    return sorted(jobs.values(), key=lambda row: (row['cohort'], row['source_sha256'])), exclusions


def emit(**row):
    print(MARKER + json.dumps(row, allow_nan=False), flush=True)


def native(mode, library, job_path):
    sys.path.insert(0, str(library))
    from heldout_mixed import genuinely_mixed
    from phase5 import f52_classification as classifier, f52_edge_io as io
    from phase5.step_edges import anatomy, round_edge

    job = read(job_path)
    path = Path(job['path'])
    result = io._body(path, True, job['source_sha256'])
    if result is None or result[-1] != job['body_sha256']:
        raise ValueError('Source, solid or unmeshed body witness differs')
    body, _, width, volume, _ = result
    wanted = {edge['edge_id']: edge for edge in job['edges']}
    edges = {row['edge_id']: row for row in anatomy(body, width * .01) if row['edge_id'] in wanted}
    incidence = io._face_incidence(body)
    # This additional, denser grid is diagnostic only. The frozen seven-point
    # qualification remains the rule for the candidate list.
    dense = FunctionType(classifier.diagnose.__code__, {**vars(classifier), 'SAMPLES': tuple(i/32 for i in range(1,32))})
    for edge_id, witness in wanted.items():
        row = edges[edge_id]
        edge_hash = io._brep_digest(row['edge'])
        neighbors = list(incidence[edge_id].values())
        faces = [(face, uses[0]) for face, uses in neighbors if len(uses) == 1]
        identity = {'edge_geometry_sha256': edge_hash, 'adjacent_faces_sha256': [io._brep_digest(f) for f, _ in faces],
                    'metadata': io.metadata(row)}
        if (witness.get('edge_geometry_sha256', edge_hash) != edge_hash
                or not io._topology_witness_matches(row, witness.get('prior_metadata', row))
                or witness.get('identity', identity) != identity):
            raise ValueError(f'Edge {edge_id} identity differs')
        if mode == 'inventory':
            diagnosis = io._diagnose(row, incidence)
            mixed = genuinely_mixed(diagnosis)
            dense_diagnosis = dense(row['edge'], faces, row['edge_length_mm']) if mixed else None
            emit(edge_id=edge_id, identity=identity, diagnosis=diagnosis, frozen_genuine_mixed=mixed,
                 dense_diagnosis=dense_diagnosis)
        else:
            emit(edge_id=edge_id, operation_started=mode)
            # round_edge calls BRepBuilderAPI_Copy and remaps the chosen edge.
            outcome = round_edge(body, row['edge'], mode, width * .01, volume)
            emit(edge_id=edge_id, operation=mode, **outcome)


def run_worker(mode, library, job_file):
    args = [sys.executable, '-B', str(Path(__file__).resolve()), '--worker', mode, str(library), str(job_file)]
    try:
        proc = subprocess.run(args, cwd=ROOT, capture_output=True, timeout=85)
        status, output = (f'exit_{proc.returncode}' if proc.returncode else 'completed'), proc.stdout
        errors = proc.stderr.decode(errors='replace')[-1000:]
    except subprocess.TimeoutExpired as exc:
        status, output, errors = 'timeout_85s', exc.stdout or b'', ''
    rows = [json.loads(line[len(MARKER):]) for line in output.decode(errors='replace').splitlines() if line.startswith(MARKER)]
    return {'status': status, 'records': rows, 'error': errors}


def summarize(planned, trials):
    from phase50.baseline import _wilson
    from phase5.f52_statistics import family_rate

    cells = []
    for cohort in sorted({p['cohort'] for p in planned}):
        for operation in OPERATIONS:
            jobs = [p for p in planned if p['cohort'] == cohort]
            by_family = defaultdict(lambda: [0, 0])
            statuses = Counter()
            started = 0
            for trial in trials:
                if trial['cohort'] == cohort and trial['operation'] == operation:
                    for row in trial['records']:
                        started += row.get('operation_started') == operation
                        if row.get('operation') == operation:
                            statuses[row['status']] += 1
                            counts = by_family[trial['family']]
                            counts[1] += 1
                            counts[0] += row['status'] == 'success'
            n = statuses.total()
            succeeded = statuses['success']
            offered = sum(len(j['edges']) for j in jobs)
            cells.append({'cohort': cohort, 'operation': operation, 'planned': offered, 'started': started,
                          'not_started': offered - started, 'incomplete': started - n,
                          'completed': n, 'statuses': dict(statuses),
                          'lost_successes_if_reject_mixed': succeeded, 'edge_wilson_95': _wilson(succeeded, n),
                          'family_bootstrap_1729_5000': family_rate(by_family)})
    return cells


def run(args):
    sys.path.insert(0, str(ROOT))
    from audit.formal import clean_commit

    commit = clean_commit()
    subprocess.run(['git', 'ls-files', '--error-unmatch', '--', Path(__file__).resolve().relative_to(ROOT)],
                   cwd=ROOT, check=True, stdout=subprocess.DEVNULL)
    directory = args.out.resolve()
    directory.mkdir(exist_ok=False, parents=True)
    f52 = read(RESULTS / 'phase52.json')
    sources = [Path(__file__).resolve(), ROOT / 'audit/formal.py', CRITERIA, ARCHIVE, RESULTS / 'phase52.json',
               RESULTS / 'phase51.json', RESULTS / 'phase50.json', RESULTS / 'f54-edge-inventory-r2.json',
               RESULTS / 'f54-corpus-provenance-r1.json', args.cache / 'phase50-nist/corpus.json']
    stamp = {'git_commit': commit, 'dirty': False, 'sources_sha256': {str(p): digest(p) for p in sources},
             'historical_modules_commit': F52_COMMIT, 'historical_modules_sha256': {
                 filename+'.py': f52['formal_source_sha256'][filename+'.py'] for filename in F52_MODULES}}
    with TemporaryDirectory() as temp:
        library = Path(temp)
        materialize(library, f52)
        jobs, exclusions = cohorts(args.cache.resolve(), f52)
        write(directory / 'inventory-plan.json', {**stamp, 'jobs': jobs, 'prior_exposure': exclusions})
        planned = []
        seen = set()
        counts = defaultdict(Counter)
        for job in jobs:
            label = job['source_sha256']
            job_file = library / (label+'.json')
            write(job_file, job)
            inventory = run_worker('inventory', library, job_file)
            write(directory / (label+'-inventory.json'), {**stamp, 'source_sha256': label, **inventory})
            stats = counts[job['cohort']]
            stats['offered_models'] += 1
            stats['offered_edges'] += len(job['edges'])
            stats['identified_edges'] += len(inventory['records'])
            stats[inventory['status'] + '_models'] += 1
            selected = []
            for row in inventory['records']:
                key = (job['body_sha256'], row['identity']['edge_geometry_sha256'])
                stats['kind_' + row['diagnosis']['kind']] += 1
                if row['frozen_genuine_mixed']:
                    stats['dense_' + row['dense_diagnosis']['kind']] += 1
                if row['frozen_genuine_mixed'] and key not in seen:
                    seen.add(key)
                    selected.append({'edge_id': row['edge_id'], 'identity': row['identity']})
            planned.append({**job, 'edges': selected})
        plan = directory / 'operation-plan.json'
        write(plan, {**stamp, 'jobs': planned})
        trials = []
        if clean_commit() != commit:
            raise ValueError('Commit changed during inventory')
        for job in planned:
            if not job['edges']:
                continue
            job_file = library / (job['source_sha256']+'-qualified.json')
            write(job_file, job)
            for operation in OPERATIONS:
                trial = {**run_worker(operation, library, job_file), 'operation': operation, 'cohort': job['cohort'],
                         'family': job['family'], 'source_sha256': job['source_sha256']}
                write(directory / (job['source_sha256']+'-'+operation+'.json'), {**stamp, **trial})
                trials.append(trial)
        if clean_commit() != commit:
            raise ValueError('Commit changed during operation trials')
        write(directory / 'result.json', {**stamp, 'run_id': directory.name, 'operation_plan_sha256': digest(plan),
              'target_per_operation': 368, 'comparison_only': 'voron_printer_comparison', 'prior_exposure': exclusions,
              'inventory': counts, 'cells': summarize(planned, trials),
              'files_sha256': {p.name: digest(p) for p in sorted(directory.glob('*.json'))}})


if __name__ == '__main__':
    if sys.argv[1:2] == ['--worker']:
        native(sys.argv[2], Path(sys.argv[3]), Path(sys.argv[4]))
    else:
        parser = argparse.ArgumentParser(description=__doc__)
        parser.add_argument('--cache', type=Path, required=True, help='Cache containing the pinned STEP sources')
        parser.add_argument('--out', type=Path, required=True, help='New, unique run directory outside tracked files')
        run(parser.parse_args())
