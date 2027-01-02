"""Generic file inspection, cell alignment and dependency-aware restart on small surveys."""

import json
import subprocess
import sys
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import fiona
import laspy
import numpy as np
import rasterio
from pyproj import CRS
from shapely.geometry import box, mapping

from pointcloud2dem import engine
from pointcloud2dem.__main__ import execute, parser
from pointcloud2dem.clip import clip
from pointcloud2dem.cloud import Selection, cell_index, inspect, scaled
from pointcloud2dem.grid import Layout, Parts
from pointcloud2dem.state import State


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.data = self.root / "input"
        self.out = self.root / "out"
        self.a = self.data / "forest.LAS"
        self.b = self.data / "sub" / "ridge.laz"
        self.survey(self.a, 0)
        self.survey(self.b, 4)

    @staticmethod
    def survey(path, west, *, epsg=6677, delta=0, ground=2):
        path.parent.mkdir(exist_ok=True, parents=True)
        points = laspy.create(point_format=6, file_version="1.4")
        points.header.scales = np.array([0.001, 0.001, 0.001])
        if epsg is not None:
            points.header.add_crs(CRS.from_epsg(epsg))
        coords = [(x, y) for x in (0, 1, 2, 3.999) for y in (0, 1, 2, 3.999)]
        coords += [(0.02, 0.02)] * 5
        points.x = np.array([x + west for x, y in coords])
        points.y = np.array([y for x, y in coords])
        points.z = np.array([x + y - 2 + delta for x, y in coords[:-5]] + [10, 99, 101, 103, 8])
        points.classification = [ground] * 16 + [6, 7, 18, 2, 5]
        points.withheld = [0] * 19 + [1, 0]
        points.write(path)

    def boundary(self, cut=3):
        path = self.root / "N03-20260101_01.geojson"
        with fiona.open(
            path,
            "w",
            driver="GeoJSON",
            crs="EPSG:6677",
            schema={"geometry": "Polygon", "properties": {"N03_007": "str"}},
        ) as layer:
            for code, shape in [("01101", box(-1, -1, cut, 5)), ("01102", box(cut, -1, 9, 5))]:
                layer.write({"geometry": mapping(shape), "properties": {"N03_007": code}})
        return str(path)

    def run_tool(self, *args, src=None, out=None):
        argv = ["-i", str(src or self.data), "-o", str(out or self.out), *args]
        return execute(parser().parse_args(argv))

    def report(self):
        return json.loads((self.out / "manifest.json").read_text(encoding="utf-8"))

    @staticmethod
    def read(p):
        with rasterio.open(p) as ds:
            if ds.tags(ns="IMAGE_STRUCTURE")["LAYOUT"] != "COG":
                raise AssertionError(p)
            return ds.transform, ds.nodata, ds.read(1)

    def assert_same(self, a, b, patterns=("dem/*.tif", "dsm/*.tif", "qa/*/*.tif")):
        for pattern in patterns:
            pieces = sorted(f.relative_to(a) for f in a.glob(pattern))
            self.assertTrue(pieces)
            self.assertEqual(pieces, sorted(f.relative_to(b) for f in b.glob(pattern)))
            for rel in pieces:
                x, y = self.read(a / rel), self.read(b / rel)
                self.assertEqual(x[:2], y[:2])
                np.testing.assert_array_equal(x[2], y[2])

    def test_inspection_counts_flags_and_absent_ground_without_writing(self):
        self.survey(self.b, 4, ground=5)
        r = self.run_tool("--inspect")
        self.assertFalse(self.out.exists())
        self.assertEqual(r["no_ground"], [str(self.b.resolve())])
        first = r["files"][0]
        self.assertEqual((first["points"], first["ground"], first["ground_cells"]), (21, 16, 16))
        self.assertEqual((first["excluded"], first["withheld"], first["surface"]), (3, 1, 18))
        self.assertEqual(first["classes"]["2"], 17)
        self.assertEqual(first["scale"], [0.001] * 3)
        self.assertEqual(first["ground_fraction"], 0.25)
        self.assertIn("鉛直基準", r["warnings"][0])
        with self.assertRaisesRegex(ValueError, "地盤点"):
            self.run_tool(src=self.b)
        self.run_tool("--products", "dsm", src=self.b)
        self.assertFalse((self.out / "dem").exists())

    def test_reject_missing_or_conflicting_crs_and_nonmetre_units(self):
        self.survey(self.b, 4, epsg=None)
        with self.assertRaisesRegex(ValueError, "ridge.laz.*epsg"):
            self.run_tool("--inspect")
        r = self.run_tool("--inspect", "--epsg", "6677")
        self.assertTrue(r["files"][1]["crs_assumed"])
        with self.assertRaisesRegex(ValueError, "矛盾"):
            self.run_tool("--inspect", "-e", "6676")
        self.survey(self.b, 4, epsg=6678)
        with self.assertRaisesRegex(ValueError, "混在"):
            self.run_tool("--inspect")
        for epsg in (4326, 2263):
            self.survey(self.b, 4, epsg=epsg)
            with self.assertRaisesRegex(ValueError, "メートル"):
                self.run_tool("--inspect")
        self.assertFalse(self.out.exists())

    def test_corrupt_empty_duplicate_and_conflicting_settings(self):
        empty = self.root / "empty"
        empty.mkdir()
        with self.assertRaisesRegex(ValueError, "ありません"):
            self.run_tool("--inspect", src=empty)
        with self.assertRaisesRegex(ValueError, "重複"):
            self.run_tool("-i", str(self.a))
        with self.assertRaisesRegex(ValueError, "重複"):
            self.run_tool("--ground-classes", "7")
        with self.assertRaisesRegex(ValueError, "格子間隔"):
            self.run_tool("-r", "nan")
        self.b.write_bytes(b"corrupt")
        with self.assertRaisesRegex(ValueError, "ridge.laz"):
            self.run_tool("--inspect")
        self.b.unlink()
        self.a.write_bytes(self.a.read_bytes()[:-80])
        with self.assertRaisesRegex(ValueError, "forest.LAS"):
            self.run_tool("--inspect")
        self.assertFalse(self.out.exists())

    def test_exact_integer_cells_with_signed_coordinates_and_offsets(self):
        raw = np.array([-400, -301, -300, -1, 0, 99, 100, 200], np.int32)
        np.testing.assert_array_equal(cell_index(raw, 0.001, 0.1, 0.1), [-3, -3, -2, 0, 1, 1, 2, 3])
        self.survey(self.a, -4)
        r = inspect([self.a], 0.5, Selection())
        self.assertEqual(r["files"][0]["extent"], [-8, 0, 0, 8])

    def test_las_and_its_lossless_laz_copy_cannot_be_double_counted(self):
        laspy.read(self.a).write(self.b)
        with self.assertRaisesRegex(ValueError, "重複.*forest.LAS.*ridge.laz"):
            self.run_tool("--inspect")

    def test_decimal_rounding_and_original_order_across_block_boundaries(self):
        raw = np.arange(-7_150_000, -7_140_000, dtype=np.int32)
        expected = np.array([float(Decimal(int(x)) * Decimal("0.01")) for x in raw])
        np.testing.assert_array_equal(scaled(raw, 0.01, 0.0), expected)
        self.assertTrue(np.any(raw * 0.01 != expected))
        records = inspect([self.b, self.a], 0.5, Selection())["files"]
        self.assertEqual([Path(r["path"]) for r in records], [self.b, self.a])
        layout = Layout(records, 0.5, (6, 5), "test")
        parts = Parts(layout, Selection(), self.root)
        keys = sorted(layout.tiles)
        with patch("pointcloud2dem.grid.CHUNK", 11):
            # Some chunks are read again when a seam retry adds neighbours.
            parts.build(keys[::2], ())
            parts.build(keys[1::2], ())
        paths = parts.ground_inputs(keys, self.root)
        actual = np.concatenate([np.fromfile(p, dtype="float64").reshape(-1, 3) for p in paths])
        expected = []
        for path in (self.b, self.a):
            las = laspy.read(path)
            expected.extend(
                [
                    [x / 1000, y / 1000, z / 1000]
                    for x, y, z in zip(las.X[:16], las.Y[:16], las.Z[:16], strict=True)
                ]
            )
        np.testing.assert_array_equal(actual, expected)

    def test_optional_nodata_margin_only_on_the_outer_boundary(self):
        common = self.root / "common"
        self.run_tool("--grid-margin", "1", out=common)
        result = self.run_tool(
            "--block-size",
            "8",
            "--grid-margin",
            "1",
            "--reference-dem",
            str(common / "dem/surface.tif"),
        )
        self.assertEqual(result["grid"]["transform"], [0.5, 0, -0.5, 0, -0.5, 4.5])
        self.assertEqual(self.report()["seams"]["final"]["cells"], 180)
        for product in ("dem", "dsm"):
            styles = list((self.out / product).glob("*.qml"))
            self.assertEqual(len(styles), 2)
            self.assertEqual(styles[0].read_bytes(), styles[1].read_bytes())
            self.assertEqual(
                styles[0].read_bytes(), (common / product / "surface.qml").read_bytes()
            )
        for path, fill in (
            ("dem/{}.tif", -9999),
            ("dsm/{}.tif", -9999),
            ("qa/{}/ground_count.tif", 0),
            ("qa/{}/dem_status.tif", 0),
        ):
            ref = self.read(common / path.format("surface"))[2]
            pieces = [
                self.read(self.out / path.format(f"surface_r00000_c{i:05}")) for i in range(2)
            ]
            self.assertEqual(pieces[0][0].c, -0.5)
            self.assertEqual(pieces[1][0].c, 4.0)
            self.assertEqual(ref.shape, (10, 18))
            np.testing.assert_array_equal(np.hstack([p[2] for p in pieces]), ref)
            self.assertTrue(np.all(ref[[0, -1], :] == fill))
            self.assertTrue(np.all(ref[:, [0, -1]] == fill))
        with self.assertRaisesRegex(ValueError, "一括 DEM"):
            self.run_tool("--resume", "--reference-dem", str(self.out / "dem/invalid.tif"))
        self.run_tool("--resume", "--grid-margin", "0", "--no-reference-dem")
        self.assertEqual(
            self.report()["records"]["dem/surface_r00000_c00000"]["stats"]["cells"], 64
        )

    def test_mixed_las_laz_and_single_product_grids(self):
        first = self.run_tool()
        self.assertEqual(first["grid"]["width"], 16)
        self.assertEqual(first["grid"]["height"], 8)
        delta = self.read(self.out / "qa/surface/dsm_minus_dem.tif")
        self.assertEqual(delta[2].dtype, np.dtype("float32"))
        raw = self.read(self.out / "dsm/surface.tif")[2]
        self.assertEqual(raw[-1, 0], 10)
        self.assertEqual(raw[-1, 2], -1)
        self.assertEqual(raw[-1, 4], 0)
        self.assertEqual(raw[0, 0], np.float32(1.999))
        self.assertEqual(raw[-1, 1], -9999)
        for ext in ("las", "laz"):
            folder = self.root / ext
            self.survey(folder / f"a.{ext}", 0)
            self.survey(folder / f"b.{ext}", 4)
            other = self.root / f"out-{ext}"
            self.run_tool(src=folder, out=other)
            self.assert_same(self.out, other)
        for product in ("dem", "dsm"):
            dst = self.root / product
            r = self.run_tool(
                "--config", str(self.out / "config.json"), "--products", product, out=dst
            )
            self.assertEqual(first["grid"], r["grid"])
            self.assert_same(self.out, dst, (f"{product}/*.tif",))
            self.assertTrue((dst / product / "surface.qml").is_file())
            self.assertFalse((dst / ("dsm" if product == "dem" else "dem")).exists())

    def test_interruption_and_exact_resume_after_checked_first_tile(self):
        args = ["--block-size", "8"]
        real = engine.interpolate
        calls = []

        def stop(*a, **kw):
            calls.append(a[0])
            if len(calls) == 2:
                raise KeyboardInterrupt
            return real(*a, **kw)

        with (
            patch("pointcloud2dem.engine.interpolate", side_effect=stop),
            self.assertRaises(KeyboardInterrupt),
        ):
            self.run_tool(*args)
        self.assertFalse((self.out / "dem").exists())
        self.assertEqual(self.report()["status"], "failed")
        self.assertEqual(
            self.report()["records"]["dem/surface_r00000_c00000"]["status"], "complete"
        )
        self.assertEqual(self.report()["records"]["dem/surface_r00000_c00001"]["status"], "failed")
        result = self.run_tool("--resume")
        self.assertEqual(result["actions"]["dem/surface_r00000_c00000"]["action"], "reuse")
        clean = self.root / "fresh"
        self.run_tool(*args, out=clean)
        self.assert_same(self.out, clean)
        for path in ("qa/summary.json", "config.json"):
            self.assertEqual((self.out / path).read_bytes(), (clean / path).read_bytes())

    def test_hard_stop_replays_only_complete_stages(self):
        # A second process exits after opening its second DEM stage. No Python
        # cleanup, exception handling or final manifest write can run there.
        program = """
import os
from pointcloud2dem import engine
from pointcloud2dem.__main__ import main
interpolate = engine.interpolate
calls = 0

def interrupt(*args):
    global calls
    calls += 1
    if calls == 2:
        os._exit(93)
    return interpolate(*args)

engine.interpolate = interrupt
main()
"""
        stopped = subprocess.run(
            [
                sys.executable,
                "-c",
                program,
                "-i",
                str(self.data),
                "-o",
                str(self.out),
                "--block-size",
                "8",
            ],
            capture_output=True,
            timeout=90,
            check=False,
        )
        self.assertEqual(stopped.returncode, 93, stopped.stderr)
        self.assertEqual(self.report()["status"], "running")
        log = self.out / ".verified/progress.jsonl"
        with log.open("ab") as stream:
            stream.write(b'{"partial":')
        plan = self.run_tool("--dry-run")["actions"]
        self.assertEqual(plan["dem/surface_r00000_c00000"]["action"], "reuse")
        self.assertEqual(plan["dem/surface_r00000_c00001"]["action"], "build")
        actions = self.run_tool("--resume")["actions"]
        self.assertEqual(actions["dem/surface_r00000_c00000"]["action"], "reuse")
        self.assertFalse(log.exists())
        self.assertEqual(self.report()["status"], "complete")
        resources = self.report()["resources"]
        self.assertGreater(resources["elapsed_s"], 0)
        self.assertGreater(resources["peak_rss_sampled_bytes"], 0)
        self.assertGreater(resources["peak_point_workspace_sampled_bytes"], 0)
        clean = self.root / "fresh"
        self.run_tool("--block-size", "8", out=clean)
        self.assert_same(clean, self.out)
        self.assertEqual(
            (self.out / "qa/summary.json").read_bytes(), (clean / "qa/summary.json").read_bytes()
        )

    def test_plan_checks_content_and_dependencies_not_timestamps(self):
        self.survey(self.data / "third.las", 8)
        self.run_tool("--block-size", "8")
        original = (self.out / "manifest.json").read_bytes()
        self.survey(self.a, 0, delta=3)
        plan = self.run_tool("--dry-run")["actions"]
        self.assertEqual((self.out / "manifest.json").read_bytes(), original)
        changed = {k for k, v in plan.items() if v["action"] == "build"}
        for name in (
            "dem/surface_r00000_c00000",
            "dem/surface_r00000_c00001",
            "dsm/surface_r00000_c00000",
        ):
            self.assertIn(name, changed)
        self.assertNotIn("dem/surface_r00000_c00002", changed)
        self.assertNotIn("dsm/surface_r00000_c00001", changed)
        actual = self.run_tool("--resume")["actions"]
        self.assertEqual(actual["dsm/surface_r00000_c00001"]["action"], "reuse")
        self.assertEqual(actual["dem/surface_r00000_c00001"]["action"], "build")

    def test_class_and_n03_changes_only_recompute_dependent_stages(self):
        path = self.boundary()

        def area(code):
            return ["--n03", path, "--municipality", code]

        self.run_tool(*area("01101"))

        def changed(*params):
            actions = self.run_tool("--resume", *params)["actions"]
            return {name.split("/")[0] for name, act in actions.items() if act["action"] == "build"}

        self.assertEqual(changed(*area("01101")), set())
        dsm = self.out / "dsm/surface.tif"
        mtime = dsm.stat().st_mtime_ns
        self.assertEqual(
            changed(*area("01101"), "--ground-classes", "2,5"), {"dem", "qa", "clip-dem"}
        )
        self.assertEqual(mtime, dsm.stat().st_mtime_ns)
        self.assertEqual(changed(*area("01101"), "--dsm-classes", "2,5"), {"dsm", "qa", "clip-dsm"})
        self.assertEqual(changed(*area("01102")), {"mask", "clip-dem", "clip-dsm"})
        self.boundary(2)
        self.assertEqual(changed(*area("01102")), {"mask", "clip-dem", "clip-dsm"})
        self.assertEqual(
            changed(*area("01102"), "--exclude-classes", "7,18,9") & {"dem", "dsm"}, {"dem", "dsm"}
        )
        self.assertEqual(
            changed(*area("01102"), "-r", "1") & {"dem", "dsm", "mask"}, {"dem", "dsm", "mask"}
        )
        other = self.root / "independent"
        clip(
            dem=self.out / "dem/surface.tif",
            dsm=self.out / "dsm/surface.tif",
            out=other,
            n03=Path(path),
            municipalities=["01102"],
        )
        for kind, name in [("dem", "dem"), ("dsm", "dsm"), ("qa", "clip_mask")]:
            x = self.read(self.out / f"clipped/{kind}/surface.tif")
            y = self.read(other / f"{kind}/{name}.tif")
            self.assertEqual(x[:2], y[:2])
            np.testing.assert_array_equal(x[2], y[2])

    def test_resume_without_input_or_n03_uses_verified_inspection(self):
        self.run_tool("--n03", self.boundary(), "--municipality", "01101")
        before = {f: f.stat().st_mtime_ns for f in self.out.rglob("*") if f.is_file()}

        def invoke(*args):
            return execute(parser().parse_args(["-o", str(self.out), *args]))["actions"]

        with patch("pointcloud2dem.cloud.inspect_file", side_effect=AssertionError):
            actions = invoke("--dry-run")
            self.assertEqual(len(actions), 6)
            self.assertTrue(all(v["action"] == "reuse" for v in actions.values()))
            self.assertEqual(before, {p: p.stat().st_mtime_ns for p in before})
            self.assertEqual(invoke("--resume"), actions)
            updated = invoke("--resume", "--municipality", "01102")
            self.assertEqual(
                {k.split("/")[0] for k, v in updated.items() if v["action"] == "build"},
                {"mask", "clip-dem", "clip-dsm"},
            )
        self.assertEqual(self.report()["region"]["n03"]["municipalities"], ["01102"])
        new = self.root / "N03-20270101_01.geojson"
        new.write_bytes(Path(self.boundary(2)).read_bytes())
        updated = invoke("--resume", "--n03", str(new))
        self.assertEqual(
            {k.split("/")[0] for k, v in updated.items() if v["action"] == "build"},
            {"mask", "clip-dem", "clip-dsm"},
        )
        self.assertEqual(self.report()["region"]["n03"]["municipalities"], ["01102"])
        self.assertEqual(self.report()["region"]["n03_source"]["version"], "20270101")

    def test_reference_compares_interiors_even_when_shared_nodes_match(self):
        combined = self.root / "combined"
        self.run_tool("--products", "dem", out=combined)
        path = combined / "dem/surface.tif"
        self.run_tool("--reference-dem", str(path), "--block-size", "8")
        seams = self.report()["seams"]
        self.assertEqual(seams["scope"], "all_cells")
        self.assertEqual(seams["final"]["cells"], 128)
        for style in (self.out / "dem").glob("*.qml"):
            self.assertEqual(style.read_bytes(), (combined / "dem/surface.qml").read_bytes())
        self.assertEqual(seams["final"]["changed"], 0)
        before = (self.out / "dem/surface_r00000_c00000.tif").read_bytes()
        with rasterio.open(path) as src:
            profile, data = src.profile, src.read(1)
        data[3, 4] += 1
        with rasterio.open(path, "w", **profile) as dst:
            dst.write(data, 1)
        with self.assertRaisesRegex(ValueError, "差が残って"):
            self.run_tool("--resume")
        manifest = self.report()
        self.assertEqual(manifest["status"], "failed")
        self.assertEqual(manifest["seams"]["final"]["changed"], 1)
        self.assertEqual(manifest["seams"]["unresolved"], ["surface_r00000_c00000"])
        self.assertEqual(before, (self.out / "dem/surface_r00000_c00000.tif").read_bytes())
        self.run_tool("--resume", "--no-reference-dem")
        self.assertEqual(self.report()["seams"]["scope"], "shared_nodes_only")

    def test_unverified_record_must_be_reprocessed(self):
        self.run_tool("--products", "dsm")
        previous = self.report()
        previous["records"]["dsm/surface"]["verified"] = False
        (self.out / "manifest.json").write_text(json.dumps(previous), encoding="utf-8")
        self.assertEqual(self.run_tool("--dry-run")["actions"]["dsm/surface"]["action"], "build")
        self.assertEqual(self.run_tool("--resume")["actions"]["dsm/surface"]["action"], "build")

    def test_corrupt_or_missing_files_are_not_reused(self):
        self.run_tool()
        path = self.out / "dem/surface.tif"
        expected = path.read_bytes()
        path.write_bytes(b"partial")
        (self.out / ".verified/dsm/surface.tif").unlink()
        result = self.run_tool("--resume")
        self.assertEqual(result["actions"]["dem/surface"]["action"], "build")
        self.assertEqual(result["actions"]["dsm/surface"]["action"], "build")
        self.assertEqual(path.read_bytes(), expected)
        previous = self.report()
        self.assertEqual(previous["status"], "complete")
        self.assertTrue(all(item["verified"] for item in previous["records"].values()))
        self.assertTrue(
            all(a["action"] == "reuse" for a in self.run_tool("--dry-run")["actions"].values())
        )
        with self.assertRaises(FileExistsError):
            self.run_tool()
        with self.assertRaisesRegex(ValueError, "別のフォルダ"):
            self.run_tool(out=self.data / "output")
        with self.assertRaises(FileExistsError):
            State(self.out)
