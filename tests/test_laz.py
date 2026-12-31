"""Ensure LAS, LAZ and mixed sheet inputs go through the same production code."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import laspy
import numpy as np
import rasterio

from validation import gmt_saitama as run


class SheetInputTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def write_sheets(self, suffixes, name="points"):
        folder = self.root / name
        folder.mkdir()
        for i, (n, suffix) in enumerate(zip(sorted(run.SHEETS), suffixes, strict=True)):
            dest = folder / str(n)
            dest.mkdir()
            path = dest / f"09JC{n}.{suffix}"
            points = laspy.create(point_format=3, file_version="1.2")
            points.header.scales = np.full(3, 0.01)
            points.x = run.XMIN + (i % 2) * 8 + np.array([0.1, 0.2, 0.3])
            points.y = run.YMIN + (i // 2) * 8 + np.array([0.1, 0.2, 0.3])
            points.z = np.array([100.0 + i, 120.0 + i, 999.0])
            points.classification = [2, 6, 7]
            points.write(path)
            with laspy.open(path) as src:
                self.assertEqual(src.header.are_points_compressed, suffix.lower() == "laz")
        return folder

    def test_las_laz_and_mixed_inputs_produce_identical_surfaces(self):
        reference = None
        for suffixes in [("las",) * 4, ("laz",) * 4, ("LAS", "LaZ", "LaS", "LAZ")]:
            with self.subTest(suffixes=suffixes):
                folder = self.write_sheets(suffixes, "-".join(suffixes))
                sources = run.resolve_sheets(folder)
                originals = {path: path.read_bytes() for path in sources.values()}
                work = self.root / f"{folder.name}-work"
                work.mkdir()
                with patch.multiple(
                    run,
                    W=17,
                    H=17,
                    XMAX=run.XMIN + 8.5,
                    YMAX=run.YMIN + 8.5,
                    GROUND=4,
                    GROUND_CELLS=4,
                ):
                    counts = run.build_dem(sources, work)
                    surface = run.build_surface(sources, work, os.getenv("PDAL_EXE", "pdal"))
                with rasterio.open(work / "dem_gmt.tif") as dem, rasterio.open(surface) as dsm:
                    self.assertEqual(dem.res, (0.5, 0.5))
                    self.assertGreater(np.count_nonzero(dem.read_masks(1)), 100)
                    self.assertEqual(np.count_nonzero(dsm.read_masks(1)), 4)
                    np.testing.assert_array_equal(
                        np.sort(dsm.read(1, masked=True).compressed()), [120, 121, 122, 123]
                    )
                    values = (counts, dem.read(1), dsm.read(1))
                    grids = [(s.transform, s.crs, s.nodata) for s in (dem, dsm)]
                    if reference is None:
                        reference = (values, grids)
                    else:
                        self.assertEqual(grids, reference[1])
                        for actual, expected in zip(values, reference[0], strict=True):
                            np.testing.assert_array_equal(actual, expected)
                for path, original in originals.items():
                    self.assertEqual(path.read_bytes(), original)

    def test_duplicate_sheet_is_ambiguous(self):
        folder = self.write_sheets(("las",) * 4)
        (folder / "09jc521.laz").touch()
        with self.assertRaisesRegex(ValueError, "09jc521.*重複"):
            run.resolve_sheets(folder)

    def test_same_file_under_two_sheet_names_is_rejected(self):
        folder = self.write_sheets(("las",) * 4)
        first = folder / "521/09JC521.las"
        second = folder / "522/09JC522.las"
        second.unlink()
        try:
            second.hardlink_to(first)
        except OSError as exc:
            self.skipTest(f"Hard links unavailable: {exc}")
        with self.assertRaisesRegex(ValueError, "同じファイル"):
            run.resolve_sheets(folder)

    def test_missing_sheet_is_identified(self):
        folder = self.write_sheets(("laz",) * 4)
        (folder / "523/09JC523.laz").rename(folder / "09jc523.xyz")
        with self.assertRaisesRegex(ValueError, "09jc523$"):
            run.resolve_sheets(folder)

    def test_text_and_zip_are_not_point_cloud_inputs(self):
        for ext in ("txt", "xyz", "csv", "zip"):
            (self.root / f"09jc521.{ext}").touch()
        with self.assertRaisesRegex(ValueError, "09jc521.*09jc524"):
            run.resolve_sheets(self.root)

    def test_missing_decoder_rejected_only_for_laz(self):
        folder = self.write_sheets(("las",) * 4)
        with patch.object(laspy.LazBackend, "detect_available", return_value=()):
            sources = run.resolve_sheets(folder)
            sources[524].rename(folder / "09jc524.laz")
            with self.assertRaisesRegex(ValueError, "lazrs-python"):
                run.resolve_sheets(folder)

    def test_renamed_las_is_not_laz(self):
        folder = self.write_sheets(("las",) * 4)
        (folder / "521/09JC521.las").rename(folder / "09jc521.laz")
        with patch.multiple(run, W=17, H=17), self.assertRaisesRegex(ValueError, "圧縮形式"):
            run.extract(run.resolve_sheets(folder), self.root)
