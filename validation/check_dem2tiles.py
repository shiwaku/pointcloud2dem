"""dem2tiles 既定出力と元の標高 COG を読み取り専用で照合する（埼玉・東京 0.5 m 用）。"""

import argparse
import json
import math
import sqlite3
import warnings
from contextlib import closing
from pathlib import Path

import numpy as np
import rasterio
from rasterio.errors import NotGeoreferencedWarning
from rasterio.transform import from_bounds
from rasterio.warp import Resampling, reproject, transform, transform_bounds

# 512 px の z17 と 256 px の z18 は同じ位置に画素中心を持つ。
FORMATS = {"mapbox": (512, 17), "terrarium": (512, 17), "gsidem": (256, 18)}
HALF_WORLD = math.pi * 6378137


def decode(bands, kind):
    rgb = bands[0].astype("int32") * 65536 + bands[1].astype("int32") * 256 + bands[2]
    missing = bands[3] == 0 if len(bands) == 4 else np.zeros(rgb.shape, bool)
    if kind == "gsidem":
        missing |= rgb == 2**23
        height = np.where(rgb > 2**23, rgb - 2**24, rgb) * 0.01
    elif kind == "mapbox":
        height = rgb * 0.1 - 10000
    elif kind == "terrarium":
        height = rgb / 256 - 32768
    else:
        raise ValueError(f"想定外の標高形式: {kind}")
    height[missing] = np.nan
    return height


def read_tile(path, kind):
    size, _ = FORMATS[kind]
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", NotGeoreferencedWarning)
        with rasterio.open(path) as image:
            if (
                image.shape != (size, size)
                or image.count not in (3, 4)
                or image.driver != ("PNG" if kind == "gsidem" else "WEBP")
                or image.dtypes[0] != "uint8"
            ):
                raise ValueError(f"タイルの寸法または形式が異なります: {path}")
            return decode(image.read(), kind)


def inventory(folder, kind):
    ext = "png" if kind == "gsidem" else "webp"
    tiles = {}
    for p in (folder / kind).glob(f"*/*/*.{ext}"):
        z, x, y = map(int, p.relative_to(folder / kind).with_suffix("").parts)
        if not (5 <= z <= FORMATS[kind][1] and 0 <= x < 2**z and 0 <= y < 2**z):
            raise ValueError(f"XYZ の範囲外: {p}")
        tiles[z, x, y] = p
    # 小範囲の RGB は低ズームで全画素が欠測となり、空タイルが省略される。
    # 最初の出力ズームは集計に残し、途中の抜けと最高ズームの欠落は拒否する。
    levels = {z for z, _, _ in tiles}
    first = 5 if kind == "gsidem" else min(levels, default=5)
    if levels != set(range(first, FORMATS[kind][1] + 1)):
        raise ValueError(f"空またはズームが欠けた出力: {folder / kind}")
    if kind != "gsidem":
        uri = (folder / f"{kind}.mbtiles").resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as db:
            if dict(db.execute("SELECT name, value FROM metadata")).get("format") != ext:
                raise ValueError(f"MBTiles の形式が異なります: {kind}")
            remaining = set(tiles)
            for z, x, row, blob in db.execute(
                "SELECT zoom_level, tile_column, tile_row, tile_data FROM tiles"
            ):
                key = z, x, 2**z - 1 - row
                if key not in remaining or tiles[key].read_bytes() != blob:
                    raise ValueError(f"XYZ と MBTiles が不一致: {kind} {key}")
                remaining.remove(key)
            if remaining:
                raise ValueError(f"MBTiles に未収録の XYZ があります: {kind}")
    return tiles


def samples(source):
    # 64 セルおきの格子。再投影で元のセル中心とタイルの画素中心は一般にずれる。
    with rasterio.open(source) as src:
        rows, cols = np.mgrid[32 : src.height : 64, 32 : src.width : 64].reshape(2, -1)
        z = src.read(1, masked=True)[rows, cols].filled(np.nan)
        x, y = src.transform * (cols + 0.5, rows + 0.5)
        east, north = transform(src.crs, "EPSG:3857", x, y)
    pixels = 512 * 2**17
    px = np.floor((np.array(east) + HALF_WORLD) * pixels / (2 * HALF_WORLD)).astype(int)
    py = np.floor((HALF_WORLD - np.array(north)) * pixels / (2 * HALF_WORLD)).astype(int)
    return z, px, py


def sources(source, folder):
    inputs = (folder / "input_files.txt").read_text(encoding="utf-8").splitlines()
    if source.is_dir():
        paths = sorted(
            p for p in source.rglob("*") if p.suffix.lower() in {".tif", ".tiff"} and p.is_file()
        )
        expected = ["/input/" + p.relative_to(source).as_posix() for p in paths]
        if not paths or sorted(inputs) != sorted(expected):
            raise ValueError("dem2tiles の入力一覧と照合するフォルダの内容が一致しません。")
        return paths
    if len(inputs) != 1 or Path(inputs[0]).name != source.name:
        raise ValueError("dem2tiles の単一入力と照合する COG の名前が一致しません。")
    return [source]


def gsi_grid(files, x, y):
    """z17 の 512 px と同じ範囲の z18 の数値 PNG を XYZ 順で読む。"""
    values = np.full((512, 512), np.nan)
    for row in (0, 1):
        for col in (0, 1):
            path = files.get((18, 2 * x + col, 2 * y + row))
            if path:
                i, j = row * 256, col * 256
                values[i : i + 256, j : j + 256] = read_tile(path, "gsidem")
    return values


