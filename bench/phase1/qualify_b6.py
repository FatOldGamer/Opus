"""Verify late pybind11 initialization in Opus workers and audit collection traversal."""

from argparse import ArgumentParser
from contextlib import contextmanager
from hashlib import sha256
import json
from multiprocessing import get_context
import os
from pathlib import Path
from random import Random
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter_ns, sleep
from unittest.mock import patch

from phase0.model import Params, evaluate as phase0_evaluate
from phase2 import fixtures as assembly_fixtures, service, storage
from phase2.verify import verify_controlled_collisions
from phase3.app import _serve as drawing_worker
from phase3.verify import verify_analytical
from phase3.verify_step import _analytical as verify_step_pmi, _opus_assembly as verify_step_assembly
from phase3.vault import Vault
from phase3 import step
from phase4.allocator_lab.qualify_d4 import _ci

from . import features, fixtures, model, verify_query, worker
from .audit_ocp_collections import check_production, findings
from .benchmark_occt_runtime import _instrument_iterators
from .planner import Planner, available_physical_cpus
from .planner_worker import PartJob


ROOT = Path(__file__).resolve().parents[1]
PROFILES = (('zuinig', 0), ('snel', 0), ('snel', 64), ('snel', 96), ('snel', 128))
ARMS = ('control_a1', 'helper', 'control_a2')


def _must(condition, message):
    if not condition:
        raise RuntimeError(message)


@contextmanager
def _process(context, target, args, disconnect):
    job = context.Process(target=target, args=args)
    job.start()
    try:
        yield job.pid
    finally:
        disconnect()
        job.join(10)
        if job.is_alive():
            job.terminate()
            job.join(3)


def _receipts(folder, pid):
    until = perf_counter_ns() + 10_000_000_000
    while True:
        paths = sorted(folder.glob(f'{pid}-*.json'))
        if paths:
            return [json.loads(path.read_text(encoding='utf-8')) for path in paths]
        if perf_counter_ns() > until:
            raise RuntimeError(f'Geen OCCT-proefbewijs van proces {pid}')
        sleep(.025)


def _scan_paths(folder, assembly_source):
    # These imports are deliberately before discovery of collection classes.
    from OCP import BRepMesh, STEPCAFControl  # noqa: F401
    from OCP.collections import List_TopoDS_Shape
    from .view import mesh_from_shape

    def exact():
        fixtures.feature_smoke()
        verify_query.verify_cutoff()
        verify_query.verify_bound_batch()
        part = model.new_document()
        previous = model.evaluate(part)
        model.evaluate(model.update_parameter(part, 'breedte', '126 mm'), previous)
        with features.planned_hole_batches(1):
            batch = fixtures.plate_cases(150)
            last = model.evaluate(batch['baseline'])
            for name in ('early_width', 'late_radius'):
                model.evaluate(batch[name], last)
        for split in (False, True):
            phase0_evaluate(Params(width=44, hole_x=10, split=split))

    stage = model.evaluate(model.new_document()).stage
    ap242 = folder / 'probe.step'
    vault = Vault(folder / 'analysis.opusvault')
    traces = {}

    def instrument(name, action):
        value, details = _instrument_iterators(action)
        traces[name] = details
        return value

    instrument('parts_revolve_pattern_fillet_chamfer', exact)
    instrument('tessellation', lambda: mesh_from_shape(stage.shape))
    instrument('step_ap242_export', lambda: step.write_part(ap242, stage.shape))
    imported = instrument('step_ap242_import', lambda: step.read_step(ap242))
    _must('AP242' in imported.schema.upper(), f'De gemeten uitwisseling is {imported.schema}')
    for scope, check in (('step_ap242_pmi', verify_step_pmi), ('step_ap242_assembly', verify_step_assembly)):
        fixture = folder / scope
        fixture.mkdir()
        instrument(scope, lambda: check(fixture))
    instrument('vault_and_hlr', lambda: verify_analytical(vault, assembly_source, folder))
    instrument('assembly_collision', lambda: verify_controlled_collisions(folder))
    instrument('planted_dynamic_violation', lambda: tuple(List_TopoDS_Shape()))
    planted = findings('from OCP.collections import List_TopoDS_Shape as L\n'
                       'def work():\n values = L()\n other = values\n'
                       ' for item in other: pass\n list(other)\n tuple(other)\n sum(other)\n'
                       ' return tuple(x for x in other)\n')
    static = check_production(ROOT)
    total = sum(row['exhausted'] for name, row in traces.items() if not name.startswith('planted_'))
    return {'scopes': traces, 'hot_path_exhaustions': total, 'static_production': static,
            'static_positive_findings': planted, 'positive_dynamic_passes': traces['planted_dynamic_violation']['exhausted'] == 1,
            'positive_static_passes': len(planted) == 5}


def _exact_roles(launcher, folder, part):
    cpus = available_physical_cpus()[:8]
    answer = {}
    for profile, extra in PROFILES:
        with patch.dict(os.environ, {'OPUS_ALLOCATOR_PROFILE': profile, 'OPUS_ALLOCATOR_EXTRA_MIB': str(extra),
                                     'OPUS_ALLOCATOR_BASE_MIB': '192', 'OPUS_ALLOCATOR_PROFILE_LAUNCHER': str(launcher)}):
            with Planner(slots=2, threads_per_job=4, cpus=cpus, budget=False) as planner:
                work = planner.map_jobs([PartJob(part)] * len(planner.workers))
                _must(all(item['measure']['valid'] for item in work), 'Ongeldige exacte proefplaat')
                records = [_receipts(folder, item['occt_iterator_runtime']['pid']) for item in planner.workers]
                answer[f'exact_{profile}{extra}'] = {'workers': records, 'profile': planner.allocator.profile,
                                                     'slots': len(planner.workers)}
    return answer


