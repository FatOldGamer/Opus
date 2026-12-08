"""Exercise the isolated Rust C ABI against exact Python/OCP part evaluations."""

from argparse import ArgumentParser
from collections import Counter
from contextlib import ExitStack
import ctypes as C
from dataclasses import replace
from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path
from platform import platform, processor
from random import Random
from struct import pack
import sys
from unittest.mock import patch

from OCP.BRepTools import BRepTools
from OCP.TopAbs import TopAbs_EDGE, TopAbs_FACE
from OCP.TopTools import TopTools_FormatVersion

from phase0 import geometry
from phase1 import benchmark_output_ports as fixtures, features, model, query, references


GATES = (query.PortDecision.UNKNOWN, query.PortDecision.EQUAL, query.PortDecision.DIFFERENT_EXACT,
         query.PortDecision.BYPASSED_DIFFERENT)
REFS = ('unknown', 'missing', 'ambiguous', 'incompatible', 'provenance changed', 'resolved')
KINDS = {TopAbs_FACE: 1, TopAbs_EDGE: 2}
SCOPE = sha256(query._signature_namespace()).digest()


def _require(condition, detail):
    if not condition:
        raise RuntimeError(detail)


class _Abi:
    def __init__(self, path, shim):
        self.module = C.CDLL(str(path))
        self.shim = C.CDLL(str(shim)) if shim is not None else None
        self.gate_call = self.module.opus_spike_gate_v1 if self.shim is None else self.shim.opus_cpp_gate_v1
        self.gate_call.argtypes = C.c_char_p, C.c_size_t, C.c_char_p, C.c_size_t
        self.gate_call.restype = C.c_uint32
        self.ref_call = self.module.opus_spike_reference_v1
        self.follow_call = self.module.opus_spike_follow_v1
        for operation in (self.ref_call, self.follow_call):
            operation.argtypes = C.c_char_p, C.c_size_t
            operation.restype = C.c_uint64
        if self.shim is not None:
            self.shim.opus_cpp_verify_brep_v1.argtypes = C.c_char_p, C.c_size_t
            self.shim.opus_cpp_verify_brep_v1.restype = C.c_uint32

    def gate(self, old, new):
        return GATES[self.gate_call(old, len(old), new, len(new))]

    def reference(self, raw, *, follow=False):
        value = (self.follow_call if follow else self.ref_call)(raw, len(raw))
        return REFS[value >> 32], value & 0xFFFFFFFF

    def byte_roundtrip(self, data):
        if self.shim is None:
            return None
        result = self.shim.opus_cpp_verify_brep_v1(data, len(data))
        _require(result == 3, 'C++ OCCT did not reproduce the exact B-rep bytes')
        return True


def _text(data):
    return json.dumps(data, sort_keys=True, separators=(',', ':'), allow_nan=False).encode('utf-8')


def _blob(data):
    return pack('<I', len(data)) + data


def _optional(data):
    return b'\x00' if data is None else b'\x01' + _blob(data)


def _membership(named):
    return pack('<I', len(named)) + b''.join(_blob(name.encode('utf-8')) + pack('<I', len(members))
                                            + b''.join(pack('<IB', *member) for member in members)
                                            for name, members in named)


def _port(exact=None, hint=None, *, scope=SCOPE):
    data = b'OPG1' + scope
    if hint is None:
        data += b'\x00'
    else:
        topology, bounds = hint
        data += b'\x01' + pack('<III', *topology)
        data += b'\x00' if bounds is None else b'\x01' + pack('<6d', *bounds)
    if exact is None:
        return data + b'\x00'
    return (data + b'\x01' + exact.body + _blob(_membership(exact.references))
            + _blob(_text(exact.origins)) + _blob(exact.history.encode('utf-8')))


def _hint(stage, cache):
    cache.bind(stage)
    try:
        kind, orientation, face_count = cache.topology()
        return (kind.value, orientation.value, face_count), cache.bounds()
    except (RuntimeError, ValueError, TypeError):
        return None


