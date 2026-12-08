"""Re-score saved audit clocks with the frozen A10 lateness rule."""

from bisect import bisect_left, bisect_right
import gzip
from hashlib import file_digest
import json
from pathlib import Path
from struct import iter_unpack

from .verify import require


ROOT = Path(__file__).resolve().parents[1]
CRITERIA = ROOT / 'audit' / 'criteria' / 'ronde-a10-e8.json'
ARCHIVE = ROOT / 'audit' / 'results'
SCRATCH = ROOT / '.cache'


def _digest(path):
    with path.open('rb') as stream:
        return file_digest(stream, 'sha256').hexdigest()


class Canary:
    def __init__(self, wakes, protocol):
        self.limit_ns = protocol['canary_late_above_ns']
        self.flag_fraction = protocol['canary_flag_above_block_fraction']
        self.windows = [(due, wake) for due, wake in wakes if wake - due > self.limit_ns]
        self.due = [due for due, _ in self.windows]
        self.wake = [wake for _, wake in self.windows]
        require(self.due == sorted(self.due) and self.wake == sorted(self.wake), 'Unordered canary timestamps')

    def classify(self, start, end):
        require(end > start, 'Empty or reversed canary window')
        windows = self.windows[bisect_left(self.wake, start):bisect_right(self.due, end)]
        elapsed = sum(max(0, min(wake, end) - max(due, start)) for due, wake in windows)
        fraction = elapsed / (end - start)
        return {'late_ns': elapsed, 'late_fraction': fraction, 'flagged': fraction > self.flag_fraction}

    def excess_interpretation(self, start, end):
        windows = self.windows[bisect_left(self.wake, start):bisect_right(self.due, end)]
        past_threshold = sum(max(0, min(wake, end) - max(due + self.limit_ns, start)) for due, wake in windows)
        return past_threshold / (end - start) > self.flag_fraction


def _read_periods(path, threshold):
    with gzip.open(path, 'rb') as stream:
        while chunk := stream.read(1024 * 1024):
            for due, wake in iter_unpack('<QQ', chunk):
                if wake - due > threshold:
                    yield due, wake


def _window(rows, begin='start_ns', end='end_ns'):
    return [(row[begin], row[end]) for row in rows]


def _block(rows):
    return _window(rows, 'block_start_ns', 'block_end_ns')


def _series(report):
    step = report['audit_step']
    if step in ('a8', 'a9'):
        paired = {f'cohorts/{name}': ('paired_block', _window(cell['blocks'])) for name, cell in report['cohorts'].items()}
        if step == 'a9':
            fresh = report['fresh_confirmation']
            paired[f"fresh_confirmation/{fresh['a8_cohort_id']}"] = ('paired_block', _window(fresh['cohort']['blocks']))
            for name, cell in report['cohorts'].items():
                if cell['negative_control']:
                    paired[f'negative_control/{name}'] = ('control', _window([cell['negative_control']]))
        return paired
    if step in ('b6', 'b7'):
        return {'blocks': ('paired_block' if step == 'b6' else 'standard_launch_block', _block(report['blocks']))}
    if step == 'c5':
        return {'arena': ('paired_block', _window(report['arena']['blocks'])),
                'cache': ('paired_block', _window(report['cache']['blocks'])),
                **{f'endpoint/{key}': ('paired_block', _window(cell['blocks'])) for key, cell in report['endpoint'].items()
                   if 'blocks' in cell}}
    if step == 'c6':
        return {'cache': ('paired_block', _block(report['cache']['blocks'])),
                **{f'scaling/{key}': ('paired_block', _block(cell['blocks'])) for key, cell in report['scaling'].items()
                   if isinstance(cell, dict) and 'blocks' in cell}}
    if step == 'd5':
        return {'commit_limit': ('trial', _block(report['commit_limit']['blocks'])),
                **{f'cells/{key}': ('paired_block', _block(cell['blocks'])) for key, cell in report['cells'].items()}}
    if step == 'd6':
        return {'allocator_cell': ('paired_block', _block(report['allocator_cell']['blocks'])),
                **{f'commit_limit/{scope}': ('trial', _block([row for row in report['commit_limit']['blocks']
                                                             if row['scope'] == scope]))
                   for scope in ('headless', 'editor')}}
    if step == 'e6':
        result = {f'corpus/{key}': ('validation_offer', _window(report['corpus'][key]))
                  for key in ('cases', 'stock_aa_cases')}
        for key in ('memory', 'soak'):
            if report.get(key):
                result[f'{key}/samples'] = ('evaluation_offer', _window(report[key]['samples']))
        return result
    if step == 'e7':
        result = {f'stock_parity/{key}': ('validation_offer', _window(report['stock_parity'][key]))
                  for key in ('cases', 'stock_aa_cases')}
        result['fresh/samples'] = ('evaluation_offer', _window(report['fresh']['samples']))
        for kind, cell in report['comparison']['fresh'].items():
            groups = ([item for arm in row['arms'].values() for item in (arm if isinstance(arm, list) else (arm,))]
                      for row in cell['blocks'])
            result[f'comparison/fresh/{kind}'] = ('paired_block_from_arms', [
                (min(offer['start_ns'] for offer in offers), max(offer['end_ns'] for offer in offers))
                for offers in groups])
        return result
    if step == 'phase50':
        return {'models': ('design_offer', _window(report['models']))}
    result = {}

    def visit(value, scope):
        if isinstance(value, dict):
            if 'block_start_ns' in value and 'block_end_ns' in value:
                scope = '/'.join(scope)
                result.setdefault(scope, ('recorded_block', []))[1].append((value['block_start_ns'], value['block_end_ns']))
                return
            for name, item in value.items():
                visit(item, (*scope, name))
        elif isinstance(value, list):
            for item in value:
                visit(item, scope)

    visit(report, ())
    return result


