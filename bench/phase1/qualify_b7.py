"""Verify the fixed-path OCCT helper on normal editor and worker startup."""

from argparse import ArgumentParser
from hashlib import sha256
from importlib.util import module_from_spec, spec_from_file_location
import json
import os
from pathlib import Path
from shutil import copyfile
from statistics import median
from subprocess import CREATE_NO_WINDOW, run as run_child
import sys
from tempfile import TemporaryDirectory
from time import perf_counter_ns
from unittest.mock import patch

from phase2 import fixtures as assembly_fixtures, storage

from . import model
from .occt_runtime import _helper_path, iterator_end_us
from .planner import Planner, available_physical_cpus
from .planner_worker import PartJob, _serve
from .qualify_b6 import PROFILES, ROOT, _must, _other_roles, _receipts


_RECEIPTS = 'OPUS_OCCT_ITERATOR_RECEIPTS'
_LEGACY_PROBE = 'OPUS_OCCT_ITERATOR_IMPORT_PROBE'
_LATE_NAME = '_opus_occt_iterator_late_b7'


def _late_work(_threads):
    def run(payload, announce):
        announce()
        module = sys.modules.get(_LATE_NAME)
        late = module is None
        if late:
            spec = spec_from_file_location(_LATE_NAME, payload)
            module = module_from_spec(spec)
            spec.loader.exec_module(module)
            sys.modules[_LATE_NAME] = module
        p50 = iterator_end_us()
        preserved = False
        try:
            module.raise_own_error()
        except ValueError as error:
            preserved = str(error) == 'Late native plugin exception 0'
        return {'pid': os.getpid(), 'native_late_import': late, 'pre_monitor_p50_us': p50,
                'foreign_exception_preserved': preserved}

    return run


def _late_worker(connection, threads, cpus):
    _serve(connection, threads, cpus, _late_work)


def _late_test(path, folder):
    cpus = available_physical_cpus()[:1] or None
    with Planner(slots=1, threads_per_job=1, cpus=cpus, worker_target=_late_worker, budget=False) as planner:
        before = planner.submit(path).result(timeout=25)
        after = planner.submit(path).result(timeout=25)
        records = _receipts(folder, before['pid'])
    role = records[0]['role']
    return {'native_extension': path.name, 'worker_pid': before['pid'], 'role': role, 'startup': records[0],
            'before_restore': before, 'after_restore': after, 'monitor': records[-1],
            'restored': (before['pid'] == after['pid'] and before['native_late_import'] and not after['native_late_import']
                         and before['foreign_exception_preserved'] and after['foreign_exception_preserved']
                         and before['pre_monitor_p50_us'] > 100 and after['pre_monitor_p50_us'] <= 100
                         and len(records) >= 2 and records[-1]['helper']['translator_moved']
                         and records[-1]['terminal_next_us_p50'] <= 100)}


