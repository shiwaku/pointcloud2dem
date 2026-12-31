"""後続ツールを起動せず、検証用の復号・格納位置の判定を試す。"""

import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import numpy as np
import rasterio
from rasterio.transform import from_bounds

from validation.check_dem2tiles import HALF_WORLD, check, check_highest, decode, inventory, sources


class TileCheckTests(unittest.TestCase):
    def test_fine_zoom_coverage_and_gsi_quadrants(self):
        with tempfile.TemporaryDirectory() as td:
            folder = Path(td)
            side = HALF_WORLD / 2**16
            z = np.full((512, 512), 1, dtype="float32")
            z[:256, :256] = -9999
            z[256:, :256] = 2
            with rasterio.open(
                folder / "merged.tif",
                "w",
                driver="GTiff",
                width=512,
                height=512,
                dtype=z.dtype,
                count=1,
                nodata=-9999,
                crs="EPSG:3857",
                transform=from_bounds(0, -side, side, 0, 512, 512),
            ) as dst:
                dst.write(z, 1)
            files = {"mapbox": {}, "terrarium": {}, "gsidem": {}}
            with self.assertRaisesRegex(ValueError, "タイルが不足"):
                check_highest(folder, files)

            key = (17, 65536, 65536)
            files["mapbox"][key] = files["terrarium"][key] = "rgb"
            files["gsidem"] = {
                (18, 131072, 131072): "nw",
                (18, 131073, 131072): "ne",
                (18, 131072, 131073): "sw",
            }
            z[z == -9999] = np.nan
            values = {"rgb": z, "nw": 1.0, "ne": 1.0, "sw": 2.5}
            with patch("validation.check_dem2tiles.read_tile", side_effect=lambda p, _: values[p]):
                report = check_highest(folder, files)
            self.assertEqual(report["rgb_z17"]["valid"], 3 * 256**2)
            self.assertEqual(
                report["terrarium_vs_gsidem"],
                {
                    "common": 2 * 256**2,
                    "rgb_only": 256**2,
                    "gsi_only": 256**2,
                    "over_10cm": 256**2,
                    "max_abs_m": 0.5,
                },
            )

    def test_input_folders_must_match_including_subfolders(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = root / "dem"
            (src / "south").mkdir(parents=True)
            files = [src / "a.tif", src / "south/a.TIFF"]
            for p in [*files, src / "dem.qml"]:
                p.touch()
            (root / "input_files.txt").write_text(
                "/input/a.tif\n/input/south/a.TIFF\n", encoding="utf-8"
            )
            self.assertEqual(sources(src, root), files)
            (src / "unrelated.tif").touch()
            with self.assertRaisesRegex(ValueError, "入力一覧"):
                sources(src, root)

    def test_negative_zero_positive_and_nodata(self):
        pixels = {
            "mapbox": [(1, 134, 60), (1, 134, 160), (1, 139, 85), (1, 134, 160)],
            "terrarium": [(127, 246, 0), (128, 0, 0), (128, 120, 128), (128, 0, 0)],
            "gsidem": [(255, 252, 24), (0, 0, 0), (0, 47, 18), (128, 0, 0)],
        }
        for kind, colors in pixels.items():
            with self.subTest(kind=kind):
                data = np.array(colors, dtype="uint8").T
                if kind != "gsidem":
                    data = np.vstack([data, np.array([255, 255, 255, 0], dtype="uint8")])
                np.testing.assert_allclose(decode(data, kind), [-10, 0, 120.5, np.nan])

    def test_tms_y_and_payload_must_match_xyz(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            path = root / "mapbox.mbtiles"
            with closing(sqlite3.connect(path)) as db:
                db.execute("CREATE TABLE metadata(name, value)")
                db.execute("INSERT INTO metadata VALUES ('format', 'webp')")
                db.execute("CREATE TABLE tiles(zoom_level, tile_column, tile_row, tile_data)")
                for z in range(5, 18):
                    xyz = root / f"mapbox/{z}/1/2.webp"
                    xyz.parent.mkdir(parents=True)
                    xyz.write_bytes(bytes([z]))
                    db.execute("INSERT INTO tiles VALUES (?,1,?,?)", (z, 2**z - 3, bytes([z])))
                db.commit()
                self.assertEqual(len(inventory(root, "mapbox")), 13)
                db.execute("UPDATE tiles SET tile_row=2 WHERE zoom_level=5")
                db.commit()
                with self.assertRaisesRegex(ValueError, "不一致"):
                    inventory(root, "mapbox")
                db.execute("UPDATE tiles SET tile_row=29, tile_data=NULL WHERE zoom_level=5")
                db.commit()
                with self.assertRaisesRegex(ValueError, "不一致"):
                    inventory(root, "mapbox")
                db.execute("DELETE FROM tiles WHERE zoom_level=5")
                db.commit()
                (root / "mapbox/5/1/2.webp").unlink()
                self.assertEqual(len(inventory(root, "mapbox")), 12)
                (root / "mapbox/7/1/2.webp").unlink()
                with self.assertRaisesRegex(ValueError, "ズーム"):
                    inventory(root, "mapbox")

    def test_wrong_surface_or_incomplete_set_is_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "input_files.txt").write_text("/input/dsm.tif\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "単一入力"):
                check(root / "dem.tif", root)
            with self.assertRaisesRegex(ValueError, "ズーム"):
                inventory(root, "gsidem")
