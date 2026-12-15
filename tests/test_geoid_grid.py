import math
import struct
import tempfile
import unittest
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'host'))
from egm96_grid import GeoidGrid
from bridge import Bridge


def make_grid(path, values=range(12)):
    path.write_bytes(struct.pack('>4d2i', -90, -180, 90, 90, 3, 4) +
                     struct.pack('>12f', *values))


class GeoidTests(unittest.TestCase):
    def test_interpolation_and_longitude_wrap_and_poles(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'grid'; make_grid(path); grid = GeoidGrid(path)
            self.assertEqual(grid.offset(-90, -180), 0)
            self.assertEqual(grid.offset(90, 180), 8)
            self.assertEqual(grid.offset(-45, -135), 2.5)
            self.assertEqual(grid.offset(0, 135), 5.5)
            with self.assertRaises(ValueError): grid.offset(91, 0)
            with self.assertRaises(ValueError): grid.offset(0, math.nan)

    def test_bad_grid_and_bad_cell_fail_closed(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'grid'; path.write_bytes(b'bad')
            with self.assertRaises(ValueError): GeoidGrid(path)
            make_grid(path, [math.nan] + list(range(1, 12)))
            with self.assertRaises(ValueError): GeoidGrid(path).offset(-90, -180)
            with self.assertRaises(ValueError): GeoidGrid(path, '0' * 64)

    def test_cot_per_source_and_legacy_fixed_offset(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'grid'; make_grid(path); grid = GeoidGrid(path)
            new = Bridge(10, None, False, grid)
            new.cot_position(('cot', 'a'), 'a', 3, -90, -180, 100)
            new.cot_position(('cot', 'b'), 'b', 3, 0, -180, 100)
            self.assertEqual(new.sources[('cot', 'a')][5], 100)
            self.assertEqual(new.sources[('cot', 'b')][5], 96)
            legacy = Bridge(10, 7, False)
            legacy.cot_position(('cot', 'a'), 'a', 3, -90, -180, 100)
            self.assertEqual(legacy.sources[('cot', 'a')][5], 93)
