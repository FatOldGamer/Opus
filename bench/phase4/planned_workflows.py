"""Repeat the registered large Opus actions with and without process planning."""

from argparse import ArgumentParser
from contextlib import ExitStack
from pathlib import Path
from platform import platform, processor
from random import Random
from tempfile import TemporaryDirectory

from . import benchmark, contracts
from .statistics import _duration_summary, bootstrap_ratio


SEED = 1729
VARIANTS = ('serial', 'planner')


def _equivalence(task, witnesses):
    serial, planned = (witnesses[name] for name in VARIANTS)
    if serial == planned:
        return {'equivalent': True, 'identical_witness': True}
    if task == contracts.DRAWING:
        other_fields = set(serial) - {'views'}
        annotations_and_source = set(serial) == set(planned) and all(serial[key] == planned[key] for key in other_fields)
        frames = serial['views'].keys() == planned['views'].keys() and all(
            {key: value for key, value in view.items() if key != 'polylines'}
            == {key: value for key, value in planned['views'][name].items() if key != 'polylines'}
            for name, view in serial['views'].items()
        )
        layers = contracts.compare_drawing_projection(serial['views'], planned['views'])
        return {'equivalent': annotations_and_source and frames and layers['equivalent'],
                'identical_witness': False, 'annotations_and_source': annotations_and_source,
                'frames_and_scopes': frames, 'layers': layers}
    return {'equivalent': False, 'identical_witness': False}


def _expected_route(task, variant, row):
    info = row['diagnostics']
    if task == contracts.ASSEMBLY:
        return info['exact_definitions_for_edit'] == 1 and info['planner']['mode'] == 'inline'
    if variant == 'serial':
        return info['hlr_calls'] == 24 and info['planner_mode'] == 'inline'
    return info['hlr_calls'] == info['planner_jobs'] == 24 and info['planner_slots'] > 1


def run_task(task, source, output, trials):
    output.mkdir(parents=True)
    source_hash = benchmark._file_sha256(source)
    benchmark._write_json(output / 'protocol.json', {
        **benchmark._configurations([task]), 'task': task, 'scheduled_pairs': trials,
        'mode': 'same-host-opus-serial-and-planner', 'source_sha256': source_hash,
        'variants': VARIANTS, 'host': {'os': platform(), 'processor': processor()},
        'action_limit_ms': benchmark.TIMEOUT_MS[task], 'grouped_order_seed': SEED,
        'drawing_preparation': 'one immutable edited revision per variant, reopened and preloaded for every action',
    })
    random = Random(SEED)
    rows = []
    groups = []
    accepted = 0
    with (output / 'results.jsonl').open('x', encoding='utf-8') as stream:
        def append(row):
            stream.write(contracts.canonical_json(row) + '\n')
            stream.flush()
            rows.append(row)

        try:
            with TemporaryDirectory(prefix='.workflows-', dir=output) as workspace, ExitStack() as stack:
                runners = {}
                for variant in VARIANTS:
                    directory = Path(workspace) / variant
                    directory.mkdir()
                    runners[variant] = stack.enter_context(benchmark.prepare_opus(
                        task, directory, source, parallel=variant == 'planner', replay_changed_source=True,
                        qualify_baseline=task == contracts.DRAWING))
                for block in range(1, trials + 1):
                    order = list(VARIANTS)
                    random.shuffle(order)
                    group, witnesses = {}, {}
                    for position, variant in enumerate(order):
                        row, witness = benchmark._measure(task, runners[variant], block, position, source_hash)
                        row['variant'] = variant
                        if row['status'] == 'ok' and not _expected_route(task, variant, row):
                            row.update(status='non_equivalent', notes='Onverwachte planner- of laadroute')
                        append(row)
                        group[variant] = row
                        witnesses[variant] = witness
                        if block == 1 and witness is not None:
                            benchmark._write_json(output / f'{variant}-witness.json', witness)
                        print(f'{task} {block}/{trials} {variant} {row["status"]} {row["duration_ms"]} ms', flush=True)
                        if row['status'] != 'ok':
                            break
                    if len(group) != 2 or any(row['status'] != 'ok' for row in group.values()):
                        break
                    equivalence = _equivalence(task, witnesses)
                    groups.append({'block': block, **equivalence})
                    if not equivalence['equivalent']:
                        break
                    accepted += 1
        except Exception as error:
            append(benchmark._row(task, 0, 0, 'opus', 'failed', variant=None,
                                  notes=f'{type(error).__name__}: {error}'))
    unchanged = benchmark._file_sha256(source) == source_hash
    timings = {mode: [row['duration_ms'] for row in rows
                      if row['variant'] == mode and 1 <= row['block'] <= accepted] for mode in VARIANTS}
    comparison = None
    if accepted >= 2:
        blocks = (([planned], [serial]) for planned, serial in zip(timings['planner'], timings['serial'], strict=True))
        comparison = bootstrap_ratio(blocks)
    result = {'complete': accepted == trials and unchanged and len(rows) == 2 * trials,
              'scheduled_pairs': trials, 'accepted_pairs': accepted, 'source_unchanged': unchanged,
              'action_limit_ms': benchmark.TIMEOUT_MS[task],
              'timings': {mode: _duration_summary(timings[mode]) for mode in VARIANTS},
              'planner_over_serial_p95': comparison, 'equivalence': groups}
    benchmark._write_json(output / 'summary.json', result)
    return result['complete']


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('--task', action='append', choices=(contracts.ASSEMBLY, contracts.DRAWING))
    parser.add_argument('--trials', type=int, default=60)
    parser.add_argument('--source', type=Path, default=benchmark.ROOT / 'phase2/.fixtures/large.opusasm')
    parser.add_argument('--output', type=Path, required=True)
    options = parser.parse_args()
    if options.trials < 1 or not options.source.is_file() or options.output.exists():
        parser.error('Gebruik een positief aantal, een bekende bron en een nieuwe uitvoermap')
    tasks = tuple(dict.fromkeys(options.task or (contracts.ASSEMBLY, contracts.DRAWING)))
    completed = [run_task(task, options.source, options.output / task, options.trials) for task in tasks]
    return 0 if all(completed) else 1


if __name__ == '__main__':
    raise SystemExit(main())
