"""Re-score Opus output-port blocks using the preregistered relative wake rule."""

from bisect import bisect_left, bisect_right
import gzip
from hashlib import sha256
import json
from pathlib import Path
from struct import iter_unpack

from .benchmark_output_ports_a8 import _score


_BASE = Path(__file__).resolve().parents[1]
CRITERIA = _BASE / 'audit' / 'criteria' / 'ronde-a9-e7.json'
A8_RESULTS = _BASE / 'audit' / 'results' / 'a8.json'
FRESH_ID = 'small/changed/blind_depth/1'


class Canary:
    def __init__(self, samples, protocol):
        windows = sorted((due, wake) for due, wake in samples if due < wake)
        self.windows = windows
        self.due = [item[0] for item in windows]
        self.wake = [item[1] for item in windows]
        if self.wake != sorted(self.wake):
            raise ValueError('Canary samples must contain ordered deadline and wake time pairs')
        self.absolute_limit = protocol['canary_late_above_ns']
        self.offer_limit = protocol['canary_relative_offer']
        self.block_limit = protocol['canary_relative_block']

    def overlaps(self, start, end):
        return self.windows[bisect_left(self.wake, start):bisect_right(self.due, end)]

    def classify(self, block):
        start, end = block['start_ns'], block['end_ns']
        windows = self.overlaps(start, end)
        stops = start
        elapsed = 0
        for due, wake in windows:
            low, high = max(start, due, stops), min(end, wake)
            if low < high:
                elapsed += high - low
                stops = high
        fraction = elapsed / (end - start)
        peaks = []
        for arm in block['arms'].values():
            for first, last in arm['offers_ns']:
                delay = max((wake - due for due, wake in self.overlaps(first, last)), default=0)
                peaks.append(delay / (last - first))
        peak = max(peaks)
        return {'old_absolute_late': any(wake - due > self.absolute_limit for due, wake in windows),
                'max_offer_delay_fraction': peak, 'late_time_fraction_of_block': fraction,
                'late_time_ns_in_block': elapsed,
                'relative_late': peak > self.offer_limit or fraction > self.block_limit}


def describe(cohort, canary, a8_criteria):
    a8_protocol, criteria = a8_criteria['protocol'], a8_criteria['a8']
    blocks = cohort['blocks']
    evidence = [{'index': block['index'], **canary.classify(block)} for block in blocks]
    return {
        'blocks': evidence,
        'all': _score(blocks, a8_protocol, criteria),
        'old_absolute_filter': _score([b for b, e in zip(blocks, evidence, strict=True) if not e['old_absolute_late']],
                                      a8_protocol, criteria),
        'relative_filter': _score([b for b, e in zip(blocks, evidence, strict=True) if not e['relative_late']],
                                  a8_protocol, criteria),
    }


def retrospective(path=A8_RESULTS):
    payload = path.read_bytes()
    report = json.loads(payload)
    old_meta = report['canary']
    trace = path.with_name(old_meta['trace'])
    data = trace.read_bytes()
    if sha256(data).hexdigest() != old_meta['trace_sha256']:
        raise ValueError('The A8 canary trace does not match the formal receipt')
    with gzip.open(trace, 'rb') as stream:
        samples = list(iter_unpack('<QQ', stream.read()))
    protocol = json.loads(CRITERIA.read_bytes())['protocol']
    canary = Canary(samples, protocol)
    results = {name: describe(cohort, canary, report['criteria']) for name, cohort in report['cohorts'].items()}
    for name, item in results.items():
        old = report['cohorts'][name]
        if (item['old_absolute_filter'] != old['blocks_without_late_canary']
                or item['all'] != old['all_blocks']):
            raise ValueError(f'The A8 reference results do not reproduce for {name}')
    if not report['cohorts'][FRESH_ID]['all_blocks']['status'].startswith('niet vast te stellen'):
        raise ValueError('The preregistered confirmation is not a formerly indeterminate cohort')
    return {'label': protocol['retrospective_label'], 'fresh_confirmation_id': FRESH_ID,
            'a8_git_commit': report['git_commit'], 'a8_receipt_sha256': sha256(payload).hexdigest(),
            'a8_canary_sha256': old_meta['trace_sha256'], 'cohorts': results}
