"""Exercise the same GMT, GDAL and PDAL operations on small local data."""

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import laspy
import numpy as np
import rasterio
from rasterio.transform import from_origin

from validation import gmt_saitama as run


class SurfaceTests(unittest.TestCase):
    def test_las_keeps_raw_ground_points_including_duplicate_xy(self):
        with tempfile.TemporaryDirectory() as td:
            data = Path(td) / "input"
            work = Path(td) / "work"
            data.mkdir()
            work.mkdir()
            pts = laspy.create(point_format=3, file_version="1.2")
            pts.header.scales = np.array([0.01, 0.01, 0.01])
            pts.x = run.XMIN + np.array([0.1, 0.1, 0.1, 0.5, 0.7])
            pts.y = run.YMIN + np.array([0.2, 0.2, 0.2, 0.5, 0.5])
            pts.z = np.array([10.0, 999.0, 11.25, 12.0, 888.0])
            pts.classification = [2, 5, 2, 2, 6]
            path = data / "09jc521.las"
            pts.write(path)
            original = path.read_bytes()
            xy_cm = np.empty((3, 2), dtype=np.int32)
            with patch.multiple(run, SHEETS=(521,), GROUND=3, GROUND_CELLS=2, W=2, H=2):
                files, counts = run.extract(run.resolve_sheets(data), work, xy_cm)
            np.testing.assert_array_equal(xy_cm, [[10, 20], [10, 20], [50, 50]])
            self.assertEqual(files, ["09jc521_grd.txt"])
            self.assertEqual(
                (work / files[0]).read_text(encoding="ascii").splitlines(),
                [
                    "0,-71499.90,12000.20,10.00",
                    "2,-71499.90,12000.20,11.25",
                    "3,-71499.50,12000.50,12.00",
                ],
            )
            np.testing.assert_array_equal(counts, [[0, 1], [2, 0]])
            self.assertEqual(path.read_bytes(), original)

    def test_gmt_commands_match_saitama_run(self):
        reference = Path(run.__file__).parent / "results/gmt-commands.json"
        commands = run.dem_commands([f"09jc{i}_grd.txt" for i in run.SHEETS], indices=True)
        self.assertEqual(commands, json.loads(reference.read_text(encoding="utf-8")))

    def test_gmt_interpolates_long_edges_and_preserves_nodata(self):
        # All triangle edges exceed 4 m. A hidden edge cap would remove the plane.
        with tempfile.TemporaryDirectory() as td:
            work = Path(td)
            source = work / "plane.txt"
            source.write_text("0,0,0,100\n1,8,0,116\n2,0,8,124\n3,8,8,140\n", encoding="ascii")
            for cmd in run.dem_commands([source.name], region=(-2, 10, -2, 10)):
                run.command(cmd, work)
            with rasterio.open(work / "dem_gmt.tif") as ds:
                self.assertEqual(ds.res, (0.5, 0.5))
                self.assertEqual(ds.nodata, -9999)
                self.assertEqual(ds.crs.to_epsg(), 6677)
                self.assertEqual(ds.transform.c % 0.5, 0)
                self.assertEqual(ds.transform.f % 0.5, 0)
                z = ds.read(1)
                rows, cols = np.indices(z.shape)
                x, y = ds.transform * (cols + 0.5, rows + 0.5)
                interior = (x > 0) & (x < 8) & (y > 0) & (y < 8)
                self.assertEqual(int(interior.sum()), 256)
                np.testing.assert_allclose(
                    z[interior], (100 + 2 * x + 3 * y)[interior], rtol=0, atol=1e-4
                )
                self.assertEqual(z[ds.index(-1.25, -1.25)], ds.nodata)
                self.assertEqual(z[ds.index(9.25, 9.25)], ds.nodata)

    def test_dsm_cell_max_excludes_noise_and_withheld(self):
        with tempfile.TemporaryDirectory() as td:
            work = Path(td)
            path = work / "points.las"
            pts = laspy.create(point_format=3, file_version="1.2")
            pts.x = run.XMIN + np.array([0.1, 0.2, 0.3, 0.2, 0.1, 0.4, 0.5, 0.1])
            pts.y = run.YMIN + np.array([0.1, 0.1, 0.1, 0.1, 0.1, 0.1, 0.1, 0.5])
            pts.z = np.array([100.0, 115.0, 120.0, 999.0, 998.0, 997.0, 0.0, -10.0])
            pts.classification = [2, 5, 6, 7, 18, 6, 2, 2]
            pts.withheld = [0, 0, 0, 0, 0, 1, 0, 0]
            pts.write(path)
            out = work / "surface.tif"
            steps = run.surface_pipeline([path], out)
            steps[-1].update(width=2, height=2)
            subprocess.run(
                [os.getenv("PDAL_EXE", "pdal"), "pipeline", "--stream", "--stdin"],
                input=json.dumps(steps),
                text=True,
                check=True,
            )
            with rasterio.open(out) as ds:
                self.assertEqual(ds.crs.to_epsg(), 6677)
                self.assertEqual(ds.transform, from_origin(run.XMIN, run.YMIN + 1, 0.5, 0.5))
                self.assertEqual(ds.nodata, -9999)
                np.testing.assert_array_equal(ds.read(1), [[-10, -9999], [120, 0]])
