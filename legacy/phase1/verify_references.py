"""Mutation checks for named reference identity, history and explicit repair."""

from argparse import ArgumentParser
from collections import Counter
from dataclasses import replace
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

from OCP.TopAbs import TopAbs_EDGE, TopAbs_FACE

from phase0.geometry import GeometryError

from . import features, model, references, storage
from .sketch import Point, Sketch


_STOCK = ((0, 0), (30, 0), (30, 10), (20, 10), (20, 20), (0, 20))
_SHIFTED_EDGE = ((0, 10), (10, 0), (30, 0), (30, 10), (20, 20), (0, 20))


def _sketch(ids, coordinates):
    return Sketch(tuple(Point(name, *point) for name, point in zip(ids, coordinates, strict=True)))


def _document(coordinates, kind, value):
    ids = tuple("ABCDEF"[:len(coordinates)])
    parameter = "height" if kind == "extrude" else "angle_degrees"
    return model.Document("Reference mutations", (), _sketch(ids, coordinates), ids,
                          (model.Feature("Stock", kind, ((parameter, value),)),))


class VerifyReferences(unittest.TestCase):
    def test_persisted_reference_rejects_another_edge_with_the_same_alias(self):
        source = _document(_STOCK, "extrude", 10.)
        stock = model.evaluate(source)
        edge = references.capture_reference(stock.stage, "edge", TopAbs_EDGE)
        self.assertEqual(edge.origins, (references.ReferenceOrigin("Stock", "extrude", "bottom edge", ("A", "B")),))
        chamfer = model.Feature("Bevel", "chamfer", (("distance", 1.),), edge)
        document = replace(source, features=(*source.features, chamfer))
        before = model.evaluate(document)
        with TemporaryDirectory(prefix="opus-reference-") as directory:
            path = storage.save(document, Path(directory) / "pinned.opus")
            loaded = storage.load(path)
            self.assertEqual(loaded, document)
            self.assertEqual(model.evaluate(loaded).measure, before.measure)
        cycled = replace(document, profile=document.profile[2:] + document.profile[:2])
        self.assertEqual(model.evaluate(cycled, previous=before).measure, before.measure)
        widened = replace(document, sketch=_sketch(source.profile, ((0, -2), (30, -2), *_STOCK[2:])))
        widened_update = model.evaluate(widened, previous=before)
        self.assertEqual(widened_update.measure, model.evaluate(widened).measure)
        self.assertNotEqual(widened_update.measure["volume"], before.measure["volume"])

        rejected = replace(loaded, sketch=_sketch(source.profile, _SHIFTED_EDGE))
        for previous in (None, before):
            with self.assertRaisesRegex(model.ModelError, "provenance changed"):
                model.evaluate(rejected, previous=previous)
        changed_stock = model.evaluate(replace(rejected, features=source.features))
        inspected = references.inspect_reference(changed_stock.stage, edge, TopAbs_EDGE)
        self.assertEqual(inspected.status, "provenance changed")
        self.assertEqual(inspected.origins[0].entities, ("B", "C"))
        options = {item.key: item for item in references.repair_options(changed_stock.stage, TopAbs_EDGE)}
        self.assertEqual(options["bottom:A→B"].origins[0].entities, ("A", "B"))
        selected = references.repair_reference(changed_stock.stage, "bottom:A→B", TopAbs_EDGE)
        repaired = replace(rejected, features=(*source.features, replace(chamfer, anchor=selected)))
        exact = model.evaluate(repaired, previous=before)
        self.assertLess(exact.measure["volume"], changed_stock.measure["volume"])
        self.assertEqual(references.inspect_reference(exact.stage, selected, TopAbs_EDGE).status, "missing")

    def test_cut_split_and_later_loss_do_not_pick_a_survivor(self):
        stock = model.evaluate(_document(_STOCK, "extrude", 10.)).stage
        edge = references.capture_reference(stock, "bottom:A→B", TopAbs_EDGE)
        face = references.capture_reference(stock, "top", TopAbs_FACE)
        original_geometry = features.measure(stock)
        split = features.hole(stock, 15, 0, 6, face=face)
        inspected = references.inspect_reference(split, edge, TopAbs_EDGE)
        self.assertEqual(inspected.status, "ambiguous")
        self.assertEqual(tuple(item.measure for item in inspected.descriptors), (12., 12.))
        self.assertEqual(split.ancestry["references"][edge.key][0]["modified"], 2)
        self.assertEqual(references.inspect_reference(split, face, TopAbs_FACE).status, "resolved")
        changed = features.hole(split, 6, 0, 14, face=face)
        inspected = references.inspect_reference(changed, edge, TopAbs_EDGE)
        self.assertEqual(len(inspected.descriptors), 1)
        self.assertEqual(inspected.status, "ambiguous")
        with self.assertRaisesRegex(GeometryError, "ambiguous"):
            features.chamfer(changed, 0.5, edge=edge)
        self.assertEqual(features.measure(stock), original_geometry)

    def test_full_revolution_removes_ends_and_preserves_a_named_swept_face(self):
        source = _document(((7, 0), (12, 0), (12, 8), (7, 8)), "revolve", 180.)
        partial = model.evaluate(source)
        end = references.capture_reference(partial.stage, "end", TopAbs_FACE)
        swept = references.capture_reference(partial.stage, "swept:B→C", TopAbs_FACE)
        closed = replace(source, features=(replace(source.features[0], values=(("angle_degrees", 360.),)),))
        full = model.evaluate(closed, previous=partial)
        fresh = model.evaluate(closed)
        self.assertEqual(full.measure, fresh.measure)
        self.assertEqual(references.inspect_reference(full.stage, end, TopAbs_FACE).status, "missing")
        inherited = references.inspect_reference(full.stage, swept, TopAbs_FACE)
        self.assertEqual(inherited.status, "resolved")
        self.assertEqual(inherited.descriptors[0].geometry, "GeomAbs_Cylinder")


