"""Exercise the published mutual line-coverage gate near its 0.05 mm limit."""

from math import nextafter
import unittest

from .contracts import compare_view_layers


class ProjectionToleranceTests(unittest.TestCase):
    def compare(self, left, right):
        def view(lines):
            return {'v': {'polylines': {'visible': lines, 'hidden': [], 'section': []}}}

        return compare_view_layers(view(left), view(right), ['v'])['equivalent']

    def test_parallel_offsets_and_different_splits(self):
        source = [[(0., 0.), (1., 0.)]]
        for offset, expected in ((.049, True), (.0499, True), (.05, True),
                                 (nextafter(.05, 1.), False), (.051, False)):
            for vertices in ((0., 1.), (1., .673, .321, 0.)):
                target = [[(x, offset) for x in vertices]]
                with self.subTest(offset=offset, vertices=vertices):
                    self.assertEqual(self.compare(source, target), expected)

    def test_endpoint_disks_and_gaps(self):
        source = [[(0., 0.), (1., 0.)]]
        for gap, expected in ((.0599, True), (.0601, False)):
            # At 0.04 mm offset each end disk covers 0.03 mm along the source.
            target = [[(0., .04), (.5, .04)], [(.5 + gap, .04), (1., .04)]]
            with self.subTest(gap=gap):
                self.assertEqual(self.compare(source, target), expected)
        self.assertFalse(self.compare(source, [[(0., 0.), (1., 0.), (2., 0.)]]))

    def test_diagonal_offsets_across_spatial_cells(self):
        source = [[(-6., -8.), (6., 8.)]]
        for offset, expected in ((.0499999, True), (.0500001, False)):
            target = [[(3*t - .8*offset, 4*t + .6*offset) for t in (2., -.37, -2.)]]
            with self.subTest(offset=offset):
                self.assertEqual(self.compare(source, target), expected)


if __name__ == '__main__':
    unittest.main()
