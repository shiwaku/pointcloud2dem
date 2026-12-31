"""GMT の格子点と、GDAL 整列後の画素の境界を区別して検査する。"""

import tempfile
import unittest
from pathlib import Path

import numpy as np
import rasterio
from rasterio.transform import from_origin

from validation import gmt_seams as seams


class SeamTests(unittest.TestCase):
    def test_gmt_shared_nodes_and_cropped_cells_on_a_plane(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            (root / "ground").mkdir()
            for i, (x, y) in enumerate(((-1, -1), (5, -1), (-1, 3), (5, 3))):
                path = root / "ground" / f"{seams.name((0, i))}_grd.txt"
                path.write_text(f"0,{x},{y},{100 + 2 * x + y}\n", encoding="ascii")
            nodes, pixels = {}, []
            for c in (0, 1):
                bounds = (c * 2, c * 2 + 2, 0, 2)
                folder = root / str(c)
                seams.run_tin(root, folder, [(0, i) for i in range(4)], bounds)
                nodes[0, c] = seams.read_grid(folder, bounds, nodes=True)
                self.assertEqual(nodes[0, c].shape, (5, 5))
                pixels.append(seams.read_grid(folder, bounds))
            self.assertEqual(seams.edge_errors(nodes), {})
            y, x = np.mgrid[0:4, 0:8]
            plane = 100 + 2 * (0.25 + x * 0.5) + (1.75 - y * 0.5)
            np.testing.assert_allclose(np.hstack(pixels), plane, atol=0.0001, rtol=0)

    def test_shifted_footprints_abut_and_neighborhood_stays_in_input(self):
        self.assertEqual(len(seams.TARGETS), 12)
        self.assertEqual(seams.region((0, 0), 100), (-6700, -6300, -34900, -34600))
        self.assertEqual(
            list(map(seams.name, seams.neighbors((0, 0)))),
            ["09LD1853", "09LD1863", "09LD1854", "09LD1864"],
        )
        for r, c in seams.TARGETS:
            key = r, c
            west, east, south, north = seams.region(key, 100)
            self.assertEqual((east - west, north - south), (400, 300))
            self.assertEqual(east, seams.region((r, c + 1), 100)[0])
            self.assertEqual(south, seams.region((r + 1, c), 100)[3])
            ring = set(seams.neighbors(key, expand=True))
            self.assertTrue(set(seams.neighbors(key)) < ring <= set(seams.SHEETS))
            self.assertIn(len(ring), (9, 12, 16))

    def test_shared_edges_on_a_slope_detect_missing_and_changed_nodes(self):
        # The last node of one piece and first node of the next coincide.
        plane = np.arange(35, dtype="float32").reshape(5, 7)
        pieces = {
            (0, 0): plane[:3, :4],
            (0, 1): plane[:3, 3:].copy(),
            (1, 0): plane[2:, :4].copy(),
        }
        self.assertEqual(seams.edge_errors(pieces), {})
        pieces[0, 1][1, 0] = seams.NODATA
        pieces[1, 0][0, 2] += 0.5
        errors = seams.edge_errors(pieces)
        self.assertEqual(errors[(0, 0), (0, 1)]["lost"], 1)
        self.assertEqual(errors[(0, 0), (1, 0)]["changed"], 1)
        self.assertEqual(errors[(0, 0), (1, 0)]["max_abs_m"], 0.5)

    def test_matching_edges_do_not_prove_equal_interiors(self):
        left = np.zeros((3, 3))
        right = left.copy()
        right[1, 1] = 1
        self.assertEqual(seams.edge_errors({(0, 0): left, (0, 1): right}), {})
        self.assertTrue(seams.differs(seams.compare(left, right)))
        right[1, 1] = 1e-5
        self.assertFalse(seams.differs(seams.compare(left, right)))
        left[1, 1] = seams.NODATA
        self.assertEqual(seams.compare(left, right)["extra"], 1)

    def test_crop_warp_padding_and_reject_fractional_offset(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            z = np.arange(24, dtype="float32").reshape(4, 6)
            for origin in (-0.5, -0.25):
                with rasterio.open(
                    root / "dem_gmt.tif",
                    "w",
                    driver="GTiff",
                    crs="EPSG:6677",
                    transform=from_origin(origin, 1.5, 0.5, 0.5),
                    width=6,
                    height=4,
                    count=1,
                    dtype=z.dtype,
                    nodata=seams.NODATA,
                ) as dst:
                    dst.write(z, 1)
                if origin == -0.5:
                    np.testing.assert_array_equal(
                        seams.read_grid(root, (0, 2, 0, 1)), z[1:-1, 1:-1]
                    )
                else:
                    with self.assertRaisesRegex(ValueError, "格子"):
                        seams.read_grid(root, (0, 2, 0, 1))
