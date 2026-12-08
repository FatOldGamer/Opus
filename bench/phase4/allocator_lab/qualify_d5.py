"""Measure allocator evidence per role and drive a real Opus job into a commit cap."""

from argparse import ArgumentParser
from contextlib import ExitStack, contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
from random import Random
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter_ns
from unittest.mock import patch

from phase0.verify import machine_info
from phase1.allocator_settings import AllocatorSelection, MIB, _qualified_candidates
from phase1.cpu_topology import physical_cpus, set_affinity
from phase1 import fixtures, model
from phase1.planner import Planner, PlannerError, PlannerResourceError
from phase1.planner_worker import PartJob

from . import qualify_d4 as d4
from . import qualify_roles as d3


ROOT = d3.ROOT
CRITERIA = ROOT / 'audit/criteria/ronde-a8-e6.json'
ARMS = ('ucrt', 'ucrt_aa', 'default', 'purge0', 'purge0_arena64')
CELL_PROFILES = ARMS[2:]


def _summarize(rows, role, cores, setup, warm):
    if not rows:
        return {'independent_block_count': 0, 'comparison': {}, 'offers': {}}
    checks = {arm: d4._summary(rows, 'ucrt', arm, role, cores, setup, warm) for arm in ARMS[1:]}
    action_peaks = {arm: max(action['action_peak_private_bytes'] for block in rows for action in block['arms'][arm]) for arm in ARMS}
    for arm, result in checks.items():
        result['extra_peak_inside_offers_mib'] = (action_peaks[arm] - action_peaks['ucrt']) / MIB
    offers = {}
    for arm in CELL_PROFILES:
        row = checks[arm]
        gain = row['paired_gain_percent']
        commit = row['extra_peak_process_mib']
        cheaper_in_every_block = all(
            max(item['action_peak_private_bytes'] for item in block['arms'][arm]) <
            max(item['action_peak_private_bytes'] for item in block['arms']['ucrt'])
            for block in rows
        )
        dominated = gain['paired_p50'] < 0 and commit > 0
        offers[arm] = {
            'eligible': not dominated and (gain['ci95'][0] > 0 or (commit < 0 and cheaper_in_every_block)),
            'dominated': dominated, 'paired_gain_percent': gain, 'extra_peak_process_mib': commit,
            'cheaper_in_every_block': cheaper_in_every_block,
        }
    return {'independent_block_count': len(rows), 'comparison': checks, 'offers': offers}


def _cell(args, root, role, family, cores):
    rng = Random(1729)
    with ExitStack() as stack:
        actors = {}
        for arm in ARMS:
            path = root / arm
            path.mkdir()
            actors[arm] = actor = d3._Actor(args, path, role, family, cores, 'ucrt' if arm == 'ucrt_aa' else arm)
            stack.callback(actor.close)
        default = actors['ucrt']
        d3._require(all(item.startup['witnesses'] == default.startup['witnesses'] and
                        item.native_brep_sha256 == default.native_brep_sha256 for item in actors.values()),
                    'Modelgeometrie of referenties wijken af tussen allocatorarmen')
        setup = {arm: actor.sensor.read()[1] for arm, actor in actors.items()}
        for actor in actors.values():
            if role == 'worker':
                d3._measurement(actor, role, cores, d3.MODELS)
        warm = {arm: actor.sensor.read()[1] for arm, actor in actors.items()}
        rows = []
        for block in range(args.blocks):
            part = list(d3.MODELS[2 * (block % 4):2 * (block % 4) + 2])
            rng.shuffle(part)
            offers = [(item,) for item in part] if role == 'part' else [tuple(rng.sample(d3.MODELS, len(d3.MODELS)))]
            first = rng.sample(ARMS, len(ARMS))
            order = first + first[::-1]
            started = perf_counter_ns()
            actions = {arm: [] for arm in ARMS}
            for offer in offers:
                for arm in order:
                    actions[arm].append(d3._measurement(actors[arm], role, cores, offer))
            rows.append({'block': block, 'block_start_ns': started, 'block_end_ns': perf_counter_ns(),
                         'order': order, 'models': offers, 'arms': actions})
            if (block + 1) % 5 == 0 or block + 1 == args.blocks:
                print(f'D5 {role} {family} {cores}: {block + 1}/{args.blocks}', flush=True)
        return {'role': role, 'fixture': family, 'cores': cores, 'blocks': rows,
                'setup_private_bytes': setup, 'warm_private_bytes': warm,
                'allocator_proofs': {arm: actor.allocator for arm, actor in actors.items()},
                'all_blocks': _summarize(rows, role, cores, setup, warm)}


@contextmanager
def _limited_planner(args, cap_mib):
    # Force the specified arm and OS budget. Jobs and all publication rules are
    # unmodified; trial selection is deliberately independent of the catalog.
    cpus = physical_cpus(4)
    selection = AllocatorSelection('snel', 'snel', 1, 64, cap_mib - 64, args.pool_launcher)
    with patch('phase1.planner.select_allocator', return_value=selection):
        planner = Planner(slots=1, threads_per_job=4, cpus=cpus, budget=False, job_timeout=20)
    with planner:
        yield planner