def _gate_adapter(abi, decisions):
    def compare(candidate, prior, candidate_cache, prior_cache, *, certify=query.output_ports):
        left, right = _hint(prior, prior_cache), _hint(candidate, candidate_cache)
        decision = abi.gate(_port(hint=left), _port(hint=right))
        if decision is query.PortDecision.UNKNOWN:
            current = candidate_cache.exact(certify)
            previous = prior_cache.exact(certify) if current is not None else None
            decision = abi.gate(_port(previous, left), _port(current, right))
        decisions[decision.value] += 1
        return decision
    return compare


def _brep(stage):
    stream = BytesIO()
    BRepTools.Write_s(stage.shape, stream, False, False, TopTools_FormatVersion.TopTools_FormatVersion_CURRENT)
    return stream.getvalue()


def _reference(kind, ambiguous, captured, present, members):
    return (b'OPR1' + pack('<BB', kind, ambiguous) + _optional(captured) + _optional(present)
            + pack('<I', len(members)) + b''.join(pack('<IB', *member) for member in members))


def _lineage(kind, ambiguous, originals, members):
    return (b'OPH1' + pack('<BBII', kind, ambiguous, originals, len(members))
            + b''.join(pack('<IBB', *member) for member in members))


def _members(topology, candidates):
    return [(0, 0) if candidate.IsNull() else (topology.FindIndex(candidate), KINDS.get(candidate.ShapeType(), 3))
            for candidate in candidates]


def _check_named(abi, stage, key, kind, captured=None):
    named = key if captured is None else captured
    _, status, origins, candidates = references._status(stage, named, kind)
    topology = features._shape_index(stage.shape)
    wanted = topology.FindIndex(candidates[0]) if status == 'resolved' else 0
    def encode(values):
        return (_text([(item.feature, item.operation, item.role, item.entities) for item in values])
                if values else None)
    wire = _reference(KINDS[kind], key in getattr(stage, 'ambiguous', ()),
                      encode(captured.origins) if captured is not None else None, encode(origins),
                      _members(topology, candidates))
    _require(abi.reference(wire) == (status, wanted), f'Named reference mismatch for {key}')
    return status


def _checked_history(abi, counters):
    implementation = features.inherit_references

    def inherit(stage, copied_refs, operation, shape, topology, label):
        result = implementation(stage, copied_refs, operation, shape, topology, label)
        for key, originals in copied_refs.items():
            kind = originals[0].ShapeType() if originals else TopAbs_FACE
            _require(kind in KINDS, f'Unsupported reference fixture kind in {label}')
            raw = []
            for original in originals:
                raw.extend((*item, True) for item in _members(topology, operation.Modified(original)))
                raw.extend((*item, False) for item in _members(topology, operation.Generated(original)))
                raw.extend((*item, True) for item in _members(topology, (original,)))
            input_bytes = _lineage(KINDS[kind], key in getattr(stage, 'ambiguous', ()), len(originals), raw)
            _, status, _, values = references._status(result, key, kind)
            wanted = topology.FindIndex(values[0]) if status == 'resolved' else 0
            _require(abi.reference(input_bytes, follow=True) == (status, wanted), f'History mismatch {label}/{key}')
            counters[status] += 1
        return result

    return inherit