def _other_roles(folder, source, stage):
    context = get_context('spawn')
    results = {}
    commands, events = context.Queue(), context.Queue()
    latest, stop = context.RawValue('q', 1), context.Event()
    try:
        with _process(context, worker._serve_display, (commands, events, latest, stop), stop.set) as pid:
            commands.put(worker._encode_display(1, stage))
            result = events.get(timeout=30)
            _must(not result.error and bool(result.mesh.triangles), f'Weergaveproef mislukt: {result.error}')
            results['viewport'] = {'workers': [_receipts(folder, pid)]}
    finally:
        commands.close()
        events.close()

    commands, events = context.Queue(), context.Queue()
    latest = context.RawValue('q', 1)
    try:
        with _process(context, service._serve, (source, commands, events, latest), lambda: commands.put(None)) as pid:
            result = events.get(timeout=30)
            _must(result.token == 0 and not result.error, f'Samenstellingsproef mislukt: {result.error}')
            commands.put(service._Job(1, 'collision', ()))
            result = events.get(timeout=30)
            _must(result.token == 1 and not result.error, f'Botsingsproef mislukt: {result.error}')
            results['assembly'] = {'workers': [_receipts(folder, pid)]}
    finally:
        commands.close()
        events.close()

    commands, events = context.Queue(), context.Queue()
    latest = context.RawValue('q', 1)
    try:
        with _process(context, drawing_worker, (folder / 'worker.opusvault', commands, events, latest),
                      lambda: commands.put(None)) as pid:
            commands.put((1, 'pin', None, None, (source, 'b6', None)))
            while True:
                message = events.get(timeout=30)
                _must(message[1] != 'error', f'Tekenproef mislukt: {message}')
                if message[1] == 'exact':
                    break
            results['drawing'] = {'workers': [_receipts(folder, pid)]}
    finally:
        commands.close()
        events.close()
    return results


def _arm(arm, args, folder, source, part, stage):
    folder.mkdir()
    env = {'OPUS_OCCT_ITERATOR_RECEIPTS': str(folder),
           'OPUS_OCCT_ITERATOR_IMPORT_PROBE': str(args.probe) if arm == 'helper' else ''}
    with patch.dict(os.environ, env):
        return {**_exact_roles(args.launcher, folder, part), **_other_roles(folder, source, stage)}


def _summarize(rows):
    if not rows:
        return {'blocks': 0, 'roles': {}, 'all_workers_within_100_us': None}
    roles = {}
    for role in rows[0]['arms']['helper']:
        def measurements(row, arm):
            return [max(check['terminal_next_us_p50'] for check in worker_checks)
                    for worker_checks in row['arms'][arm][role]['workers']]

        def pairs(a, b):
            return [[y - x for x, y in zip(measurements(row, a), measurements(row, b), strict=True)] for row in rows]

        helper = [sample for row in rows for sample in measurements(row, 'helper')]
        exact_receipts = [check for row in rows for worker_checks in row['arms']['helper'][role]['workers']
                          for check in worker_checks]
        roles[role] = {'worker_offers': len(helper), 'max_per_worker_p50_us': max(helper), 'median_of_worker_p50_us': median(helper),
                       'all_workers_within_100_us': max(helper) <= 100,
                       'helper_loaded_for_all_checks': all(check['probe_loaded'] for check in exact_receipts),
                       'aa_delta_us': _ci(pairs('control_a1', 'control_a2'), median),
                       'helper_minus_original_delta_us': _ci(pairs('control_a1', 'helper'), median)}
    return {'blocks': len(rows), 'roles': roles,
            'all_workers_within_100_us': all(item['all_workers_within_100_us'] and item['helper_loaded_for_all_checks']
                                            for item in roles.values())}


def attach_canary(report, _late_events, _limit_ns):
    report['without_late_blocks'] = _summarize([row for row in report['blocks'] if not row['canary_late']])
    return report


def run(args):
    with TemporaryDirectory(prefix='opus-b6-', dir=ROOT / '.cache') as name:
        folder = Path(name)
        source = storage.create(folder / 'source.opusasm', assembly_fixtures.assembly('small'))
        evidence = _scan_paths(folder, source)
        part = model.new_document()
        stage = model.evaluate(part).stage
        rows = []
        random = Random(1729)
        for index in range(args.blocks):
            order = ARMS if random.getrandbits(1) else ARMS[::-1]
            started = perf_counter_ns()
            arms = {arm: _arm(arm, args, folder / f'{index}-{arm}', source, part, stage) for arm in order}
            rows.append({'block': index, 'block_start_ns': started, 'block_end_ns': perf_counter_ns(),
                         'order': order, 'arms': arms})
            print(f'B6 proefblok {index + 1}/{args.blocks}', flush=True)
    return {'coverage': evidence, 'blocks': rows, 'all_blocks': _summarize(rows),
            'native_binaries_sha256': {path.name: sha256(path.read_bytes()).hexdigest() for path in (args.probe, args.launcher)}}


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('--probe', required=True, type=Path)
    parser.add_argument('--launcher', required=True, type=Path)
    parser.add_argument('--blocks', default=20, type=int)
    parser.add_argument('--output', required=True, type=Path)
    args = parser.parse_args()
    args.probe, args.launcher = args.probe.absolute(), args.launcher.absolute()
    if not args.probe.is_file() or not args.launcher.is_file():
        parser.error('Gebruik de gebouwde Windows-probe en rekenlauncher')
    with args.output.open('x', encoding='utf-8', newline='\n') as stream:
        json.dump(run(args), stream, indent=2, allow_nan=False)
        stream.write('\n')


if __name__ == '__main__':
    main()
