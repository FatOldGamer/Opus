"""Verify native OCCT overlap, cancellation and ownership in the isolated E3 worker."""

from argparse import ArgumentParser
from collections import Counter, defaultdict
from dataclasses import replace
from hashlib import file_digest
from io import BytesIO
import json
from math import ceil, isclose, pi
import os
from pathlib import Path
from platform import platform, processor
from statistics import median
from subprocess import run
import sys

from OCP.BRep import BRep_Builder
from OCP.BRepAdaptor import BRepAdaptor_Surface
from OCP.BRepTools import BRepTools
from OCP.TopAbs import TopAbs_FACE
from OCP.TopoDS import TopoDS, TopoDS_Shape
from OCP.TopTools import TopTools_FormatVersion

from phase0 import geometry
from phase1 import features, fixtures, model, references


HERE = Path(__file__).resolve().parent
NAMES = ('face', 'top', 'bottom',
         'bottom:A→B', 'bottom:B→C', 'bottom:C→D', 'bottom:A→D',
         'top:A→B', 'top:B→C', 'top:C→D', 'top:A→D',
         'front_bottom', 'front_top', 'rear_bottom', 'rear_top',
         'left_bottom', 'left_top', 'right_bottom', 'right_top', 'edge')


def sha(path):
    with path.open('rb') as stream:
        return file_digest(stream, 'sha256').hexdigest()


def statistics(values, unit):
    ordered = sorted(values)
    result = {'n': len(values), 'units': unit, 'p50': median(values), 'max': ordered[-1]}
    if len(values) >= 20:
        result['p95'] = ordered[ceil(.95 * len(values)) - 1]
    return result


def close(actual, expected):
    return isclose(actual, expected, abs_tol=1e-6, rel_tol=0)