def _real_geometry(abi, sizes):
    real, routed, histories = [], Counter(), Counter()
    compare = _gate_adapter(abi, routed)
    mutation_seed = None
    with patch.object(features, 'inherit_references', _checked_history(abi, histories)):
        for holes in sizes:
            for label, case in fixtures._cases(holes).items():
                after, before = case.gate_stages
                native = query.compare_output_ports(after, before, query.OutputPortCache(), query.OutputPortCache())
                expected = query.PortDecision.EQUAL if case.equal else query.PortDecision.BYPASSED_DIFFERENT
                _require(native is expected, f'Analytic blind-hole witness did not classify {holes}/{label}')
                with patch.object(model, 'compare_output_ports', compare):
                    result = model.evaluate(case.complete.document, previous=case.prior)
                fixtures._verify_evaluation(case, result, cutoff=True)
                actual, eager = _brep(result.stage), _brep(case.complete.stage)
                _require(actual == eager and actual, f'Exact B-rep differs for {holes}/{label}')
                for key, candidates in result.stage.refs.items():
                    if candidates:
                        _check_named(abi, result.stage, key, candidates[0].ShapeType())
                real.append({'through_holes': holes, 'edit': label, 'native_gate_decision': native.value,
                             'brep_bytes': len(actual), 'brep_sha256': sha256(actual).hexdigest(),
                             'tracked_references': len(result.stage.refs), 'witnesses_equal': True,
                             'cpp_occt_brep_roundtrip_bytes_equal': abi.byte_roundtrip(actual)})
                mutation_seed = query.output_ports(after)

        baseline = model.evaluate(model.new_document())
        first = features.hole(baseline.stage, 30, 30, 2, 2)
        second = features.hole(baseline.stage, 31, 30, 2, 2)
        expected = query.PortDecision.DIFFERENT_EXACT
        _require(geometry._bounds(first.shape) == geometry._bounds(second.shape), 'The recesses need common bounds')
        rust_decision = compare(second, first, query.OutputPortCache(), query.OutputPortCache())
        python_decision = query.compare_output_ports(second, first, query.OutputPortCache(), query.OutputPortCache())
        _require(rust_decision is expected, 'Rust did not distinguish the recesses by exact evidence')
        _require(python_decision is query.PortDecision.BYPASSED_DIFFERENT,
                 'Python did not distinguish the recesses by their native cylindrical supports')
        named = references.capture_reference(baseline.stage, 'face', TopAbs_FACE)
        _require(_check_named(abi, baseline.stage, 'face', TopAbs_FACE, named) == 'resolved', 'Capture failed')
        split = geometry.split(geometry.fillet(geometry.cut(geometry.extrude(40), 10), 2), 40)
        _require(_check_named(abi, split, 'face', TopAbs_FACE) == 'ambiguous'
                 and _check_named(abi, split, 'edge', TopAbs_EDGE) == 'ambiguous', 'Real split lost its ambiguity')
    return {'plate_cases': real, 'routed_gate_calls': dict(routed), 'observed_occt_history_calls': dict(histories),
            'equal_bounds_moved_recess': rust_decision.value,
            'python_equal_bounds_moved_recess': python_decision.value, 'native_split_references': 2,
            'native_capture_references': 1}, mutation_seed


