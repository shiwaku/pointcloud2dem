"""Equal XY can give different interior elevations even with identical seams."""

import csv
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import laspy
import numpy as np
import rasterio
from pyproj import CRS

from pointcloud2dem.__main__ import execute, parser
from pointcloud2dem.duplicates import inspect_xy, read_ground
from pointcloud2dem.grid import Fragment
from pointcloud2dem.partition import TOLERANCE
from validation import check_coverage, gmt_seams, tokyo_split
from validation.compare_workflow import compare


class DuplicateXYTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.src = self.root / "survey"
        self.out = self.root / "products"

    def test_exact_groups_across_fragments_and_in_both_end_runs(self):
        p = self.root / "points.bin"
        near = np.nextafter(1.0, 2.0)
        a = np.array([[-1, 0, 8], [1, 0, -3], [3, 2, 5], [near, 0, 8]], "float64")
        b = np.array([[3, 2, -2, 1], [1, 0, -3, 2], [-1, 0, 7, 5], [-1, 0, 6, 9]], "float64")
        p.write_bytes(a.tobytes() + b.tobytes())
        fa = Fragment(p, 0, *a.shape)
        fb = Fragment(p, a.nbytes, *b.shape)
        report = inspect_xy([fa, fb])
        self.assertEqual(
            report.summary(),
            {"repeated_xy": 3, "conflicting_xy": 2, "extra_points": 4, "max_input_range_m": 7},
        )
        np.testing.assert_array_equal(report.conflicts, [[-1, 0, 6, 8, 3], [3, 2, -2, 5, 2]])
        np.testing.assert_array_equal(read_ground(fa, report.changes, "range")[:, 2], [2, 0, 7, 0])
        np.testing.assert_array_equal(read_ground(fb, report.changes, "min")[:, 2], [-2, -3, 6, 6])
        np.testing.assert_array_equal(read_ground(fa, report.changes, "max")[:, 2], [8, -3, 5, 8])
        np.testing.assert_array_equal(read_ground(fb, report.changes, "range")[:, 3], b[:, 3])
        self.assertEqual(p.read_bytes(), a.tobytes() + b.tobytes())
        self.assertFalse(inspect_xy([]).changes)
        self.assertFalse(inspect_xy([fa]).changes)

    def survey(self, filename, records, scale=0.001):
        self.src.mkdir(exist_ok=True)
        cloud = laspy.create(point_format=6, file_version="1.4")
        cloud.header.scales = np.full(3, scale)
        cloud.header.add_crs(CRS.from_epsg(6677))
        x, y, z, codes, withheld = map(np.asarray, zip(*records, strict=True))
        cloud.x = x
        cloud.y = y
        cloud.z = z
        cloud.classification = codes
        cloud.withheld = withheld
        cloud.write(self.src / filename)

    def inputs(self):
        self.survey(
            "part-a.las",
            [
                (0, 0, 10, 2, 0),
                (0, 3.99, 10, 2, 0),
                (3.99, 0, 10, 2, 0),
                (3.99, 3.99, 10, 2, 0),
                (2, 2, 10, 2, 0),
                (2, 2, -100, 2, 1),
                (2, 2, 99, 7, 0),
            ],
        )
        self.survey("part-b.laz", [(2, 2, 12, 2, 0), (2, 2, 20, 6, 0)], 0.01)

    def run_tool(self, *options):
        return execute(parser().parse_args(["-i", str(self.src), "-o", str(self.out), *options]))

    def read(self, rel):
        with rasterio.open(self.out / rel) as ds:
            self.assertEqual(ds.tags(ns="IMAGE_STRUCTURE")["LAYOUT"], "COG")
            return ds.read(1, masked=True)

    def mosaic(self, pattern):
        return np.ma.hstack([self.read(pattern.format(f"surface_r00000_c{c:05}")) for c in (0, 1)])

    def test_optional_audit_propagates_across_seam_and_resumes_independently(self):
        self.inputs()
        with patch("pointcloud2dem.grid.CHUNK", 3):
            self.run_tool("--block-size", "4,8", "--grid-margin", "1")
        original = {f: f.stat().st_mtime_ns for f in self.out.rglob("*.tif")}
        with patch("pointcloud2dem.grid.CHUNK", 3):
            result = self.run_tool("--resume", "--check-duplicate-xy")
        self.assertTrue(all(t == f.stat().st_mtime_ns for f, t in original.items()))
        self.assertEqual(
            [v["action"] for k, v in result["actions"].items() if k.startswith("dem/")],
            ["reuse", "reuse"],
        )
        summary = result["duplicate_xy"]
        self.assertEqual(summary["conflicting_xy"], 1)
        self.assertEqual(summary["max_input_range_m"], 2)
        self.assertEqual(len(summary["affected_blocks"]), 2)
        spread = self.mosaic("qa/{}/duplicate_z_range.tif")
        self.assertEqual(spread.shape, (10, 10))
        self.assertEqual(summary["affected_cells"], int((spread > TOLERANCE).sum()))
        for c in (0, 1):
            path = self.out / f"qa/surface_r00000_c{c:05}/duplicate_xy.csv"
            with path.open(encoding="utf-8") as stream:
                rows = list(csv.DictReader(stream))
            self.assertEqual(len(rows), c)
            if rows:
                self.assertEqual([float(x) for x in rows[0].values()], [2, 2, 10, 12, 2])
        self.assertEqual(self.mosaic("qa/{}/ground_count.tif").sum(), 6)
        self.assertEqual(self.mosaic("dsm/{}.tif").max(), 20)
        resumed = self.run_tool("--resume")
        self.assertTrue(all(x["action"] == "reuse" for x in resumed["actions"].values()))
        self.assertEqual(resumed["duplicate_xy"], summary)
        surfaces = {}
        for choice in ("min", "max"):
            run = self.run_tool("--resume", "--duplicate-xy", choice)
            for key, action in run["actions"].items():
                if key.startswith(("duplicate-xy/", "dsm/")):
                    self.assertEqual(action["action"], "reuse")
            surfaces[choice] = self.mosaic("dem/{}.tif")
        np.testing.assert_array_equal(spread.mask, surfaces["min"].mask)
        np.testing.assert_array_equal(spread.mask, surfaces["max"].mask)
        np.testing.assert_allclose(
            spread.filled(0), (surfaces["max"] - surfaces["min"]).filled(0), atol=0.00001
        )
        self.assertTrue(spread.mask[0, :].all())
        self.assertTrue(spread.mask[:, -1].all())
        self.run_tool("--resume", "--no-check-duplicate-xy")
        self.assertFalse(list((self.out / "qa").rglob("duplicate_z_range.tif")))

    def test_no_conflict_needs_no_second_interpolation(self):
        self.survey(
            "flat.las", [(0, 0, 2, 2, 0), (0, 0, 2, 2, 0), (0, 3.99, 2, 2, 0), (3.99, 0, 2, 2, 0)]
        )
        self.run_tool()
        with patch("pointcloud2dem.engine.interpolate", side_effect=AssertionError):
            result = self.run_tool("--resume", "--check-duplicate-xy")
        stats = result["duplicate_xy"]
        self.assertEqual(stats["repeated_xy"], 1)
        self.assertEqual(stats["conflicting_xy"], 0)
        self.assertEqual(stats["affected_cells"], 0)
        result = self.read("qa/surface/duplicate_z_range.tif")
        np.testing.assert_array_equal(result.mask, self.read("dem/surface.tif").mask)
        self.assertEqual(result.max(), 0)

    def test_retry_limit_does_not_invalidate_an_unchanged_neighbourhood(self):
        self.inputs()
        self.run_tool("--block-size", "4,8")
        file = self.out / "manifest.json"
        previous = json.loads(file.read_text(encoding="utf8"))
        for name, record in previous["records"].items():
            if name.startswith("dem/"):
                record["dependencies"]["limit"] = 2
        file.write_text(json.dumps(previous), encoding="utf8")
        plan = self.run_tool("--dry-run", "--max-radius", "3")
        self.assertTrue(all(x["action"] == "reuse" for x in plan["actions"].values()))
        plan = self.run_tool("--dry-run", "--max-radius", "0")
        self.assertEqual(
            sum(x["action"] == "build" for k, x in plan["actions"].items() if k.startswith("dem/")),
            2,
        )

    def test_verify_blocks_and_independent_low_and_high_surfaces(self):
        self.inputs()
        common = ["--grid-margin", "1", "--duplicate-xy", "min"]
        self.run_tool(*common, "--block-size", "4,8", "--check-duplicate-xy")
        reference = self.root / "reference"
        high = self.root / "high"
        self.run_tool(*common, "-o", str(reference))
        self.run_tool("--grid-margin", "1", "--duplicate-xy", "max", "-o", str(high))
        bounds = [path / "dem/surface.tif" for path in (reference, high)]
        result = compare(reference, self.out, bounds)
        self.assertTrue(result["passed"])
        self.assertEqual(result["checked_cells"], 100)
        footprint = check_coverage.check(self.out)
        self.assertEqual(footprint["hull_vertices"], 4)
        self.assertEqual(footprint["missing_inside_hull"], 0)
        self.assertEqual(footprint["checked_cells"], 100)
        self.assertEqual(result["excluded_cells"], 0)
        self.assertEqual(result["duplicate_xy"]["range_errors"], 0)
        self.assertGreater(result["duplicate_xy"]["flagged"], 0)
        self.assertFalse(compare(reference, self.out, bounds[::-1])["passed"])
        with self.assertRaisesRegex(ValueError, "同一 XY"):
            compare(high, self.out)
        (self.out / "dem/surface_r00000_c00001.tif").rename(self.root / "missing.tif")
        with self.assertRaisesRegex(ValueError, "区画"):
            compare(reference, self.out)

    def test_hull_flags_missing_interior_not_margin_or_unassigned_blocks(self):
        # Two ground triangles leave a gap that extends into both output blocks.
        self.survey("left.las", [(0, 0, 1, 2, 0), (0, 3.99, 2, 2, 0), (1.99, 0, 2, 2, 0)])
        self.survey("right.las", [(5.99, 0, 3, 2, 0), (5.99, 3.99, 4, 2, 0), (4, 0, 3, 2, 0)])
        self.run_tool("--block-size", "4,8", "--grid-margin", "1")
        report = check_coverage.check(self.out)
        self.assertEqual(report["excluded_cells"], 40)
        self.assertEqual(report["checked_cells"], 100)
        self.assertEqual(len(report["blocks"]), 2)
        self.assertGreater(report["missing_inside_hull"], 0)
        ref = self.root / "one"
        self.run_tool("--grid-margin", "1", "-o", str(ref))
        self.assertEqual(
            compare(ref, self.out)["layers"]["dem"]["lost"], report["missing_inside_hull"]
        )
        self.run_tool("--resume", "--reference-dem", str(ref / "dem/surface.tif"))
        self.assertEqual(check_coverage.check(self.out)["missing_inside_hull"], 0)
        with (self.src / "left.las").open("ab") as f:
            f.write(b"x")
        with self.assertRaisesRegex(ValueError, "作成時と異なります"):
            check_coverage.check(self.out)

    def test_split_keeps_raw_records_in_order_and_skips_empty_blocks(self):
        self.survey(
            "sheet.las",
            [(0, 0, 1, 2, 0), (2, 2, 2, 6, 0), (3.99, 3.99, 3, 2, 1), (1.99, 1.99, 4, 7, 0)],
        )
        path = self.src / "sheet.las"
        with (
            patch.multiple(gmt_seams, WEST=0, NORTH=4, WIDTH=4, HEIGHT=4, COLS=8, ROWS=8),
            patch.object(tokyo_split, "CHUNK", 2),
        ):
            self.assertEqual(tokyo_split.split_sheet(path, (0, 0), self.out, 2), (4, 2))
            with self.assertRaisesRegex(ValueError, "図郭の外"):
                tokyo_split.split_sheet(path, (1, 0), self.root / "other", 2)
        raw = laspy.read(path).points.array
        for f, ids in (("09LD1853_00_01.las", [1, 2]), ("09LD1853_01_00.las", [0, 3])):
            with self.subTest(part=f):
                data = laspy.read(self.out / f).points.array
                self.assertEqual(data.tobytes(), raw[ids].tobytes())
        with self.assertRaisesRegex(ValueError, "分割数"):
            tokyo_split.split(self.src, self.root / "split", 7)
        with self.assertRaisesRegex(ValueError, "出力先"):
            tokyo_split.split(self.src, self.src / "split")

    def test_dsm_only_rejects_dem_quality_options(self):
        self.inputs()
        with self.assertRaisesRegex(ValueError, "DEM"):
            self.run_tool("--products", "dsm", "--check-duplicate-xy")
        with self.assertRaisesRegex(ValueError, "--inspect"):
            self.run_tool("--inspect", "--check-duplicate-xy")
        config = self.root / "settings.json"
        config.write_text('{"products": ["dsm"], "duplicate_xy": "min"}', encoding="utf8")
        with self.assertRaisesRegex(ValueError, "DEM"):
            self.run_tool("--config", str(config))
