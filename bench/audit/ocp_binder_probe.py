"""Observe pairs of public binding operations during native OCP initialization."""

import argparse
from bisect import bisect_right
import gc
from hashlib import sha256
import json
from pathlib import Path
import re
import subprocess
import sys
import sysconfig
from time import perf_counter_ns as tick
from types import ModuleType
from zipfile import ZipFile


ROOT = Path.cwd()
RELEASE = ROOT / '.cache/open-points-20261203/ocp-source-windows-r1.zip'
INVENTORY = ROOT / 'audit/results/ocp-source-inventory-r1.json'
BUNDLE = ROOT / 'audit/results/opus-audit-vervolg-reproductie-r1.zip'
NATIVE = 'OCP.OCP'
ARMS = ('ordinary', 'mapped_a', 'mapped_aa', 'observed')
WHEEL = 'e2f65aa3b08089cb8570a4c0415fd4976ef2187eb3e0a2cb3c0db1403dc4186e'
SURFACE = '31ff259296995ce9dc53eb59ad79f6521ba119dde723d121ba7f324cadb6bff1'
PINS = {RELEASE: '8dffbda32e5c99478360867c1278b20f51931a1075ae3145d7c0db8dbf9200db',
        INVENTORY: '57276eadde1ce5358ff66755d467b0b56b93c90b76cde12c26f71be1070a63c5',
        BUNDLE: '1463a52d8759c14869455d55288e6d06ae61f1fd8d88d91c7489e70ecd2b13ed'}
HELPER_SHA = 'fc2785e40c713679f5f48afe595878eaeea5d0634fc91103d0f064e3d3a29720'
IDENTITY_SHA = 'ce661c107b21be4abac56443197f9364a84a2a103a9bc3366e9c52fbe36e04a1'


def _legacy():
    with ZipFile(BUNDLE) as bundle:
        helper = bundle.read('source/ocp_loader_probe.py')
        identity = bundle.read('source/ocp-wheel-pe-identity-r1.json')
    if sha256(helper).hexdigest() != HELPER_SHA or sha256(identity).hexdigest() != IDENTITY_SHA:
        raise ValueError('Historical loader observer or wheel identity seal mismatch')
    module = ModuleType('opus_historical_loader')
    exec(compile(helper, 'ocp_loader_probe.py', 'exec'), module.__dict__)
    module.pyinit_rva = json.loads(identity)['named_exports_rva']['PyInit_OCP']
    return module


def source_markers():
    for path, digest in PINS.items():
        if sha256(path.read_bytes()).hexdigest() != digest:
            raise ValueError(f'Seal mismatch for {path.name}')
    inventory = json.loads(INVENTORY.read_bytes())
    if inventory['source_zip_sha256'] != PINS[RELEASE]:
        raise ValueError('Binder inventory and generated source disagree')
    markers = {}
    with ZipFile(RELEASE) as release:
        for event in inventory['main']['events']:
            binder = event.get('binder')
            definitions = inventory['generated_definitions'].get(binder, ())
            if len(definitions) != 1:
                continue
            definition, = definitions
            text = release.read(definition['path']).decode()
            name = definition['module_name_anchor_hint']
            if binder == name:
                if f'main_module.attr("{name}")' not in text:
                    continue
                regex = r'\bklass\s*=\s*m\.attr\("([A-Za-z_]\w*)"\)'
            elif binder == name + '_enums':
                if f'main_module.def_submodule("{name}"' not in text:
                    continue
                regex = r'py::(?:class_|enum_)<[^;()]*?>\s*\(\s*m\s*,\s*"([A-Za-z_]\w*)"'
            else:
                continue
            markers[binder] = {'source': definition['path'], 'main_line': event['line'],
                               'anchors': [[m.group(1), text.count('\n', 0, m.start()) + 1]
                                           for m in re.finditer(regex, text)]}
    return markers