def _attempt(planner, job):
    started = perf_counter_ns()
    pid = planner.workers[0]['pid']
    guard = planner._commit_guard
    before = guard.limit_event_count(pid)
    output = failure = None
    ticket = planner.submit(job, interactive=True)
    try:
        result = ticket.result(timeout=25)
        output = {'brep_sha256': sha256(result['brep']).hexdigest(), 'measure': result['measure'],
                  'reference_ancestry': result['reference_ancestry'], 'native_builds': result['native_builds']}
    except PlannerError as error:
        failure = {'class': type(error).__name__, 'message': str(error), 'typed_resource': isinstance(error, PlannerResourceError)}
    events = guard.limit_event_count(pid, wait_ms=20 if failure else 0) - before
    peak = planner.peak_commit_bytes
    return {'start_ns': started, 'end_ns': perf_counter_ns(), 'pid': pid, 'peak_commit_bytes': peak,
            'job_started': ticket.started.done() and ticket.started.exception() is None, 'result': output,
            'error': failure, 'windows_limit_events': events}


def _limit_trials(args):
    small = model.new_document()
    large = fixtures.plate(150)
    control_jobs = [PartJob(model.update_parameter(small, 'breedte', f'{width} mm'), include_brep=True)
                    for width in (120, 122)]
    large_job = PartJob(large, include_brep=True)
    with _limited_planner(args, 256) as control, _limited_planner(args, 256) as aa:
        verified_small = [_attempt(control, job) for job in control_jobs]
        big_a = _attempt(control, large_job)
        big_aa = _attempt(aa, large_job)
        d3._require(big_a['result'] and big_a['result'] == big_aa['result'] and big_a['result']['native_builds'] == 1,
                    'Onafhankelijke A/A-controle voor de echte 150-gatenjob wijkt af')
        d3._require(all(item['result'] is not None for item in verified_small), 'Kleine plaat kon niet publiceren')
        d3._require(args.cap_mib * MIB < min(big_a['peak_commit_bytes'], big_aa['peak_commit_bytes']),
                    'De opgegeven poolgrens ligt niet onder de piek van beide positieve controles')
        history = model.History()
        history.accept(history.request(control_jobs[0].document, action='open').revision)
        rows = []
        with ExitStack() as resources:
            limited = None
            for block in range(args.limit_trials):
                started = perf_counter_ns()
                if limited is None or not limited.healthy:
                    resources.close()
                    limited = resources.enter_context(_limited_planner(args, args.cap_mib))
                before, cursor_before = history.current, history.cursor
                request = history.request(large_job.document)
                rejected = _attempt(limited, large_job)
                if rejected['result'] is not None:
                    history.accept(request.revision)
                else:
                    history.rejects(request.revision)
                unchanged = history.current == before and history.cursor == cursor_before
                next_job = block % 2
                try:
                    recovery = _attempt(limited, control_jobs[next_job]) if limited.healthy else None
                except (PlannerError, TimeoutError):
                    recovery = None
                recovery_pool = 'same_constrained_pool'
                if not recovery or recovery['result'] is None:
                    recovery_pool = 'control_pool_same_application'
                    recovery = _attempt(control, control_jobs[next_job])
                recovered = recovery['result'] == verified_small[next_job]['result']
                request = history.request(control_jobs[next_job].document)
                if recovered:
                    history.accept(request.revision)
                else:
                    history.rejects(request.revision)
                rows.append({'block': block, 'block_start_ns': started, 'block_end_ns': perf_counter_ns(),
                             'application_pid': os.getpid(), 'rejected': rejected, 'recovery': recovery,
                             'recovery_pool': recovery_pool,
                             'last_good_preserved': unchanged, 'published_partial': not unchanged,
                             'recovered': recovered and history.current == control_jobs[next_job].document})
                if (block + 1) % 10 == 0 or block + 1 == args.limit_trials:
                    print(f'D5 echte poolgrens: {block + 1}/{args.limit_trials}', flush=True)
    return {'pool_limit_mib': args.cap_mib, 'unrestricted_controls': [big_a, big_aa], 'blocks': rows,
            'job_started': sum(row['rejected']['job_started'] for row in rows),
            'windows_limit_witnesses': sum(row['rejected']['windows_limit_events'] > 0 for row in rows),
            'typed_resource_errors': sum(bool(row['rejected']['error'] and row['rejected']['error']['typed_resource']) for row in rows),
            'last_good_preserved': sum(row['last_good_preserved'] for row in rows),
            'partial_publications': sum(row['published_partial'] for row in rows),
            'recovered_without_restart': sum(row['recovered'] for row in rows)}


