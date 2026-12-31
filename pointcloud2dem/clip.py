"""N03 の都道府県・市区町村で、格子を変えずに DEM・DSM を切り出す。"""

import argparse
import json
import shutil
import tempfile
from contextlib import ExitStack
from pathlib import Path
from zipfile import BadZipFile

import fiona
import numpy as np
import rasterio
from rasterio.features import geometry_mask
from rasterio.windows import Window
from shapely import prepare
from shapely.geometry import box

from .n03 import select_boundary

TILE = 1024


def _windows(grid):
    for row in range(0, grid.height, TILE):
        for col in range(0, grid.width, TILE):
            yield Window(col, row, min(TILE, grid.width - col), min(TILE, grid.height - row))


def _inside(boundary, grid, window):
    frame = box(*grid.window_bounds(window))
    size = (int(window.height), int(window.width))
    if boundary.covers(frame):
        return np.ones(size, dtype=bool)
    if not boundary.intersects(frame):
        return np.zeros(size, dtype=bool)
    return geometry_mask(
        [boundary],
        out_shape=size,
        transform=grid.window_transform(window),
        all_touched=False,
        invert=True,
    )


def _check_grid(src, grid):
    if src.count != 1 or src.dtypes[0] != "float32" or src.nodata is None:
        raise ValueError("NoData を持つ単バンドの Float32 標高ラスタを指定してください。")
    if not src.crs or not src.crs.is_projected or src.crs.linear_units_factor[1] != 1:
        raise ValueError("メートル単位の投影座標系が必要です。")
    if not src.transform.is_rectilinear or src.transform.a <= 0 or src.transform.e >= 0:
        raise ValueError("北が上の格子を指定してください。")
    if (src.transform, src.shape, src.crs) != (grid.transform, grid.shape, grid.crs):
        raise ValueError("DEM と DSM の格子または座標系が一致しません。")
    if src.scales != (1.0,) or src.offsets != (0.0,):
        raise ValueError("実標高に変換済みのラスタが必要です。")


def _open_output(stack, folder, product, grid):
    is_mask = product == "qa"
    folder.mkdir(parents=True, exist_ok=True)
    dst = folder / ("clip_mask.tif" if is_mask else f"{product}.tif")
    ds = stack.enter_context(
        rasterio.open(
            dst,
            "w",
            driver="COG",
            count=1,
            width=grid.width,
            height=grid.height,
            crs=grid.crs,
            transform=grid.transform,
            dtype="uint8" if is_mask else "float32",
            nodata=255 if is_mask else grid.nodata,
            compress="DEFLATE",
            blocksize=512,
            bigtiff="IF_SAFER",
            predictor="YES",
            overview_resampling="NEAREST" if is_mask else "AVERAGE",
        )
    )
    if not is_mask:
        ds.update_tags(**grid.tags())
        if grid.units[0]:
            ds.set_band_unit(1, grid.units[0])
        if grid.descriptions[0]:
            ds.set_band_description(1, grid.descriptions[0])
        style = Path(grid.name).with_suffix(".qml")
        if style.is_file():
            shutil.copyfile(style, dst.with_suffix(".qml"))
    ds.update_tags(CLIP_SOURCE="MLIT N03", CLIP_RULE="pixel center")
    return ds


def _write_surfaces(sources, grid, boundary, folder):
    totals = {
        key: {"source": Path(src.name).name, "before": 0, "after": 0}
        for key, src in sources.items()
    }
    inside_count = 0
    prepare(boundary)
    with ExitStack() as stack:
        mask = _open_output(stack, folder / "qa", "qa", grid)
        out = {key: _open_output(stack, folder / key, key, src) for key, src in sources.items()}
        for window in _windows(grid):
            inside = _inside(boundary, grid, window)
            inside_count += int(np.count_nonzero(inside))
            mask.write(inside.astype("uint8"), 1, window=window)
            for key, src in sources.items():
                band = src.read(1, window=window, masked=True)
                valid = ~np.ma.getmaskarray(band)
                totals[key]["before"] += int(np.count_nonzero(valid))
                keep = inside & valid
                totals[key]["after"] += int(np.count_nonzero(keep))
                band.data[~keep] = src.nodata
                out[key].write(band.data, 1, window=window)
    if not inside_count or not any(item["after"] for item in totals.values()):
        raise ValueError("指定区域に有効な標高セルがありません。")
    for counts in totals.values():
        counts["removed"] = counts["before"] - counts["after"]
    return inside_count, totals