class Observation:
    def __init__(self):
        self.active = False
        self.root = None
        self.modules = {}
        self.records = []

    def observe_create(self, create, loader, spec):
        recorder = self
        get = ModuleType.__getattribute__
        set_attr = ModuleType.__setattr__

        class Child(ModuleType):
            def __getattribute__(self, key):
                if key == '__module__' and key not in get(self, '__dict__'):
                    raise AttributeError(key)
                result = get(self, key)
                if recorder.active and isinstance(result, type):
                    stamp = tick()
                    recorder.records.append(('get', recorder.modules[id(self)][1], key, stamp, tick()))
                return result

            def __setattr__(self, key, value):
                set_attr(self, key, value)
                if recorder.active and isinstance(value, type):
                    stamp = tick()
                    recorder.records.append(('set', recorder.modules[id(self)][1], key, stamp, tick()))

        def attach(key, value, kind):
            if type(value) is ModuleType:
                recorder.modules[id(value)] = (value, key)
                set_attr(value, '__class__', Child)
            if type(value) is Child:
                recorder.records.append((kind, key, None, tick(), tick()))

        class Root(ModuleType):
            def __getattribute__(self, key):
                if key == '__module__' and key not in get(self, '__dict__'):
                    raise AttributeError(key)
                result = get(self, key)
                if recorder.active and isinstance(result, ModuleType):
                    attach(key, result, 'begin_get')
                return result

            def __setattr__(self, key, value):
                set_attr(self, key, value)
                if recorder.active and isinstance(value, ModuleType):
                    attach(key, value, 'begin_set')

        def find_root(phase, _):
            if phase == 'start' and recorder.root is None:
                for obj in gc.get_objects():
                    if type(obj) is ModuleType and get(obj, '__name__') == NATIVE:
                        set_attr(obj, '__class__', Root)
                        recorder.root = obj
                        break

        self.active = True
        gc.callbacks.append(find_root)
        try:
            return create(loader, spec)
        finally:
            self.active = False
            gc.callbacks.remove(find_root)

    def restore(self):
        if self.root is None:
            raise ValueError('Native root was never reached')
        for child, _ in self.modules.values():
            ModuleType.__setattr__(child, '__class__', ModuleType)
        ModuleType.__setattr__(self.root, '__class__', ModuleType)


def match(records, inventory, window):
    """Keep disjoint spans with two distinct, ordered, source-matched type operations."""
    events = []
    current = None
    for action, module, key, begin, end in records:
        if not window['start_ns'] <= begin <= end <= window['end_ns']:
            continue
        if action.startswith('begin_'):
            current = {'binder': module if action == 'begin_get' else module + '_enums', 'module': module,
                       'action': 'get' if action == 'begin_get' else 'set', 'markers': []}
            events.append(current)
        elif current is not None and current['module'] == module and current['action'] == action:
            current['markers'].append((key, begin, end))
        elif current is not None and current['module'] != module:
            # A different namespace was being used. Do not span the transition.
            current = None
    result = []
    for event in events:
        binder = event['binder']
        anchors = inventory.get(binder, {}).get('anchors', [])
        lines = {}
        for key, line in anchors:
            lines.setdefault(key, []).append(line)
        matched = []
        prior_line = -1
        invalid = False
        for key, begin, end in event['markers']:
            if key not in lines:
                continue
            if matched and matched[-1][0] == key:
                continue
            candidates = lines[key]
            i = bisect_right(candidates, prior_line)
            if i == len(candidates):
                invalid = True
                break
            prior_line = candidates[i]
            matched.append([key, prior_line, begin, end])
        if invalid or len({anchor[0] for anchor in matched}) < 2:
            continue
        result.append({'binder': binder, 'source': inventory[binder]['source'], 'matched': len(matched),
                       'first': matched[0], 'last': matched[-1], 'inclusive_ns': matched[-1][2] - matched[0][3]})
    for left, right in zip(result, result[1:]):
        if left['last'][3] > right['first'][2]:
            raise ValueError('Overlapping source spans')
    return result


def child(mode, manifest, out, provenance):
    legacy = _legacy()
    site = Path(sysconfig.get_paths()['platlib'])
    extension, = (site / 'OCP').glob('OCP.*.pyd')
    source = json.loads(manifest.read_bytes())
    observer = Observation()
    create = legacy.BoundaryLoader.create_module
    if mode == 'observed':
        legacy.BoundaryLoader.create_module = lambda self, spec: observer.observe_create(create, self, spec)
    try:
        receipt = legacy.child('ordinary' if mode == 'ordinary' else 'mapped_boundaries', extension,
                               site / 'cadquery_ocp_novtk.libs', legacy.pyinit_rva, None)
    finally:
        legacy.BoundaryLoader.create_module = create
        if mode == 'observed':
            observer.restore()
    surface = receipt.pop('surface')
    if surface['surface_sha256'] != SURFACE or surface['exported_class_count'] != 5793:
        raise ValueError('The installed wheel surface changed')
    receipt.update(**provenance, arm=mode, surface_sha256=SURFACE, exported_class_count=5793)
    if mode == 'observed':
        window, _ = receipt['loader_boundary']['events']
        spans = match(observer.records, source, window)
        if not spans:
            raise ValueError('No interval contained two source-confirmed distinct operations')
        receipt.update(namespace_spans=spans, interior_inclusive_ns=sum(s['inclusive_ns'] for s in spans),
                       events_in_native=sum(window['start_ns'] <= r[3] <= window['end_ns'] for r in observer.records),
                       exclusive_native_binder_ns=None)
    legacy._save(out, receipt)