def check_highest(folder, files):
    """z17 に再投影して RGB の符号化誤差を検査し、別経路の地理院形式との差も数える。"""
    step = 2 * HALF_WORLD / 2**17
    maxima = {"mapbox": 0.0, "terrarium": 0.0}
    count = 0
    common = rgb_only = gsi_only = over_10cm = 0
    max_delta = 0.0
    with rasterio.open(folder / "merged.tif") as src:
        west, south, east, north = transform_bounds(src.crs, "EPSG:3857", *src.bounds)
        xs = range(math.floor((west + HALF_WORLD) / step), math.ceil((east + HALF_WORLD) / step))
        ys = range(math.floor((HALF_WORLD - north) / step), math.ceil((HALF_WORLD - south) / step))
        # 出力一覧から抜けたタイルも検査するため、元の矩形に重なる全位置を含める。
        keys = {(x, y) for x in xs for y in ys}
        keys.update((x, y) for z, x, y in files["mapbox"] if z == 17)
        keys.update((x // 2, y // 2) for z, x, y in files["gsidem"] if z == 18)
        for x, y in sorted(keys):
            key = 17, x, y
            left, top = x * step - HALF_WORLD, HALF_WORLD - y * step
            target = from_bounds(left, top - step, left + step, top, 512, 512)
            grid = np.empty((512, 512), dtype="float32")
            reproject(
                rasterio.band(src, 1),
                grid,
                dst_transform=target,
                dst_crs="EPSG:3857",
                dst_nodata=src.nodata,
                resampling=Resampling.bilinear,
            )
            valid = grid != src.nodata
            count += int(valid.sum())
            gsi = gsi_grid(files["gsidem"], x, y)
            present = np.isfinite(gsi)
            gsi_only += int((present & ~valid).sum())
            if not valid.any() and key not in files["mapbox"]:
                continue
            if key not in files["mapbox"]:
                raise ValueError(f"有効な標高のある RGB タイルが不足: {key}")
            for kind, limit in (("mapbox", 0.05), ("terrarium", 1 / 256)):
                values = read_tile(files[kind][key], kind)
                if not np.array_equal(valid, np.isfinite(values)):
                    raise ValueError(f"再投影後の欠測位置と不一致: {kind} {key}")
                delta = float(np.abs(grid[valid] - values[valid]).max(initial=0))
                if delta > limit + 1e-9:
                    raise ValueError(f"再投影後の標高と不一致: {kind} {key} {delta} m")
                maxima[kind] = max(maxima[kind], delta)
                if kind == "terrarium":
                    both = valid & present
                    diff = np.abs(values[both] - gsi[both])
                    common += int(both.sum())
                    rgb_only += int((valid & ~present).sum())
                    over_10cm += int((diff > 0.1 + 1e-9).sum())
                    max_delta = max(max_delta, float(diff.max(initial=0)))
    return {
        "rgb_z17": {"valid": count, "max_abs_m": {k: round(v, 10) for k, v in maxima.items()}},
        "terrarium_vs_gsidem": {
            "common": common,
            "rgb_only": rgb_only,
            "gsi_only": gsi_only,
            "over_10cm": over_10cm,
            "max_abs_m": round(max_delta, 8),
        },
    }


def check(source, folder):
    paths = sources(source, folder)
    columns = zip(*(samples(p) for p in paths), strict=True)
    original, px, py = (np.concatenate(items) for items in columns)
    files = {kind: inventory(folder, kind) for kind in FORMATS}
    if files["mapbox"].keys() != files["terrarium"].keys():
        raise ValueError("RGB 系の XYZ が一致しません。")
    decoded = {kind: np.full(original.shape, np.nan) for kind in FORMATS}
    max_rgb_difference = 0.0
    for kinds in (("mapbox", "terrarium"), ("gsidem",)):
        for key in files[kinds[0]]:
            z, x, y = key
            values = []
            for kind in kinds:
                tile = read_tile(files[kind][key], kind)
                size, zoom = FORMATS[kind]
                if z == zoom:
                    at = (px // size == x) & (py // size == y)
                    decoded[kind][at] = tile[py[at] % size, px[at] % size]
                values.append(tile)
            if len(values) == 2:
                a, b = values
                valid = np.isfinite(a)
                if not valid.any() or not np.array_equal(valid, np.isfinite(b)):
                    raise ValueError(f"RGB 系の有効範囲が空または不一致: {key}")
                diff = float(np.abs(a[valid] - b[valid]).max())
                if diff > 0.1 + 1e-9:
                    raise ValueError(f"RGB 系の復号標高が 0.1 m を超えて異なります: {key}")
                max_rgb_difference = max(max_rgb_difference, diff)
    result = {}
    for kind, values in decoded.items():
        valid, found = np.isfinite(original), np.isfinite(values)
        both = valid & found
        if not both.any():
            raise ValueError(f"標高を照合できません: {kind}")
        delta = np.abs(original[both] - values[both])
        result[kind] = {
            "tiles": len(files[kind]),
            "min_zoom": min(z for z, _, _ in files[kind]),
            "common": int(both.sum()),
            "source_only": int((valid & ~found).sum()),
            "tile_only": int((~valid & found).sum()),
            "median_abs_m": round(float(np.median(delta)), 4),
            "p95_abs_m": round(float(np.percentile(delta, 95)), 4),
            "max_abs_m": round(float(delta.max()), 4),
        }
    return {
        "inputs": len(paths),
        "samples": len(original),
        "max_rgb_difference_m": round(max_rgb_difference, 6),
        **check_highest(folder, files),
        "formats": result,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="入力した DEM または DSM の COG またはフォルダ")
    parser.add_argument("folder", type=Path, help="対応する dem2tiles 出力ディレクトリ")
    args = parser.parse_args()
    print(json.dumps(check(args.source, args.folder), indent=2, allow_nan=False))
