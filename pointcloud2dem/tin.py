"""GMT triangulate と GDAL の格子整列。単独区画と実データ検証で共用する。"""

import os
import subprocess
from decimal import Decimal

import numpy as np
import rasterio
from rasterio.windows import Window

from .cloud import CHUNK
from .partition import NODATA


def command(args, work, *, stdout=None, verbose=True):
    if verbose:
        print(" ".join(args), flush=True)
    env = os.environ.copy()
    env["GMT_USERDIR"] = str(work.resolve())
    env["GMT_DATA_SERVER_LIMIT"] = "0"
    log = work / f"{args[0]}.log"
    with log.open("wb") as stream:
        result = subprocess.run(
            args,
            env=env,
            cwd=work,
            stdout=stdout if stdout is not None else stream,
            stderr=stream,
            check=False,
        )
    if result.returncode:
        raise RuntimeError(log.read_text(encoding="utf-8", errors="replace")[-2000:])


def commands(files, region, step, crs, *, indices=False, binary=False):
    xmin, xmax, ymin, ymax = region
    return [
        [
            "gmt",
            "triangulate",
            *files,
            "-bi3d" if binary else "-i1,2,3",
            "-Gground.grd",
            f"-I{step}",
            f"-R{xmin}/{xmax}/{ymin}/{ymax}",
            "-E-9999",
            "-V",
            *(["-N", "-bo3I"] if indices else []),
        ],
        [
            "gdal_translate",
            "-of",
            "VRT",
            "-a_srs",
            crs,
            "-a_nodata",
            "-9999",
            "ground.grd",
            "ground.vrt",
        ],
        ["gdalbuildvrt", "mosaic.vrt", "ground.vrt"],
        [
            "gdalwarp",
            "-t_srs",
            crs,
            "-tr",
            str(step),
            str(step),
            "-tap",
            "-r",
            "bilinear",
            "-srcnodata",
            "-9999",
            "-dstnodata",
            "-9999",
            "-co",
            "BIGTIFF=YES",
            "-co",
            "TILED=YES",
            "-co",
            "COMPRESS=DEFLATE",
            "-co",
            "PREDICTOR=2",
            "-co",
            "ZLEVEL=9",
            "mosaic.vrt",
            "dem_gmt.tif",
        ],
    ]


def _non_collinear(paths):
    """Three distinct noncollinear ground records are necessary for a TIN."""
    first = axis = None
    for path in paths:
        with path.open("rb") as src:
            while (raw := np.fromfile(src, dtype=np.float64, count=3 * CHUNK)).size:
                xy = raw.reshape(-1, 3)[:, :2]
                if first is None:
                    first = xy[0].copy()
                dx, dy = (xy - first).T
                if axis is None:
                    different = (dx != 0) | (dy != 0)
                    if not different.any():
                        continue
                    i = different.argmax()
                    axis = dx[i], dy[i]
                if np.any(axis[0] * dy != axis[1] * dx):
                    return True
    return False


def interpolate(tile, paths, folder):
    height, width = tile.shape
    if not _non_collinear(paths):
        return (
            np.full(tile.shape, np.nan, dtype="float32"),
            np.full((height + 1, width + 1), NODATA, dtype="float32"),
            [],
        )
    folder.mkdir()
    bounds = [
        format(Decimal(str(tile.step)) * i, "f")
        for i in (tile.west, tile.east, tile.south, tile.north)
    ]
    inputs = [os.path.relpath(p, folder) for p in paths if p.stat().st_size]
    steps = commands(inputs, bounds, tile.step, tile.crs, binary=True)
    for args in steps:
        command(args, folder, verbose=False)
    with rasterio.open(folder / "ground.vrt") as grid:
        nodes = grid.read(1)
        if (
            nodes.shape != (height + 1, width + 1)
            or grid.nodata != NODATA
            or not np.isfinite(nodes).all()
        ):
            raise ValueError("GMT の格子点の数または標高が不正です。")
    # GDAL -tap can add a one-cell rim. Read only the assigned half-open footprint.
    with rasterio.open(folder / "dem_gmt.tif") as src:
        x, y = (~src.transform) * (tile.transform.c, tile.transform.f)
        window = Window(round(x), round(y), width, height)
        if (
            not src.window_transform(window).almost_equals(tile.transform, precision=1e-8)
            or src.crs != rasterio.crs.CRS.from_user_input(tile.crs)
            or src.nodata != NODATA
        ):
            raise ValueError("整列後の DEM の格子が担当区画と一致しません。")
        z = src.read(1, masked=True, window=window).filled(np.nan)
        if z.shape != tile.shape:
            raise ValueError("担当区画の一部しか補間できませんでした。")
    return z, nodes, steps