def summary(blocks):
    legacy = _legacy()
    groups = {arm: [b['arms'][arm] for b in blocks] for arm in ARMS}
    def native(arm):
        return [r['loader_boundary']['events'][0]['end_ns'] - r['loader_boundary']['events'][0]['start_ns']
                for r in groups[arm]]
    a, aa, b = map(native, ('mapped_a', 'mapped_aa', 'observed'))
    spans = [r['interior_inclusive_ns'] for r in groups['observed']]
    return {'ordinary_import_ns': legacy.interval([r['package_import_ns'] for r in groups['ordinary']]),
            'native_a_ns': legacy.interval(a), 'native_observed_ns': legacy.interval(b),
            'native_aa_difference_ns': legacy.interval([y - x for x, y in zip(a, aa)]),
            'observer_change_ns': legacy.interval([z - (x + y) / 2 for x, y, z in zip(a, aa, b)]),
            'source_confirmed_inclusive_ns': legacy.interval(spans),
            'binder_count_range': [min(len(r['namespace_spans']) for r in groups['observed']),
                                   max(len(r['namespace_spans']) for r in groups['observed'])],
            'historical_target_ns': legacy.OBSERVED_NATIVE_TARGET_NS, 'exclusive_native_binder_ns': None}


def attach_canary(result, wakes, threshold):
    legacy = _legacy()
    legacy.summarize = summary
    return legacy.attach_canary(result, wakes, threshold)


def measure(directory, output, blocks):
    legacy = _legacy()
    directory.mkdir()
    provenance = {'git_commit': subprocess.check_output(['git', 'rev-parse', 'HEAD'], text=True).strip(),
                  'dirty': False, 'source_sha256': {p.name: s for p, s in PINS.items()}}
    if subprocess.check_output(['git', 'status', '--porcelain']):
        raise ValueError('Formal OCP observation requires a clean commit')
    site = Path(sysconfig.get_paths()['platlib'])
    extension, = (site / 'OCP').glob('OCP.*.pyd')
    if legacy._sha(extension) != WHEEL:
        raise ValueError('Installed OCP wheel differs from the E10 reference')
    inventory = directory / 'source-anchors.json'
    legacy._save(inventory, source_markers())
    provenance['source_sha256'][Path(__file__).name] = legacy._sha(Path(__file__))
    provenance['source_sha256']['generated_source_anchors'] = legacy._sha(inventory)
    provenance.update(extension_sha256=WHEEL, historical_loader_sha256=HELPER_SHA,
                      historical_pe_identity_sha256=IDENTITY_SHA)
    provenance_path = directory / 'provenance.json'
    legacy._save(provenance_path, provenance)
    orders = legacy.latin_orders(ARMS)
    rows = []
    for block in range(1, blocks + 1):
        arms = {}
        order = next(orders)
        start = tick()
        for arm in order:
            out = directory / f'b{block:02d}-{arm}.json'
            subprocess.run([sys.executable, '-B', str(Path(__file__).resolve()), '--child', arm,
                            '--anchors', str(inventory), '--output', str(out), '--provenance', str(provenance_path)],
                           check=True, timeout=180)
            arms[arm] = json.loads(out.read_bytes())
        row = {**provenance, 'block': block, 'order': order, 'block_start_ns': start, 'block_end_ns': tick(), 'arms': arms}
        legacy._save(directory / f'block-{block:02d}.json', row)
        rows.append(row)
        print('OCP block', block, flush=True)
    if (subprocess.check_output(['git', 'status', '--porcelain'])
            or subprocess.check_output(['git', 'rev-parse', 'HEAD'], text=True).strip() != provenance['git_commit']):
        raise ValueError('Worktree changed during OCP measurement')
    legacy._save(output, {**provenance, 'wheel_sha256': WHEEL, 'source_inventory_sha256': legacy._sha(inventory),
                          'matched_blocks': blocks, 'seed': 1729, 'bootstrap_resamples': 5000,
                          'all_blocks': summary(rows), 'blocks': rows})


if __name__ == '__main__':
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument('--child', choices=ARMS)
    cli.add_argument('--anchors', type=Path)
    cli.add_argument('--provenance', type=Path)
    cli.add_argument('--source-zip', type=Path,
                     help='Generated Windows source ZIP from the official OCP 8.0.1.1 release, checked against its seal')
    cli.add_argument('--directory', type=Path)
    cli.add_argument('--output', type=Path, required=True)
    cli.add_argument('--blocks', type=int, default=24)
    args = cli.parse_args()
    if args.source_zip:
        expected = PINS.pop(RELEASE)
        RELEASE = args.source_zip.resolve()
        PINS[RELEASE] = expected
    if args.child:
        provenance = json.loads(args.provenance.read_bytes()) if args.provenance else {'purpose': 'preflight'}
        child(args.child, args.anchors, args.output, provenance)
    else:
        measure(args.directory, args.output, args.blocks)
