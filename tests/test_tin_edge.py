"""Regression tests for interpolation at the edge of the Saitama point cloud."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import laspy
import numpy as np
import rasterio
from rasterio.transform import from_origin

from validation import gmt_saitama as gmt
from validation.gmt_south import compare, coverage, resolve_south
from validation.tin_edge import edge_cells, edge_nodes


class TinEdgeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name)
        self.indices = self.work / "triangles.bin"

    def test_circumcircle_touches_boundary_and_interior_is_unmarked(self):
        # The first circle has centre (150, 50) cm and is tangent to the south.
        # None of its three vertices are on the boundary. The other is interior.
        xy = np.array([[100, 50], [200, 50], [150, 100], [100, 200], [200, 200], [150, 250]])
        expected = np.zeros((7, 7), dtype=bool)
        expected[1, 2:5] = True
        expected[2, 3] = True
        for triangle in ([0, 1, 2], [2, 1, 0]):
            np.array([triangle, [3, 4, 5]], dtype=np.uint32).tofile(self.indices)
            nodes = edge_nodes(self.indices, xy, 6, 6, 50)
            np.testing.assert_array_equal(nodes, expected)

    def test_grid_alignment_masks_missing_cells(self):
        nodes = np.zeros((4, 5), dtype=bool)
        nodes[0, 2] = True
        nodes[3, 0] = True
        valid = np.ones((3, 4), dtype=bool)
        valid[2, 2] = False
        cells = edge_cells(nodes, ((0, 0), (0, 0)), valid)
        np.testing.assert_array_equal(cells, [[1, 0, 0, 0], [0, 0, 0, 0], [0, 1, 255, 0]])
        pad = ((1, 0), (1, 1))
        aligned = edge_cells(nodes, pad, np.pad(valid, pad))
        np.testing.assert_array_equal(aligned, np.pad(cells, pad, constant_values=255))

    def test_reject_invalid_triangle_stream(self):
        xy = np.array([[0, 0], [100, 0], [0, 100]])
        for ids in ([], [0, 1], [0, 1, 3], [0, 0, 2]):
            with self.subTest(ids=ids), self.assertRaises(ValueError):
                np.array(ids, dtype=np.uint32).tofile(self.indices)
                edge_nodes(self.indices, xy, 2, 2, 50)

    def test_reject_namesake_southern_sheet_before_gridding(self):
        path = self.work / "09jc621.las"
        pts = laspy.create(point_format=3, file_version="1.2")
        pts.x, pts.y, pts.z = [-71000.0], [11999.99], [400.0]
        pts.write(path)
        with (
            patch("validation.gmt_south.SOUTH", {621: (-72000, 2, 1)}),
            self.assertRaisesRegex(ValueError, "秩父の 09jc621"),
        ):
            resolve_south(self.work)
        with patch("validation.gmt_south.SOUTH", {621: (-72000, 1, 1)}):
            self.assertEqual(resolve_south(self.work), {621: path})
            pts.y = [12000.0]
            pts.write(path)
            with self.assertRaisesRegex(ValueError, "秩父の 09jc621"):
                resolve_south(self.work)

    def test_sparse_southern_edge_with_and_without_neighbours(self):
        # A real ground return in the test cell does not prevent interpolation
        # between two high points 8 m apart on its southern boundary.
        original = [(0, 0, 120), (8, 0, 120), (3.75, 0.25, 100)]
        original += [(x, y, 100) for y in (0.5, 1.5, 2.5, 3.5, 4) for x in range(9)]
        south = [(x, -0.5, 100) for x in range(9)]
        for filename, points in (("base.txt", original), ("south.txt", south)):
            (self.work / filename).write_text(
                "".join(f"{i},{x},{y},{z}\n" for i, (x, y, z) in enumerate(points)),
                encoding="ascii",
            )

        def run(files, *, indices=False):
            work = self.work / f"run-{len(files)}-{indices}"
            work.mkdir()
            cmds = gmt.dem_commands(files, region=(0, 8, 0, 4), indices=indices)
            if indices:
                with self.indices.open("wb") as stream:
                    gmt.command(cmds.pop(0), work, stdout=stream)
            for cmd in cmds:
                gmt.command(cmd, work)
            with rasterio.open(work / "dem_gmt.tif") as ds:
                return ds.read(1, masked=True).filled(np.nan), ds.transform

        before, transform = run(["../base.txt"], indices=True)
        reference, reference_transform = run(["../base.txt"])
        after, after_transform = run(["../base.txt", "../south.txt"])
        self.assertEqual(transform, reference_transform)
        self.assertEqual(transform, after_transform)
        np.testing.assert_array_equal(before, reference)
        xy = np.rint(np.array(original)[:, :2] * 100).astype(np.int32)
        nodes = edge_nodes(self.indices, xy, 16, 8, 50)
        left, top = map(int, (~transform) * (0, 4))
        height, width = before.shape
        pad = ((top, height - top - 8), (left, width - left - 16))
        edge = edge_cells(nodes, pad, np.isfinite(before))
        cell = top + 7, left + 7
        self.assertEqual(before[cell], 110)
        self.assertEqual(after[cell], 100)
        self.assertEqual(edge[cell], 1)
        self.assertEqual(edge[top + 3, left + 7], 0)
        self.assertTrue((edge[~np.isfinite(before)] == 255).all())

    def test_comparison_excludes_outside_and_nodata_and_uses_southern_source_row(self):
        transform = from_origin(-70000, 12001, 0.5, 0.5)
        na = np.nan
        before = np.array([[2, 0, na, na], [12, na, 3, na], [na, na, na, na]])
        after = np.array([[2.01, na, na, na], [1, 2, 1, na], [na, na, na, na]])
        dsm = np.array([[1, 0, na, na], [1, 1, na, na], [na, na, na, na]])
        inside = np.ones_like(before, dtype=bool)
        inside[:, -1] = False
        edge = np.where(np.isfinite(before), 0, 255)
        edge[1, :3:2] = 1
        report, delta = compare(before, after, dsm, inside, edge, transform)
        row = report["south_row"]
        self.assertEqual((row["four"]["missing"], row["six"]["missing"]), (1, 0))
        self.assertEqual((row["four"]["above_1m"], row["six"]["above_1m"]), (1, 0))
        self.assertEqual((row["four"]["common"], row["six"]["common"]), (1, 2))
        self.assertEqual((report["gained"], report["lost"]), (1, 1))
        self.assertEqual(report["tin_edge"]["max_unmarked_change_m"], 0.01)
        self.assertEqual(report["sites_above_10m"][0]["y"], 12000.25)
        self.assertEqual(delta[1, 0], -11)
        self.assertTrue(np.isnan(delta[1, 1]))
        self.assertIsNone(coverage(before[2], dsm[2], inside[2])["max_dem_minus_dsm_m"])
        dsm[0, -1] = 1
        with self.assertRaisesRegex(ValueError, "指定区域の外"):
            compare(before, after, dsm, inside, edge, transform)
