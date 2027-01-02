"""Synthetic N03-style administrative selection and exact grid/value checks."""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

import fiona
import numpy as np
import rasterio
from pyproj import Transformer
from rasterio.features import geometry_mask
from rasterio.transform import from_origin
from shapely.geometry import Polygon, box, mapping
from shapely.ops import transform

from pointcloud2dem.clip import clip


class ClipTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.dem = self.root / "original.tif"
        self.dsm = self.root / "surface.tif"
        self.out = self.root / "clipped"
        self.n03 = self.root / "test.gpkg"
        self.z = np.arange(32, dtype=np.float32).reshape(4, 8) - 8
        self.z[0, 0] = -9999
        self.surface = self.z + 10
        self.surface[0, 0] = 50
        self.surface[2, 2] = -9999
        self.write_raster(self.dem, self.z)
        self.write_raster(self.dsm, self.surface)
        # Includes a hole, an exclave, a neighbouring municipality and a second prefecture.
        self.areas = [
            ("01101", box(0, 0, 3.1, 4).difference(box(1, 1, 2, 2))),
            ("01101", box(7, 3, 8, 4)),
            ("01102", box(3.1, 0, 5, 4)),
            ("02101", box(5, 0, 7, 4)),
            ("03101", box(100, 100, 101, 101)),
        ]
        self.write_vector(self.n03, self.areas)

    @staticmethod
    def write_raster(path, values, origin=0):
        with rasterio.open(
            path,
            "w",
            driver="GTiff",
            width=8,
            height=4,
            crs="EPSG:6677",
            transform=from_origin(origin, 4, 1, 1),
            count=1,
            dtype="float32",
            nodata=-9999,
        ) as dst:
            dst.write(values, 1)
            dst.update_tags(TIN_MAX_EDGE="unlimited")

    @staticmethod
    def write_vector(path, areas, driver="GPKG", crs="EPSG:6677"):
        with fiona.open(
            path,
            "w",
            driver=driver,
            crs=crs,
            schema={"geometry": "Polygon", "properties": {"N03_007": "str:5"}},
        ) as dataset:
            for code, poly in areas:
                dataset.write({"geometry": mapping(poly), "properties": {"N03_007": code}})

    def run_clip(self, **kwargs):
        opts = {"dem": self.dem, "n03": self.n03, "out": self.out}
        opts.update(kwargs)
        return clip(**opts)

    def assert_mask(self, mask):
        with rasterio.open(self.out / "qa/clip_mask.tif") as ds:
            np.testing.assert_array_equal(ds.read(1), mask)
            self.assertEqual(ds.nodata, 255)

    @patch("pointcloud2dem.clip.TILE", 2)
    def test_town_and_prefecture_narrow_to_town(self):
        raw = self.dem.read_bytes()
        report = self.run_clip(dsm=self.dsm, prefectures=["01"], municipalities=["01101"])
        mask = np.zeros((4, 8), dtype=bool)
        mask[:, :3] = True
        mask[2, 1] = False
        mask[0, 7] = True
        self.assert_mask(mask)
        self.assertEqual(report["inside_cells"], 12)
        self.assertEqual(report["n03"]["selected_codes"], ["01101"])
        for key, values in (("dem", self.z), ("dsm", self.surface)):
            with rasterio.open(self.out / key / f"{key}.tif") as out:
                self.assertEqual(out.transform, from_origin(0, 4, 1, 1))
                self.assertEqual(out.crs.to_epsg(), 6677)
                self.assertEqual(out.nodata, -9999)
                self.assertEqual(out.tags()["TIN_MAX_EDGE"], "unlimited")
                self.assertEqual(out.tags(ns="IMAGE_STRUCTURE")["LAYOUT"], "COG")
                np.testing.assert_array_equal(out.read(1), np.where(mask, values, -9999))
                self.assertEqual(report["products"][key]["after"], 11)
        self.assertEqual(self.dem.read_bytes(), raw)
        self.assertEqual(
            report, json.loads((self.out / "qa/clip_summary.json").read_text(encoding="utf-8"))
        )
        with self.assertRaises(FileExistsError):
            self.run_clip(prefectures=["01"])

    def test_batch_matches_one_clip_with_different_names_and_nested_files(self):
        from validation.clip_tiles import compare_rasters, split

        one = self.root / "one"
        self.run_clip(dsm=self.dsm, out=one, municipalities=["01101"])
        dem, dsm = self.root / "dem", self.root / "dsm"
        split(self.dem, dem, 4)
        split(self.dsm, dsm, 4)
        for path in dsm.rglob("*.tif"):
            path.rename(path.with_name("surface_" + path.stem + ".TIFF"))
        r = self.run_clip(dem=dem, dsm=dsm, municipalities=["01101"])
        self.assertEqual(len(r["sheets"]), 16)
        self.assertEqual(r["inside_cells"], 12)
        self.assertEqual({s["area"] for s in r["sheets"]}, {"inside", "partial", "outside"})
        self.assertGreater(r["products"]["dem"]["all_nodata"], 0)
        self.assertEqual(len(r["n03_source"]["sha256"][self.n03.name]), 64)
        for key in ("dem", "dsm", "qa"):
            single = one / key / ("clip_mask.tif" if key == "qa" else f"{key}.tif")
            files = sorted((self.out / key).glob("*.tif"))
            self.assertEqual(len(files), 16)
            stats = compare_rasters(single, files)
            if key != "qa":
                self.assertEqual(stats["valid"], r["products"][key]["after"])
        outside = next(s for s in r["sheets"] if s["area"] == "outside")
        with rasterio.open(self.out / "dem" / outside["file"]) as ds:
            self.assertFalse(ds.read_masks(1).any())

    def test_batch_rejects_overlap_misalignment_and_output_within_inputs(self):
        root = self.root / "pieces"
        root.mkdir()
        self.write_raster(root / "a.tif", self.z)
        with self.assertRaisesRegex(ValueError, "入力フォルダ"):
            self.run_clip(dem=root, out=root / "bad", municipalities=["01101"])
        for origin, error in ((0, "重複"), (3, "重複"), (8.25, "格子")):
            with self.subTest(origin=origin):
                self.write_raster(root / "b.tif", self.z, origin)
                with self.assertRaisesRegex(ValueError, error):
                    self.run_clip(dem=root, municipalities=["01101"])
                self.assertFalse(self.out.exists())

    def test_batch_accepts_empty_sheets_but_not_a_wholly_empty_selection(self):
        root = self.root / "pieces"
        root.mkdir()
        self.write_raster(root / "a.tif", np.full_like(self.z, -9999))
        self.write_raster(root / "b.tif", self.z, 8)
        with self.assertRaisesRegex(ValueError, "有効な標高"):
            self.run_clip(dem=root, municipalities=["01101"])
        self.assertFalse(self.out.exists())
        self.assertFalse(list(self.root.glob(".clip-*")))

    def test_prefecture_combines_all_its_areas(self):
        r = self.run_clip(prefectures=["01"])
        self.assertEqual(r["n03"]["selected_codes"], ["01101", "01102"])
        mask = np.zeros((4, 8), dtype=bool)
        mask[:, :5] = True
        mask[2, 1] = False
        mask[0, 7] = True
        self.assert_mask(mask)
        self.assertEqual(r["products"]["dem"]["removed"], 12)

    def test_municipalities_crossing_prefectures_union_and_dsm_only(self):
        r = self.run_clip(dem=None, dsm=self.dsm, municipalities=["01102,02101", "01102"])
        self.assertEqual(r["n03"]["municipalities"], ["01102", "02101"])
        mask = np.zeros((4, 8), dtype=bool)
        mask[:, 3:7] = True
        self.assert_mask(mask)
        self.assertFalse((self.out / "dem").exists())

    def test_zip_reprojects_geographic_n03_without_extracting(self):
        to_geo = Transformer.from_crs(6677, 6668, always_xy=True)
        geographic = [(c, transform(to_geo.transform, p)) for c, p in self.areas]
        shape_path = self.root / "N03-test.shp"
        self.write_vector(shape_path, geographic, driver="ESRI Shapefile", crs="EPSG:6668")
        archive = self.root / "N03.zip"
        with ZipFile(archive, "w") as z:
            for member in self.root.glob("N03-test.*"):
                z.write(member, "N03/" + member.name)
            z.writestr("N03/other.geojson", "{}")
        result = self.run_clip(n03=archive, municipalities=["01102"])
        self.assertEqual(result["n03"]["source_crs"], "EPSG:6668")
        mask = np.zeros((4, 8), dtype=bool)
        mask[:, 3:5] = True
        self.assert_mask(mask)
        self.assertFalse((self.root / "N03").exists())

    def test_ambiguous_zip_rejected(self):
        archive = self.root / "several.zip"
        with ZipFile(archive, "w") as z:
            for name in ("first.shp", "second.shp"):
                z.writestr(name, "")
        with self.assertRaisesRegex(ValueError, "ZIP"):
            self.run_clip(n03=archive, prefectures=["01"])
        self.assertFalse(self.out.exists())

    def test_invalid_codes_or_empty_selection_leave_no_output(self):
        for options in [
            {},
            {"prefectures": ["1"]},
            {"prefectures": ["00"]},
            {"prefectures": ["48"]},
            {"municipalities": ["1101"]},
            {"municipalities": ["１１３６２"]},
            {"municipalities": ["01101,"]},
            {"municipalities": ["01101,01199"]},
            {"prefectures": ["02"], "municipalities": ["01101"]},
            {"prefectures": ["01,47"]},
            {"municipalities": ["03101"]},
        ]:
            with self.subTest(options=options), self.assertRaises(ValueError):
                self.run_clip(**options)
            self.assertFalse(self.out.exists())

    def test_no_surface_or_mismatched_grid_fails(self):
        with self.assertRaisesRegex(ValueError, "--dem"):
            self.run_clip(dem=None, prefectures=["01"])
        self.write_raster(self.dsm, self.surface, origin=0.5)
        with self.assertRaisesRegex(ValueError, "格子"):
            self.run_clip(dsm=self.dsm, prefectures=["01"])
        self.assertFalse(self.out.exists())

    def test_unsupported_grid_fails_before_output(self):
        with rasterio.open(self.dem) as ds:
            profile = ds.profile
        for change, expected in [
            ({"crs": None}, "投影座標系"),
            ({"crs": "EPSG:6668"}, "投影座標系"),
            ({"transform": from_origin(0, 4, 1, -1)}, "北が上"),
            ({"nodata": None}, "NoData"),
            ({"dtype": "int16"}, "Float32"),
            ({"count": 2}, "単バンド"),
        ]:
            with self.subTest(change=change):
                with rasterio.open(self.dem, "w", **(profile | change)) as ds:
                    ds.write(self.z, 1)
                with self.assertRaisesRegex(ValueError, expected):
                    self.run_clip(prefectures=["01"])
                self.assertFalse(self.out.exists())

    def test_different_nodata_values_and_empty_single_product(self):
        with rasterio.open(self.dem, "r+") as ds:
            ds.nodata = np.nan
            ds.write(np.full_like(self.z, np.nan), 1)
        r = self.run_clip(dsm=self.dsm, municipalities=["01102"])
        self.assertEqual(r["products"]["dem"]["after"], 0)
        self.assertEqual(r["products"]["dsm"]["after"], 8)
        with rasterio.open(self.out / "dem/dem.tif") as ds:
            self.assertTrue(np.isnan(ds.nodata))
            self.assertTrue(np.isnan(ds.read(1)).all())
        with rasterio.open(self.out / "dsm/dsm.tif") as ds:
            self.assertEqual(ds.nodata, -9999)
            np.testing.assert_array_equal(ds.read(1)[:, 3:5], self.surface[:, 3:5])

    def test_all_nodata_cannot_be_published(self):
        self.write_raster(self.dem, np.full_like(self.z, -9999))
        with self.assertRaisesRegex(ValueError, "有効な標高"):
            self.run_clip(municipalities=["01101"])
        self.assertFalse(self.out.exists())
        self.assertEqual(list(self.root.glob(".clip-*")), [])

    def test_failure_before_publish_leaves_no_partial_output(self):
        with (
            patch("pointcloud2dem.clip._verify", side_effect=ValueError("verification")),
            self.assertRaisesRegex(ValueError, "verification"),
        ):
            self.run_clip(municipalities=["01101"])
        self.assertFalse(self.out.exists())
        self.assertEqual(list(self.root.glob(".clip-*")), [])

    def test_geojson_cli_preserves_data_and_copies_style(self):
        path = self.root / "admin.geojson"
        to_geo = Transformer.from_crs(6677, 6668, always_xy=True)
        self.write_vector(
            path,
            [(c, transform(to_geo.transform, p)) for c, p in self.areas],
            driver="GeoJSON",
            crs="EPSG:6668",
        )
        self.dem.with_suffix(".qml").write_text("<qgis/>", encoding="utf-8")
        cmd = [
            sys.executable,
            "-m",
            "pointcloud2dem.clip",
            "--dem",
            str(self.dem),
            "--n03",
            str(path),
            "--prefecture",
            "01",
            "--municipality",
            "01102",
            "--municipality",
            "01101",
            "-o",
            str(self.out),
        ]
        r = subprocess.run(cmd, capture_output=True, check=True)
        self.assertEqual(json.loads(r.stdout)["n03"]["selected_codes"], ["01101", "01102"])
        self.assertEqual((self.out / "dem/dem.qml").read_text(encoding="utf-8"), "<qgis/>")
        self.assertFalse((self.out / "dsm").exists())
        with rasterio.open(self.out / "dem/dem.tif") as result:
            z = result.read(1)
            self.assertEqual(z[1, 0], 0)
            self.assertEqual(z[0, 1], -7)
            self.assertEqual(z[0, 0], -9999)
            self.assertEqual(z[2, 1], -9999)

    def test_multi_layer_package_requires_named_layer(self):
        with fiona.open(
            self.n03,
            "w",
            driver="GPKG",
            crs="EPSG:6677",
            layer="other",
            schema={"geometry": "Polygon", "properties": {"N03_007": "str:5"}},
        ) as data:
            data.write({"geometry": mapping(box(3, 2, 6, 4)), "properties": {"N03_007": "01102"}})
        with self.assertRaisesRegex(ValueError, "--layer"):
            self.run_clip(municipalities=["01102"])
        r = self.run_clip(layer="other", municipalities=["01102"])
        self.assertEqual(r["inside_cells"], 6)
        self.assertEqual(r["n03"]["layer"], "other")

    def test_windowed_mask_matches_whole_grid_across_sloped_boundary(self):
        poly = Polygon([(0, 0), (8, 3.8), (2, 4.1), (0, 1.1)])
        src = self.root / "sloped.gpkg"
        self.write_vector(src, [("01101", poly)])
        expected = geometry_mask(
            [poly], out_shape=(4, 8), transform=from_origin(0, 4, 1, 1), invert=True
        )
        with patch("pointcloud2dem.clip.TILE", 2):
            self.run_clip(n03=src, municipalities=["01101"])
        self.assert_mask(expected)

    def test_blank_n03_codes_are_counted_and_excluded(self):
        path = self.root / "incomplete.gpkg"
        self.write_vector(path, [(None, box(0, 0, 3, 4)), self.areas[2]])
        report = self.run_clip(n03=path, prefectures=["01"])
        self.assertEqual(report["n03"]["skipped_uncoded_features"], 1)
        self.assertEqual(report["inside_cells"], 8)

    def test_missing_n03_field(self):
        without_code = self.root / "no-code.geojson"
        with fiona.open(
            without_code,
            "w",
            driver="GeoJSON",
            crs="EPSG:6668",
            schema={"geometry": "Polygon", "properties": {"name": "str"}},
        ) as data:
            data.write({"geometry": mapping(box(139, 35, 140, 36)), "properties": {"name": "test"}})
        with self.assertRaisesRegex(ValueError, "N03_007"):
            self.run_clip(n03=without_code, prefectures=["01"])
        self.assertFalse(self.out.exists())