def _exact_roles(launcher, folder, part):
    cpus = available_physical_cpus()
    threads = min(4, len(cpus)) or 1
    slots = max(1, len(cpus) // threads)
    landing = cpus[:slots * threads] or None
    answer = {}
    for profile, extra in PROFILES:
        config = {'OPUS_ALLOCATOR_PROFILE': profile, 'OPUS_ALLOCATOR_EXTRA_MIB': str(extra),
                  'OPUS_ALLOCATOR_BASE_MIB': '192', 'OPUS_ALLOCATOR_PROFILE_LAUNCHER': str(launcher)}
        with patch.dict(os.environ, config):
            with Planner(slots=slots, threads_per_job=threads, cpus=landing, budget=False) as planner:
                work = planner.map_jobs([PartJob(part)] * len(planner.workers))
                _must(all(item['measure']['valid'] for item in work), 'Ongeldige exacte proefplaat')
                records = [_receipts(folder, item['occt_iterator_runtime']['pid']) for item in planner.workers]
                answer[f'exact_{profile}{extra}'] = {'workers': records, 'selected_allocator': planner.allocator.profile,
                                                     'strategy': planner.allocator.strategy,
                                                     'slots': len(planner.workers), 'threads': threads}
    return answer


def _editor_child():
    import tkinter
    from .__main__ import main as start_editor

    regular = tkinter.Tk

    class HiddenEditor(regular):
        def __init__(self):
            super().__init__()
            self.withdraw()

        def mainloop(self, n=0):
            self.after(300, lambda: self.tk.call(self.protocol('WM_DELETE_WINDOW')))
            super().mainloop(n)

    tkinter.Tk = HiddenEditor
    sys.argv = ['phase1']
    start_editor()
    print(os.getpid(), flush=True)


def _editor_test(folder):
    result = run_child([sys.executable, '-B', '-m', __spec__.name, '_editor'], cwd=ROOT, capture_output=True,
                       text=True, encoding='utf-8', errors='replace', timeout=30, creationflags=CREATE_NO_WINDOW)
    _must(result.returncode == 0, f'Standaardeditor kon niet starten: {result.stderr}')
    pid = int(result.stdout.strip().splitlines()[-1])
    return {'workers': [_receipts(folder, pid)], 'window': 'withdrawn'}


def _production_self_tests(folder):
    control = folder / 'without_helper'
    scripts = control / 'Scripts'
    dependencies = control / 'Lib' / 'site-packages'
    scripts.mkdir(parents=True)
    dependencies.mkdir(parents=True)
    copyfile(Path(sys.prefix) / 'pyvenv.cfg', control / 'pyvenv.cfg')
    (dependencies / 'opus-qualification.pth').write_text(str(Path(sys.prefix) / 'Lib' / 'site-packages') + '\n',
                                                         encoding='utf-8')
    alternative = scripts / 'python.exe'
    copyfile(sys.executable, alternative)
    outcomes = {}
    for name, python in (('present', sys.executable), ('absent', alternative)):
        started = perf_counter_ns()
        result = run_child([python, '-B', '-m', 'phase1', '--occt-self-test'], cwd=ROOT, capture_output=True,
                           text=True, encoding='utf-8', errors='replace', timeout=20, creationflags=CREATE_NO_WINDOW)
        outcomes[name] = {'start_ns': started, 'end_ns': perf_counter_ns(), 'returncode': result.returncode,
                          'stdout': result.stdout, 'stderr': result.stderr, 'python': str(python)}
    return {**outcomes, 'passes_present': outcomes['present']['returncode'] == 0,
            'fails_absent': outcomes['absent']['returncode'] != 0
                            and 'iteratorhelper ontbreekt naast' in outcomes['absent']['stderr']}


def _summarize(blocks, criteria):
    if not blocks:
        return {'blocks': 0, 'roles': {}, 'all_workers_within_budget': None}
    roles = {}
    for role in (*criteria['roles'], 'editor'):
        workers = [worker for row in blocks for worker in row['roles'][role]['workers']]
        receipts = [record for worker in workers for record in worker]
        start = [worker[0]['helper'] for worker in workers]
        worst = [max(receipt['terminal_next_us_p50'] for receipt in worker) for worker in workers]
        import_times = [item['import_ns'] / 1e6 for item in start if item['import_ns'] is not None]
        commit = [item['private_commit_delta_bytes'] for item in start if item['private_commit_delta_bytes'] is not None]
        roles[role] = {'workers': len(workers), 'max_per_worker_p50_us': max(worst),
                       'within_budget': all(receipt['passes'] and receipt['probe_loaded'] and
                                            receipt['terminal_next_us_p50'] <= criteria['max_worker_terminal_p50_us']
                                            for receipt in receipts),
                       'median_helper_import_ms': median(import_times) if import_times else None,
                       'median_helper_private_commit_delta_bytes': median(commit) if commit else None,
                       'worker_startup_measurements': len(import_times), 'worker_memory_measurements': len(commit)}
    return {'blocks': len(blocks), 'roles': roles,
            'all_workers_within_budget': all(role['within_budget'] for role in roles.values())}


def postprocess(report, _samples, _limit):
    report['without_late_blocks'] = _summarize([row for row in report['blocks'] if not row['canary_late']],
                                               report['criteria'])
    return report


def qualify(launcher, late, blocks):
    criteria_path = ROOT / 'audit' / 'criteria' / 'ronde-a9-e7.json'
    criteria = json.loads(criteria_path.read_bytes())['b7']
    helper = _helper_path()
    with TemporaryDirectory(prefix='opus-b7-', dir=ROOT / '.cache') as name, patch.dict(os.environ):
        os.environ.pop(_LEGACY_PROBE, None)
        folder = Path(name)
        source = storage.create(folder / 'source.opusasm', assembly_fixtures.assembly('small'))
        part = model.new_document()
        stage = model.evaluate(part).stage
        warm = folder / 'controls'
        warm.mkdir()
        os.environ[_RECEIPTS] = str(warm)
        controls = _production_self_tests(warm)
        late_result = _late_test(late, warm)
        rows = []
        for index in range(blocks):
            ended_at = folder / f'block-{index + 1}'
            ended_at.mkdir()
            os.environ[_RECEIPTS] = str(ended_at)
            started = perf_counter_ns()
            roles = {**_exact_roles(launcher, ended_at, part), **_other_roles(ended_at, source, stage),
                     'editor': _editor_test(ended_at)}
            rows.append({'block': index, 'block_start_ns': started, 'block_end_ns': perf_counter_ns(), 'roles': roles})
            print(f'B7 standaardstart {index + 1}/{blocks}', flush=True)
    summary = _summarize(rows, criteria)
    return {'schema': 'occt-iterator-standard-b7', 'legacy_activation_variable_absent': True,
            'criteria': criteria, 'blocks': rows, 'all_blocks': summary, 'self_tests': controls,
            'late_import': late_result, 'bin_sha256': {path.name: sha256(path.read_bytes()).hexdigest()
                                                     for path in (helper, late, launcher)},
            'acceptance': {'accepted': (summary['all_workers_within_budget'] and controls['passes_present']
                                        and controls['fails_absent'] and late_result['restored']
                                        and all(role['worker_startup_measurements'] and role['worker_memory_measurements']
                                                for role in summary['roles'].values()))}}


def main():
    if sys.argv[1:] == ['_editor']:
        _editor_child()
        return
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('--launcher', type=Path, required=True)
    parser.add_argument('--late-extension', type=Path, required=True)
    parser.add_argument('--blocks', type=int, default=4)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    if args.blocks < 1:
        parser.error('Use at least one standard launch per role')
    report = qualify(args.launcher.resolve(), args.late_extension.resolve(), args.blocks)
    with args.output.open('x', encoding='utf-8', newline='\n') as stream:
        json.dump(report, stream, indent=2, allow_nan=False)
        stream.write('\n')


if __name__ == '__main__':
    main()