def _mutations(abi, initial, repetitions):
    """Independent event labels state the oracle before any Rust call."""
    rng, counted = Random(1729), Counter()
    oracle_mismatches = Counter()
    silent_wrong_bindings = silent_wrong_reuse = 0
    original = _port(initial)
    for index in range(repetitions):
        changed_digest = bytearray(initial.body)
        changed_digest[rng.randrange(len(changed_digest))] ^= 1 << rng.randrange(8)
        first_name, members = initial.references[0]
        changed_refs = ((first_name, members + ((123 + index, 0),)), *initial.references[1:])
        invalid_refs = ((first_name, ((0, 0),)), *initial.references[1:])
        variants = (
            ('identical', original, original, 1),
            ('body_digest', original, _port(replace(initial, body=bytes(changed_digest))), 2),
            ('reference_membership', original, _port(replace(initial, references=changed_refs)), 2),
            ('reference_origin', original, _port(replace(initial, origins=(*initial.origins, ('mutant', (), True)))), 2),
            ('topology_history', original, _port(replace(initial, history=_text({'change': index}).decode())), 2),
            ('missing_exact_evidence', original, _port(), 0),
            ('hint_only_equal', _port(hint=((2, 0, 6), None)), _port(hint=((2, 0, 6), None)), 0),
            ('changed_face_count', _port(hint=((2, 0, 6), None)), _port(hint=((2, 0, 7), None)), 3),
            ('changed_exact_bounds', _port(hint=((2, 0, 6), (0, 0, 0, 1, 1, 1))),
             _port(hint=((2, 0, 6), (0, 0, 0, 2, 1, 1))), 3),
            ('invalid_ordinal', original, _port(replace(initial, references=invalid_refs)), 0),
            ('different_scope', original, _port(initial, scope=bytes(32)), 0),
            ('truncated', original, original[:rng.randrange(len(original))], 0),
        )
        for event, previous, current, expected in variants:
            actual = abi.gate(previous, current)
            if actual is not GATES[expected]:
                oracle_mismatches[event] += 1
                silent_wrong_reuse += actual is query.PortDecision.EQUAL
            counted[event] += 1
        member = rng.randrange(1, 1_000_000)
        provenance, other = _text(['source/a', 'extrude', 'top']), _text(['source/b', 'extrude', 'top'])
        ref_cases = (
            ('named_missing', _reference(1, False, None, provenance, ()), ('missing', 0), False),
            ('named_unique', _reference(1, False, provenance, provenance, ((member, 1),)), ('resolved', member), False),
            ('named_ambiguous', _reference(1, False, None, provenance, ((member, 1), (member + 1, 1))), ('ambiguous', 0), False),
            ('named_incompatible', _reference(1, False, None, provenance, ((member, 2),)), ('incompatible', 0), False),
            ('named_relocated', _reference(1, False, provenance, other, ((member, 1),)), ('provenance changed', 0), False),
            ('deduplicated_history', _lineage(1, False, 1, ((member, 1, True), (member, 1, True))), ('resolved', member), True),
            ('generated_only', _lineage(1, False, 1, ((member, 1, False),)), ('missing', 0), True),
            ('history_split', _lineage(1, False, 1, ((member, 1, True), (member + 1, 1, True))), ('ambiguous', 0), True),
            ('preserved_ambiguity', _lineage(1, True, 1, ((member, 1, True),)), ('ambiguous', 0), True),
            ('invalid_history', _lineage(1, False, 0, ((member, 1, True),)), ('unknown', 0), True),
        )
        for event, wire, expected, follow in ref_cases:
            actual = abi.reference(wire, follow=follow)
            if actual != expected:
                oracle_mismatches[event] += 1
                silent_wrong_bindings += actual[0] == 'resolved'
            counted[event] += 1
    return {'seed': 1729, 'executed_cases': sum(counted.values()), 'cases_by_event': dict(counted),
            'oracle_mismatches': sum(oracle_mismatches.values()), 'mismatches_by_event': dict(oracle_mismatches),
            'silent_wrong_bindings': silent_wrong_bindings, 'silent_wrong_reuse': silent_wrong_reuse,
            'independent_oracle': 'expected outcome specified by each mutation event and checked after the C call'}


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('library', type=Path)
    parser.add_argument('--shim', type=Path)
    parser.add_argument('--dll-dir', type=Path, default=Path(sys.prefix) / 'Lib/site-packages/cadquery_ocp_novtk.libs')
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--mutation-repeats', type=int, default=128)
    parser.add_argument('--small-only', action='store_true')
    args = parser.parse_args()
    if not args.library.is_file() or args.output.exists() or args.mutation_repeats < 1:
        parser.error('Choose the compiled spike library, a new result path and a positive mutation count')
    with ExitStack() as directories:
        if args.shim is not None:
            if not args.shim.is_file() or not args.dll_dir.is_dir():
                parser.error('Choose the compiled C++ shim and OCCT wheel DLL directory')
            directories.enter_context(os.add_dll_directory(str(args.library.resolve().parent)))
            directories.enter_context(os.add_dll_directory(str(args.dll_dir.resolve())))
        abi = _Abi(args.library.resolve(), args.shim.resolve() if args.shim is not None else None)
        real, seed = _real_geometry(abi, (0,) if args.small_only else (0, 150))
        mutations = _mutations(abi, seed, args.mutation_repeats)
        report = {'verified': mutations['oracle_mismatches'] == 0, 'host': {'platform': platform(), 'processor': processor()},
                  'rust_library_sha256': sha256(args.library.read_bytes()).hexdigest(),
                  'cpp_shim_sha256': sha256(args.shim.read_bytes()).hexdigest() if args.shim is not None else None,
                  'native_geometry': real, 'mutation_corpus': mutations}
    with args.output.open('x', encoding='utf-8') as stream:
        json.dump(report, stream, indent=2, allow_nan=False)
        stream.write('\n')
    print(json.dumps(report, indent=2))
    return 0 if report['verified'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