def _rescore(path, report, trace, protocol):
    metadata = report['canary']
    canary = Canary(_read_periods(trace, protocol['canary_late_above_ns']), protocol)
    series = {}
    for name, (kind, windows) in _series(report).items():
        scope_begin, scope_end = metadata['measurement_started_ns'], metadata['measurement_ended_ns']
        valid = [(index, begin, end) for index, (begin, end) in enumerate(windows)
                 if scope_begin <= begin < end <= scope_end]
        flags = [index for index, begin, end in valid if canary.classify(begin, end)['flagged']]
        series[name] = {'window_kind': kind, 'raw': len(windows), 'retained': len(valid) - len(flags),
                        'outside_trace_or_invalid': len(windows) - len(valid), 'flagged_indices': flags}
        if report['audit_step'] == 'a9' and name.startswith('cohorts/'):
            series[name]['retained_if_only_excess_counted'] = sum(not canary.excess_interpretation(begin, end)
                                                                  for _, begin, end in valid)
    return {'receipt': str(path.relative_to(ROOT)), 'trace': str(trace.relative_to(ROOT)),
            'git_commit': report['git_commit'], 'trace_sha256': metadata['trace_sha256'],
            'audit_step': report['audit_step'], 'series': series}


def retrospective(protocol):
    receipts, seen, archive_names = {}, set(), set()
    for path in sorted(ARCHIVE.glob('*.json')):
        raw = json.loads(path.read_bytes())
        metadata = raw.get('canary')
        if not metadata or not metadata.get('trace'):
            continue
        trace = path.with_name(metadata['trace'])
        require(trace.is_file() and _digest(trace) == metadata['trace_sha256'], f'Missing or inconsistent trace for {path.name}')
        result = _rescore(path, raw, trace, protocol)
        receipts[path.stem] = result
        seen.add(result['trace_sha256'])
        archive_names.add(trace.name)
    no_receipt = []
    for trace in sorted(SCRATCH.glob('*.canary.bin.gz')):
        digest = _digest(trace)
        if digest in seen:
            continue
        path = trace.with_name(trace.name.removesuffix('.canary.bin.gz') + '.json')
        if path.is_file():
            raw = json.loads(path.read_bytes())
            metadata = raw.get('canary', {})
            if metadata.get('trace_sha256') == digest and metadata.get('trace') == trace.name:
                receipts[path.stem] = _rescore(path, raw, trace, protocol)
                seen.add(digest)
                continue
        no_receipt.append({'trace': str(trace.relative_to(ROOT)), 'trace_sha256': digest,
                           'reason': 'No matching formal receipt with the absolute windows for this trace'})
    a9 = [row for key, row in receipts['a9']['series'].items() if key.startswith('cohorts/')]
    total, kept = (sum(row[field] for row in a9) for field in ('raw', 'retained'))
    return {'label': protocol['retrospective_label'], 'receipts': receipts, 'unscorable_traces': no_receipt,
            'a9_primary_blocks': total, 'a9_retained': kept, 'a9_retention': kept / total,
            'a9_retained_only_excess_reading': sum(row['retained_if_only_excess_counted'] for row in a9),
            'archive_trace_names': sorted(archive_names)}