def mutation_corpus(count, *, strict=True):
    stock = _document(_STOCK, 'extrude', 10.)
    before = model.evaluate(stock)
    alias = references.capture_reference(before.stage, 'edge', TopAbs_EDGE)
    edge = references.capture_reference(before.stage, 'bottom:A→B', TopAbs_EDGE)
    revolve = _document(((7, 0), (12, 0), (12, 8), (7, 8)), 'revolve', 180.)
    partial = model.evaluate(revolve)
    end = references.capture_reference(partial.stage, 'end', TopAbs_FACE)
    swept = references.capture_reference(partial.stage, 'swept:B→C', TopAbs_FACE)
    seen = Counter()
    violations = []
    checked = 0

    def check(index, actual, status, geometry_matches):
        nonlocal checked
        checked += 1
        if actual.status != status or not geometry_matches:
            violations.append({
                'mutation': index, 'reference': actual.key, 'expected_status': status,
                'actual_status': actual.status, 'geometry_matches_oracle': geometry_matches,
            })

    for index in range(count):
        series, case = divmod(index, 4)
        scale = 1 + (series % 51) / 32
        if case < 3:
            coordinates = _SHIFTED_EDGE if case == 1 else _STOCK
            coords = tuple((scale * x, scale * y + series / 16) for x, y in coordinates)
            start = series % len(stock.profile)
            profile = stock.profile[start:] + stock.profile[:start]
            doc = replace(stock, sketch=_sketch(stock.profile, coords), profile=profile)
            stage = model.evaluate(doc, previous=before).stage
            if case == 2:
                result = features.hole(stage, 15 * scale, series / 16, 6 * scale)
                current = references.inspect_reference(result, edge, TopAbs_EDGE)
                wanted = 'ambiguous'
                matches = (len(current.descriptors) == 2
                           and all(face.measure == 12 * scale for face in current.descriptors))
            else:
                current = references.inspect_reference(stage, alias, TopAbs_EDGE)
                wanted = 'resolved' if case == 0 else 'provenance changed'
                first, second = coords[:2] if case == 0 else coords[1:3]
                bounds = (*first, 0., *second, 0.)
                matches = len(current.descriptors) == 1 and current.descriptors[0].bounds == bounds
        else:
            closed = series % 2 == 0
            angle = 360. if closed else 80. + series % 240
            coords = tuple((scale * point.x, scale * point.y + series / 16) for point in revolve.sketch.points)
            doc = replace(revolve, sketch=_sketch(revolve.profile, coords),
                          features=(replace(revolve.features[0], values=(('angle_degrees', angle),)),))
            stage = model.evaluate(doc, previous=partial).stage
            current = references.inspect_reference(stage, end, TopAbs_FACE)
            wanted = 'missing' if closed else 'resolved'
            # A partial revolution retains an end face; a closed revolution has none.
            matches = len(current.descriptors) == int(not closed)
            preserved = references.inspect_reference(stage, swept, TopAbs_FACE)
            check(index, preserved, 'resolved',
                  len(preserved.descriptors) == 1 and preserved.descriptors[0].geometry == 'GeomAbs_Cylinder')
        check(index, current, wanted, matches)
        seen[current.status] += 1
    unresolved = seen['ambiguous'] + seen['provenance changed'] + seen['missing']
    if strict and violations:
        raise AssertionError(f'{len(violations)} reference oracle mismatches, first: {violations[0]}')
    return {'mutations': count, 'statuses': dict(seen), 'unresolved': unresolved,
            'unresolved_fraction': unresolved / count, 'reference_checks': checked,
            'oracle_mismatches': len(violations), 'violations': violations,
            'silent_wrong_bindings': sum(row['actual_status'] == 'resolved' for row in violations)}


if __name__ == "__main__":
    parser = ArgumentParser(add_help=False)
    parser.add_argument('--mutations', type=int)
    options, remaining = parser.parse_known_args()
    if options.mutations is None:
        unittest.main(argv=[sys.argv[0], *remaining])
    else:
        if options.mutations < 1:
            parser.error('Use a positive number of mutations')
        report = mutation_corpus(options.mutations, strict=False)
        print(json.dumps(report, indent=2))
        raise SystemExit(bool(report['oracle_mismatches']))
