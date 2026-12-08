"""Measure the cost of the binding's terminal iterator call at startup."""

from importlib.machinery import EXTENSION_SUFFIXES, ExtensionFileLoader
from importlib.util import module_from_spec, spec_from_file_location
import json
from os import environ, getpid
from pathlib import Path
from statistics import median
import sys
from time import perf_counter_ns

from OCP.collections import List_TopoDS_Shape


TERMINATION_BUDGET_US = 100.0
_native_import_epoch = 0
_HELPER_NAME = '_opus_occt_iterator_runtime'


class IteratorLatencyError(RuntimeError):
    """The binding missed the iterator latency budget."""


def iterator_end_samples_ns(samples=33):
    values = List_TopoDS_Shape()
    end = object()
    next(iter(values), end)  # Prime Python and the binding before sampling.
    times = []
    for _ in range(samples):
        iterator = iter(values)
        started = perf_counter_ns()
        item = next(iterator, end)
        times.append(perf_counter_ns() - started)
        if item is not end:
            raise RuntimeError('De lege OCCT-lijst leverde een element op')
    return times


def iterator_end_us(samples=33):
    return median(iterator_end_samples_ns(samples)) / 1000


def verify_iterator_runtime():
    return IteratorRuntimeMonitor('OCCT-zelftest').check()['terminal_next_us_p50']


def _native_imports():
    return frozenset((name, id(module)) for name, module in tuple(sys.modules.items())
                     if isinstance(getattr(getattr(module, '__spec__', None), 'loader', None), ExtensionFileLoader))


def _note_native_import(event, args):
    global _native_import_epoch
    if event == 'import' and len(args) > 1 and isinstance(args[1], str) and args[1].endswith(tuple(EXTENSION_SUFFIXES)):
        _native_import_epoch += 1


sys.addaudithook(_note_native_import)


def _helper_path():
    directory = Path(sys.executable).absolute().parent
    for suffix in EXTENSION_SUFFIXES:
        candidate = directory / (_HELPER_NAME + suffix)
        if candidate.is_file():
            return candidate
    raise IteratorLatencyError(f'OCCT-iteratorhelper ontbreekt naast {sys.executable}. Bouw phase1/build_occt_iterator.ps1.')


def _load_helper():
    path = _helper_path()
    loaded = sys.modules.get(_HELPER_NAME)
    if loaded is not None:
        if not Path(loaded.__file__).samefile(path):
            raise IteratorLatencyError('Er is al een OCCT-iteratorhelper vanaf een andere locatie geladen')
        return loaded
    try:
        spec = spec_from_file_location(_HELPER_NAME, path)
        module = module_from_spec(spec)
        spec.loader.exec_module(module)
    except (ImportError, OSError) as error:
        raise IteratorLatencyError(f'OCCT-iteratorhelper kan niet worden geladen: {error}') from error
    sys.modules[_HELPER_NAME] = module
    return module


def _activate_helper(measure_commit):
    sense = None
    try:
        if measure_commit and sys.platform == 'win32' and _HELPER_NAME not in sys.modules:
            from phase2.metrics import ProcessMemory

            sense = ProcessMemory()
        before = sense.sample() if sense is not None else None
        was_loaded = _HELPER_NAME in sys.modules
        start = perf_counter_ns()
        module = _load_helper()
        loaded = perf_counter_ns()
        moved = module.restore()
        finished = perf_counter_ns()
        after = sense.sample() if sense is not None else None
        return {'path': module.__file__, 'import_ns': None if was_loaded else loaded - start,
                'restore_ns': finished - loaded, 'translator_moved': moved,
                'private_commit_before_bytes': before, 'private_commit_after_bytes': after,
                'private_commit_delta_bytes': after - before if before is not None else None}
    finally:
        if sense is not None:
            sense.close()


class IteratorRuntimeMonitor:
    """Check after worker setup and again when a native extension was loaded."""

    def __init__(self, role):
        self.role = role
        self.module_count = -1
        self.import_epoch = -1
        self.native_imports = None
        self.report = None
        self.check_count = 0

    def check(self):
        if self.module_count != len(sys.modules) or self.import_epoch != _native_import_epoch:
            imports = _native_imports()
            if imports != self.native_imports or self.import_epoch != _native_import_epoch:
                receipt_dir = environ.get('OPUS_OCCT_ITERATOR_RECEIPTS')
                before_probe = sorted(name for name, _ in imports) if _HELPER_NAME not in sys.modules else None
                helper = _activate_helper(bool(receipt_dir))
                imports = _native_imports()
                raw_ns = iterator_end_samples_ns() if receipt_dir else None
                measured = median(raw_ns) / 1000 if raw_ns is not None else iterator_end_us()
                self.native_imports = imports
                self.report = {'pid': getpid(), 'role': self.role, 'terminal_next_us_p50': measured,
                               'budget_us': TERMINATION_BUDGET_US, 'passes': measured <= TERMINATION_BUDGET_US,
                               'helper': helper}
                if receipt_dir:
                    self.check_count += 1
                    receipt = Path(receipt_dir) / f'{getpid()}-{self.check_count}.json'
                    temporary = receipt.with_suffix('.tmp')
                    data = {**self.report, 'samples_ns': raw_ns, 'native_import_epoch': _native_import_epoch,
                            'native_before_probe': before_probe, 'probe_loaded': _HELPER_NAME in sys.modules,
                            'native_modules': sorted(name for name, _ in imports)}
                    temporary.write_text(json.dumps(data), encoding='utf-8')
                    temporary.replace(receipt)
                status = 'binnen grens' if self.report['passes'] else 'boven grens'
                print(f'Opus OCCT {self.role} (PID {getpid()}): {measured:.1f} µs p50, {status}.', file=sys.stderr)
            self.module_count = len(sys.modules)
            self.import_epoch = _native_import_epoch
        if not self.report['passes']:
            measured = self.report['terminal_next_us_p50']
            raise IteratorLatencyError(f'Einde van OCCT-iterator kost {measured:.1f} µs p50. '
                                       f'De grens is {TERMINATION_BUDGET_US:.0f} µs.')
        return self.report
