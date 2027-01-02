"""行政区域で切り出す GeoTIFF をファイル名ではなく格子位置で対応付ける。"""

import hashlib
import re
from pathlib import Path

import rasterio
from affine import Affine
from rasterio.transform import array_bounds
from shapely import STRtree
from shapely.geometry import box


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def boundary_source(path):
    path = Path(path)
    files = [path]
    if path.suffix.lower() == ".shp":
        files = sorted(
            p
            for p in path.parent.iterdir()
            if p.stem.lower() == path.stem.lower()
            and p.suffix.lower() in {".shp", ".shx", ".dbf", ".prj", ".cpg", ".qpj"}
        )
    date = re.search(r"N03-(\d{8})(?:_|\.)", path.name, re.IGNORECASE)
    return {"version": date[1] if date else None, "sha256": {p.name: digest(p) for p in files}}


def check_grid(src, grid):
    if src.count != 1 or src.dtypes[0] != "float32" or src.nodata is None:
        raise ValueError(
            f"NoData を持つ単バンドの Float32 標高ラスタを指定してください: {src.name}"
        )
    if not src.crs or not src.crs.is_projected or src.crs.linear_units_factor[1] != 1:
        raise ValueError(f"メートル単位の投影座標系が必要です: {src.name}")
    if src.transform.b or src.transform.d or src.transform.a <= 0 or src.transform.e >= 0:
        raise ValueError(f"北が上の格子を指定してください: {src.name}")
    if (src.transform, src.shape, src.crs) != (grid.transform, grid.shape, grid.crs):
        raise ValueError(f"DEM と DSM の格子または座標系が一致しません: {src.name}")
    if src.scales != (1.0,) or src.offsets != (0.0,):
        raise ValueError("実標高に変換済みのラスタが必要です。")


def _files(root):
    if not root.is_dir():
        return [root]
    paths = sorted(
        p for p in root.rglob("*") if p.suffix.lower() in {".tif", ".tiff"} and p.is_file()
    )
    if not paths:
        raise ValueError(f"GeoTIFF がありません: {root}")
    return paths


def catalog(roots):
    """Index non-overlapping, aligned sheets without opening all of them at once."""
    sheets = {}
    origin = crs = None
    for product, root in roots.items():
        for path in _files(root):
            with rasterio.open(path) as src:
                check_grid(src, src)
                if origin is None:
                    origin, crs = src.transform, src.crs
                x, y = (~origin) * (src.transform.c, src.transform.f)
                col, row = round(x), round(y)
                if (
                    src.crs != crs
                    or src.res != (origin.a, -origin.e)
                    or abs(x - col) > 1e-7
                    or abs(y - row) > 1e-7
                ):
                    raise ValueError(f"格子の間隔、原点または座標系が異なります: {path}")
                key = (row, col, src.height, src.width)
                item = sheets.setdefault(key, {})
                if product in item:
                    raise ValueError(f"同じ面の図郭が重複しています: {item[product]} / {path}")
                item[product] = path
    if not sheets:
        raise ValueError("--dem または --dsm が必要です。")
    if len(sheets) > 1 and not any(root.is_dir() for root in roots.values()):
        raise ValueError("DEM と DSM の格子が一致しません。")
    keys = sorted(sheets)
    frames = [box(c, r, c + w, r + h) for r, c, h, w in keys]
    index = STRtree(frames)
    for i, rect in enumerate(frames):
        for j in index.query(rect):
            if j > i and rect.intersection(frames[j]).area > 0:
                raise ValueError(
                    f"格子の担当範囲が重複しています: {sheets[keys[i]]} / {sheets[keys[j]]}"
                )
    left = min(c for r, c, h, w in keys)
    top = min(r for r, c, h, w in keys)
    width = max(c + w for r, c, h, w in keys) - left
    height = max(r + h for r, c, h, w in keys) - top
    transform = origin * Affine.translation(left, top)
    grid = {
        "crs": crs.to_string(),
        "width": width,
        "height": height,
        "transform": list(transform)[:6],
    }
    return (
        [(r - top, c - left, h, w, sheets[r, c, h, w]) for r, c, h, w in keys],
        grid,
        crs,
        array_bounds(height, width, transform),
    )