def attach_canary(report, _late_events, _limit):
    criteria = json.loads(CRITERIA.read_bytes())['d5']
    for cell in report['cells'].values():
        good = [row for row in cell['blocks'] if not row['canary_late']]
        cell['without_late_blocks'] = _summarize(good, cell['role'], cell['cores'],
                                                cell['setup_private_bytes'], cell['warm_private_bytes'])
    if limit := report['commit_limit']:
        good = [row for row in limit['blocks'] if not row['canary_late']]
        limit['without_late_blocks'] = {
            'blocks': len(good), 'windows_limit_witnesses': sum(row['rejected']['windows_limit_events'] > 0 for row in good),
            'last_good_preserved': sum(row['last_good_preserved'] for row in good),
            'partial_publications': sum(row['published_partial'] for row in good),
            'recovered_without_restart': sum(row['recovered'] for row in good),
        }
        n = len(limit['blocks'])
        limit['meets_audit'] = (
            n == criteria['real_plate150_limit_trials']
            and all(limit[name] == n for name in ('job_started', 'windows_limit_witnesses', 'typed_resource_errors',
                                                   'last_good_preserved', 'recovered_without_restart'))
            and limit['partial_publications'] <= criteria['max_partial_publications']
            and len({row['application_pid'] for row in limit['blocks']}) == 1
        )
    catalog = _catalog(report)
    options = []
    for role in ('part', 'worker'):
        for cores in (4, 8):
            for capacity in (0, 64, 96, 128):
                choices = _qualified_candidates(catalog, 2, capacity, cores, role, 'snel')
                selected = max(choices, default=None)
                options.append({'role': role, 'cores': cores, 'capacity_mib': capacity, 'selected': selected})
    report['catalog_selection_checks'] = options
    expected_cells = {f'{role}/{family}/{cores}' for role in criteria['roles']
                      for family in criteria['fixtures'] for cores in (4, 8)}
    report['acceptance'] = {
        'all_cells_tested': set(catalog) == expected_cells,
        'only_qualified_profiles_selected': all(
            item['selected'] is None
            or all(catalog[f"{item['role']}/{family}/{item['cores']}"][item['selected'][3]]['eligible']
                   for family in criteria['fixtures'])
            for item in options
        ),
        'real_limit_trials_pass': bool(limit and limit['meets_audit']),
    }
    return report


def _catalog(report):
    return {name: {
        'ucrt': {'eligible': True, 'gain_percent': 0.0, 'gain_ci95': [0.0, 0.0], 'extra_commit_mib': 0.0},
        **{
        strategy: {'eligible': bool(row['eligible']), 'gain_percent': row['paired_gain_percent']['paired_p50'],
                   'gain_ci95': row['paired_gain_percent']['ci95'], 'extra_commit_mib': row['extra_peak_process_mib']}
        for strategy, row in cell['all_blocks']['offers'].items()
        }
    } for name, cell in report['cells'].items()}


def run(args):
    args.part_child_module = 'phase4.allocator_lab.qualify_d4'
    d3._require(set_affinity(physical_cpus(8)) == 'process-mask', 'De acht hostkernen konden niet worden vastgezet')
    with TemporaryDirectory(prefix='opus-d5-', dir=ROOT / '.cache') as name:
        cells = {}
        for role in args.roles:
            for family in args.families:
                for cores in args.cores:
                    key = f'{role}/{family}/{cores}'
                    folder = Path(name) / f'{role}-{family}-{cores}'
                    folder.mkdir()
                    cells[key] = _cell(args, folder, role, family, cores)
        limit = _limit_trials(args) if args.limit_trials else None
    return {'host': machine_info(), 'cells': cells, 'commit_limit': limit,
            'binaries_sha256': {path.name: d3._hash(path) for path in (args.launcher, args.native, args.pool_launcher)},
            'protocol': {'blocks': args.blocks, 'arms': ARMS, 'change_prohibited_after_measurement': True}}


def main():
    parser = ArgumentParser(description=__doc__)
    for name in ('launcher', 'native', 'pool-launcher', 'output'):
        parser.add_argument('--' + name, type=Path, required=True)
    parser.add_argument('--roles', nargs='*', choices=('part', 'worker'), default=('part', 'worker'))
    parser.add_argument('--families', nargs='+', choices=d3.FAMILIES, default=d3.FAMILIES)
    parser.add_argument('--cores', nargs='+', choices=(4, 8), default=(4, 8), type=int)
    parser.add_argument('--blocks', default=20, type=int)
    parser.add_argument('--limit-trials', default=100, type=int)
    parser.add_argument('--cap-mib', default=150, type=int)
    args = parser.parse_args()
    args.launcher, args.native, args.pool_launcher = (path.absolute() for path in (args.launcher, args.native, args.pool_launcher))
    with args.output.open('x', encoding='utf-8', newline='\n') as stream:
        json.dump(run(args), stream, indent=2, allow_nan=False)
        stream.write('\n')


if __name__ == '__main__':
    main()