def _verify(sources, grid, folder):
    # COG を閉じてから原本と再照合する。比較するのはフル解像度のセル。
    with ExitStack() as stack:
        mask = stack.enter_context(rasterio.open(folder / "qa/clip_mask.tif"))
        outputs = {
            key: stack.enter_context(rasterio.open(folder / key / f"{key}.tif")) for key in sources
        }
        for ds in [mask, *outputs.values()]:
            if (ds.transform, ds.shape, ds.crs) != (grid.transform, grid.shape, grid.crs):
                raise ValueError(f"出力格子が変化しました: {ds.name}")
        for window in _windows(grid):
            inside = mask.read(1, window=window) == 1
            for key, src in sources.items():
                before = src.read(1, masked=True, window=window)
                after = outputs[key].read(1, masked=True, window=window)
                keep = inside & ~np.ma.getmaskarray(before)
                if not np.array_equal(~np.ma.getmaskarray(after), keep):
                    raise ValueError(f"出力の有効セルが一致しません: {key}")
                if not np.array_equal(before.data[keep], after.data[keep], equal_nan=True):
                    raise ValueError(f"区域内の標高が変化しました: {key}")


def clip(*, n03, out, dem=None, dsm=None, prefectures=(), municipalities=(), layer=None):
    """指定済みの成果を同一のマスクで切り出し、検証後に新規フォルダとして確定する。"""
    dst = Path(out).resolve()
    if dst.exists():
        raise FileExistsError(f"新しい出力先を指定してください: {dst}")
    with ExitStack() as stack:
        sources = {
            key: stack.enter_context(rasterio.open(path))
            for key, path in (("dem", dem), ("dsm", dsm))
            if path is not None
        }
        if not sources:
            raise ValueError("--dem または --dsm が必要です。")
        grid = next(iter(sources.values()))
        for src in sources.values():
            _check_grid(src, grid)
        boundary, selected = select_boundary(
            n03,
            grid.crs,
            grid.bounds,
            prefectures=prefectures,
            municipalities=municipalities,
            layer=layer,
        )
        dst.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=dst.parent, prefix=".clip-") as tmp:
            stage = Path(tmp) / "result"
            inside, totals = _write_surfaces(sources, grid, boundary, stage)
            _verify(sources, grid, stage)
            report = {
                "n03": selected,
                "grid": {
                    "crs": grid.crs.to_string(),
                    "width": grid.width,
                    "height": grid.height,
                    "transform": list(grid.transform)[:6],
                },
                "rule": "pixel center",
                "inside_cells": inside,
                "products": totals,
            }
            (stage / "qa/clip_summary.json").write_text(
                json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n",
                encoding="utf-8",
            )
            if dst.exists():
                raise FileExistsError(dst)
            stage.rename(dst)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dem", type=Path, help="未クリップの DEM GeoTIFF")
    parser.add_argument("--dsm", type=Path, help="未クリップの DSM GeoTIFF")
    parser.add_argument(
        "--n03", type=Path, required=True, help="N03 の ZIP・SHP・GeoJSON・GeoPackage"
    )
    parser.add_argument("--layer", help="N03 のレイヤ名（複数レイヤの GeoPackage では必須）")
    parser.add_argument(
        "--prefecture",
        dest="prefectures",
        action="append",
        default=[],
        help="都道府県コード2桁。カンマ区切り、反復指定可",
    )
    parser.add_argument(
        "--municipality",
        dest="municipalities",
        action="append",
        default=[],
        help="N03_007 の5桁のコード。カンマ区切り、反復指定可",
    )
    parser.add_argument("-o", "--out", type=Path, required=True, help="新しい出力ディレクトリ")
    try:
        report = clip(**vars(parser.parse_args()))
    except (
        ValueError,
        OSError,
        BadZipFile,
        rasterio.errors.RasterioError,
        fiona.errors.FionaError,
    ) as error:
        parser.error(str(error))
    print(json.dumps(report, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