def _analytic(job, witness):
    width, first, last = job['spec']
    radii = [first, *([1.5] * 148), last]
    volume = 12 * (width * 80 - pi * sum(radius * radius for radius in radii)) - width * (4 - pi)
    expected = [((index // 3 + .5) * width / 50, 20 * (1 + index % 3), radius, 0, 12)
                for index, radius in enumerate(radii)]
    return (witness['counts'] == [1, 157, 150, 20] and close(witness['volume'], volume)
            and all(close(a, b) for a, b in zip(witness['bounds'], (0, 0, 0, width, 80, 12), strict=True))
            and all(close(a, b) for actual, nominal in zip(witness['bores'], expected, strict=True)
                    for a, b in zip(actual, nominal, strict=True))
            and all(row[5] == 1 for row in witness['cut_history'])
            and witness['fillet_history'][14][5] == 0 and witness['fillet_history'][11][5] == 1)


def _literal(stage):
    payload = BytesIO()
    BRepTools.Write_s(stage.shape, payload, False, False, TopTools_FormatVersion.TopTools_FormatVersion_CURRENT)
    return payload.getvalue()


def _bodies_match(first, second):
    # Deep copy can remap the serialization's pcurve table. Re-read both bodies
    # and compare actual solid properties and every analytic face as well.
    body_measurements, faces = [], []
    for data in (first, second):
        shape = TopoDS_Shape()
        BRepTools.Read_s(shape, BytesIO(data), BRep_Builder())
        if shape.IsNull():
            return False
        measurement = geometry.measure(geometry.Stage(shape, {}))
        body_measurements.append(measurement)
        described = []
        for surface in geometry._subshapes(shape, TopAbs_FACE):
            kind = BRepAdaptor_Surface(TopoDS.Face(surface)).GetType().name
            data = geometry._describe(surface)
            described.append((kind, surface.Orientation().value, [*data['bounds'], *data['center'], data['measure']]))
        faces.append(sorted(described, key=lambda row: (row[:2], [round(x, 6) for x in row[2]])))
    before, after = body_measurements
    if not (before['valid'] and after['valid'] and all(before[key] == after[key] for key in ('solids', 'faces', 'edges'))
            and all(close(before[key], after[key]) for key in ('volume', 'surface_area'))
            and all(close(a, b) for key in ('bounds', 'center_of_mass') for a, b in zip(before[key], after[key], strict=True))):
        return False
    return all(left[:2] == right[:2] and all(close(a, b) for a, b in zip(left[2], right[2], strict=True))
               for left, right in zip(*faces, strict=True))


def _production_reference(spec):
    width, first, last = spec
    part = fixtures.plate(150)
    for parameter, value in (('breedte', width), ('radius_eerste', first), ('radius_laatste', last)):
        part = model.update_parameter(part, parameter, f'{value:g} mm')
    part = replace(part, features=(*part.features, model.Feature('E3 fillet', 'fillet', (('radius', 2.),), 'rear_top')))
    with features.planned_hole_batches(1), references.eager_history():
        result = model.evaluate(part)
    cut = result.features['Gat 150'].stage
    final = result.stage

    def history(stage):
        return [[*(int(stage.ancestry['references'][name][0][key])
                   for key in ('modified', 'generated', 'unchanged', 'deleted', 'accepted')), len(stage.refs[name])]
                for name in NAMES]

    members = []
    for name in NAMES:
        candidates = final.refs[name]
        if len(candidates) == 1:
            candidate = candidates[0]
            description = geometry._describe(candidate)
            members.append([*description['bounds'], description['measure'], candidate.Orientation().value])
        else:
            members.append([0] * 8)
    return history(cut), history(final), members, _literal(final)


def _same_reference(left, right):
    return all(close(a, b) for lvalues, rvalues in zip(left, right, strict=True)
               for a, b in zip(lvalues, rvalues, strict=True))


def assess(rows, evidence, parameters, panic_stderr):
    group = defaultdict(list)
    for row in rows:
        group[row['kind']].append(row)
    inherited, mismatches = Counter(), Counter()
    jobs = {row['id']: row for row in group['job']}
    geometry = {row['id']: row for row in group['geometry']}
    full_count = parameters['full_waves'] * 4
    cancel_count = parameters['cancel_waves'] * 4
    if len(jobs) != full_count + cancel_count or set(geometry) != set(range(full_count)):
        mismatches['scheduled_job_coverage'] += 1
    for index, witness in geometry.items():
        inherited['analytic_full_bodies'] += 1
        if not _analytic(jobs[index], witness):
            mismatches['analytic_geometry'] += 1

    parity = []
    for index in range(4):
        threaded = evidence / f'worker-{index}.brep'
        serial = evidence / f'serial-{index}.brep'
        worker_bytes, serial_bytes = threaded.read_bytes(), serial.read_bytes()
        cut, fillet, members, python = _production_reference(jobs[index]['spec'])
        witness = geometry[index]
        row = {'id': index, 'spec': jobs[index]['spec'], 'tracked_references': len(NAMES),
               'worker_sha256': sha(threaded), 'serial_sha256': sha(serial),
               'native_threaded_serial_bytes_equal': worker_bytes == serial_bytes,
               'production_brep_bytes_equal': worker_bytes == python,
               'production_semantic_geometry_equal': _bodies_match(worker_bytes, python),
               'cut_history_equal': cut == witness['cut_history'],
               'fillet_history_equal': fillet == witness['fillet_history'],
               'final_reference_members_equal': _same_reference(members, witness['members'])}
        for key in ('native_threaded_serial_bytes_equal', 'production_semantic_geometry_equal', 'cut_history_equal', 'fillet_history_equal',
                    'final_reference_members_equal'):
            if not row[key]:
                mismatches[key] += 1
        parity.append(row)
        inherited['production_shadow_bodies'] += 1
        inherited['production_shadow_named_references'] += len(NAMES)

    cancel_offers = {row['id']: row for row in group['cancel_offer']}
    cancel_outcomes = {row['id']: row for row in group['cancel_outcome']}
    delays = []
    for index in range(full_count, full_count + cancel_count):
        row = jobs[index]
        begin, exit, checks, request, seen, user_break = row['cut']
        confirmed = (row['status'] == 'cancelled' and begin < request <= seen <= exit <= row['returned'] <= row['received']
                     and checks > 1 and user_break == 1 and cancel_offers[index]['at'] == request)
        if not confirmed:
            mismatches['native_cancel_not_confirmed'] += 1
        outcome = cancel_outcomes[index]
        if outcome['committed'] != outcome['previous']:
            mismatches['cancel_changed_publication'] += 1
        delays.append({'id': index, 'delay_class_ms': cancel_offers[index]['delay_ms'],
                       'request_to_user_break_ms': (seen - request) / 1e6,
                       'request_to_worker_return_ms': (row['returned'] - request) / 1e6,
                       'request_to_owner_receipt_ms': (row['received'] - request) / 1e6})

    parallel, current, publication, service = [], {}, [], []
    overlap_cycles = {row['first_job']: row for row in group['overlap_cycles']}
    stale_accepts = 0
    for row in group['publish']:
        index, slot, latest = row['id'], row['slot'], row['id'] % 4 != 0
        if row['accepted'] and not latest:
            stale_accepts += 1
        if row['accepted'] is not latest or row['previous'] != current.get(slot, 0):
            mismatches['publish_order'] += 1
        if latest:
            current[slot] = jobs[index]['generation']
            publication.append(row['end'] - row['start'])
            service.append(100 * publication[-1] / (row['native_ns'] + publication[-1]))
        if row['committed'] != current.get(slot, 0):
            mismatches['committed_generation'] += 1
        if row['active']:
            members = [jobs[active] for active in row['active']]
            cycles = overlap_cycles[row['active'][0]]
            positive = (len({item[0] for item in cycles['before'] if item[0]}) == 4
                        and all(a[0] == b[0] and 0 < a[1] < b[1]
                                for a, b in zip(cycles['before'], cycles['after'], strict=True)))
            if (len({item['worker'] for item in members}) != 4
                    or not all(item['cut'][0] <= row['start'] <= row['end'] <= item['cut'][1]
                               and item['cut'][2] > 0 for item in members)):
                mismatches['four_worker_publish_overlap'] += 1
            if not positive or not all(cycles['observed'] < item['cut'][1] for item in members):
                mismatches['native_cycles_during_overlap'] += 1
            parallel.append({'id': index, 'active_job_ids': row['active'],
                             'worker_cycles_advanced': positive,
                             'common_boolean_overlap_ms': (min(item['cut'][1] for item in members)
                                                           - max(item['cut'][0] for item in members)) / 1e6})
    if len(parallel) != parameters['full_waves'] - 1:
        mismatches['missing_owner_overlap_sample'] += 1

    final, memory = group['final'][0], group['memory_summary'][0]
    made, dropped, full, shared, deep, tokens_made, tokens_dropped = final['counters']
    if (made != dropped or tokens_made != tokens_dropped or full != full_count + cancel_count + 4
            or memory['shared_clones'] + memory['deep_clones'] != parameters['lifecycle_cycles']):
        mismatches['native_lifetime'] += 1
    memory['input_brep_sha256'] = sha(evidence / 'lifecycle-input.brep')
    memory['final_brep_sha256'] = sha(evidence / 'lifecycle-final.brep')
    initial_brep, final_brep = ((evidence / f'lifecycle-{label}.brep').read_bytes() for label in ('input', 'final'))
    memory['literal_brep_equal'] = initial_brep == final_brep
    memory['actual_geometry_equal'] = _bodies_match(initial_brep, final_brep)
    if not memory['actual_geometry_equal']:
        mismatches['lifecycle_geometry'] += 1
    if (final['caught_panics'] != panic_stderr or panic_stderr != len(group['panic'])
            or not all(row['status'] == 8 and row['committed'] == current[0] for row in group['panic'])):
        mismatches['caught_boundary_panic'] += 1

    timings = {key: statistics([row[key] for row in delays], 'ms') for key in (
        'request_to_user_break_ms', 'request_to_worker_return_ms', 'request_to_owner_receipt_ms')}
    timings['accepted_publish'] = statistics(publication, 'ns')
    timings['publish_share_of_actual_native_evaluation_plus_publication'] = statistics(service, 'percent')
    timings['completed_native_evaluation'] = statistics([(jobs[i]['returned'] - jobs[i]['start']) / 1e6
                                                         for i in geometry], 'ms')
    return {'correctness_verified': not mismatches, 'oracle_mismatches': sum(mismatches.values()),
            'mismatches_by_class': dict(mismatches), 'silent_stale_accepts': stale_accepts,
            'assessed': dict(inherited), 'native_worker_concurrency': parallel,
            'committed_full_generations': len(publication), 'stale_full_results': full_count - len(publication),
            'full_native_inputs': len({tuple(row['spec']) for row in jobs.values() if row['status'] == 'ok'}),
            'cancellation_independent_cases': len({(*jobs[row['id']]['spec'], row['delay_class_ms']) for row in delays}),
            'cancellation_delay_classes': dict(Counter(row['delay_class_ms'] for row in delays)),
            'cancellation_samples': delays, 'timing': timings, 'independent_production_shadow': parity,
            'lifetime': {'owned_body_wrappers_created': made, 'owned_body_wrappers_destroyed': dropped,
                         'native_control_tokens_created': tokens_made, 'native_control_tokens_destroyed': tokens_dropped,
                         'full_brep_evaluations_started': full, 'shared_tshape_copies': shared,
                         'deep_tshape_copies': deep, 'actually_caught_rust_panics': final['caught_panics']},
            'process_memory': memory}


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('native_exe', type=Path)
    parser.add_argument('--kernel-dir', type=Path, required=True)
    parser.add_argument('--wheel-dir', type=Path, default=Path(sys.prefix) / 'Lib/site-packages/cadquery_ocp_novtk.libs')
    parser.add_argument('--evidence', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--build-report', type=Path)
    parser.add_argument('--full-waves', type=int, default=6)
    parser.add_argument('--cancel-waves', type=int, default=6)
    parser.add_argument('--lifecycle-cycles', type=int, default=100_000)
    args = parser.parse_args()
    if (not args.native_exe.is_file() or not args.kernel_dir.is_dir() or not args.wheel_dir.is_dir()
            or args.evidence.exists() or args.output.exists() or args.full_waves < 2 or args.cancel_waves < 1
            or args.lifecycle_cycles < 100):
        parser.error('Choose an E3 native release, both DLL directories, valid counts and new artifact paths')
    files = [*HERE.rglob('*.rs'), *HERE.rglob('Cargo.toml'), HERE / 'Cargo.lock', HERE / 'CMakeLists.txt', HERE / 'kernel.cpp',
             HERE / 'verify.py', HERE / 'build.ps1', Path(model.__file__), Path(features.__file__), Path(fixtures.__file__),
             Path(geometry.__file__), Path(references.__file__)]
    root = HERE.parents[1]
    hashes = {path.relative_to(root).as_posix(): sha(path) for path in sorted(files)}
    parameters = {name: getattr(args, name) for name in ('full_waves', 'cancel_waves', 'lifecycle_cycles')}
    env = {**os.environ, 'PATH': os.pathsep.join((str(args.kernel_dir.resolve()), str(args.wheel_dir.resolve()), os.environ['PATH']))}
    native = run([str(args.native_exe.resolve()), str(args.evidence.resolve()), *map(str, parameters.values())],
                 env=env, encoding='utf-8', capture_output=True, timeout=160)
    evidence = args.evidence.resolve()
    evidence.mkdir(exist_ok=True)
    (evidence / 'stdout.ndjson').write_text(native.stdout, encoding='utf-8')
    (evidence / 'stderr.txt').write_text(native.stderr, encoding='utf-8')
    if native.returncode:
        raise RuntimeError(f'E3 native process failed with exit {native.returncode}\n{native.stderr}')
    raw = [json.loads(line) for line in native.stdout.splitlines()]
    verdict = assess(raw, evidence, parameters, native.stderr.count('Opus E3 intentional test feature panic'))
    if hashes != {path.relative_to(root).as_posix(): sha(path) for path in sorted(files)}:
        raise RuntimeError('A source changed during E3')
    report = {'host': {'platform': platform(), 'processor': processor()}, 'source_sha256': hashes,
              'native_exe_sha256': sha(args.native_exe), 'kernel_shim_sha256': sha(args.kernel_dir / 'opus_e3_kernel.dll'),
              'occt_wheel_sha256': {path.name: sha(path) for path in sorted(args.wheel_dir.glob('TK*.dll'))},
              'protocol': parameters, 'independent_oracles': verdict,
              'native_trace_sha256': sha(evidence / 'stdout.ndjson'), 'native_trace': raw}
    if args.build_report is not None:
        build = json.loads(args.build_report.read_text(encoding='utf-8-sig'))
        if any(build[key] != report[key] for key in ('native_exe_sha256', 'kernel_shim_sha256')):
            raise RuntimeError('The measured build did not produce the tested executable and shim')
        report['build'] = build
    with args.output.open('x', encoding='utf-8') as stream:
        json.dump(report, stream, indent=2, allow_nan=False)
        stream.write('\n')
    print(json.dumps({key: value for key, value in verdict.items() if key != 'cancellation_samples'}, indent=2))
    return 0 if verdict['correctness_verified'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
