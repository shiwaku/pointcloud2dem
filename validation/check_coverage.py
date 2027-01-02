"""一括 DEM を作らず、全地盤点の凸包の内側に残る欠測を調べる。"""

import argparse
import json
import tempfile
from pathlib import Path

import laspy
import numpy as np
import rasterio
import shapely

from pointcloud2dem.catalog import digest
from pointcloud2dem.cloud import CHUNK, Selection, scaled
from pointcloud2dem.grid import Layout
from pointcloud2dem.tin import interpolate


def _vertices(files, selection):
    # Only the extreme points of each chunk can be vertices of the union's hull.
    outlines = []
    for info in files:
        path = Path(info["path"])
        if digest(path) != info["sha256"]:
            raise ValueError(f"点群が作成時と異なります: {path}")
        with laspy.open(path) as src:
            h = src.header
            for block in src.chunk_iterator(CHUNK):
                ground = selection.masks(block)[1]
                if not ground.any():
                    continue
                xy = np.column_stack(
                    [
                        scaled(axis[ground], h.scales[i], h.offsets[i])
                        for i, axis in enumerate((block.X, block.Y))
                    ]
                )
                outlines.append(
                    shapely.get_coordinates(shapely.convex_hull(shapely.multipoints(xy)))
                )
    if not outlines:
        raise ValueError("地盤点がありません。")
    hull = shapely.convex_hull(shapely.multipoints(np.concatenate(outlines)))
    if not hull.area:
        raise ValueError("地盤点が三角網を作れません。")
    return shapely.get_coordinates(hull)[:-1]


def check(folder):
    data = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    if data.get("tool") != "pointcloud2dem" or data.get("status") != "complete":
        raise ValueError("完了した成果を指定してください。")
    cfg = data["config"]
    if "dem" not in cfg["products"]:
        raise ValueError("DEM がありません。")
    files = data["inspection"]["files"]
    layout = Layout(files, cfg["resolution"], cfg["block_size"], cfg["name"], cfg["grid_margin"])
    selection = Selection(tuple(cfg["ground_classes"]), tuple(cfg["exclude_classes"]))
    vertices = _vertices(files, selection)
    suspected = {}
    count = 0
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "hull.bin"
        np.column_stack((vertices, np.zeros(len(vertices)))).tofile(path)
        for key, tile in layout.tiles.items():
            label = layout.label(key)
            output = layout.outputs[key]
            with rasterio.open(folder / f"dem/{label}.tif") as src:
                if (
                    src.crs != rasterio.crs.CRS.from_user_input(output.crs)
                    or src.shape != output.shape
                    or not src.transform.almost_equals(output.transform, precision=1e-8)
                    or src.nodata is None
                ):
                    raise ValueError(f"DEM の格子または欠測値を確認してください: {label}")
                missing = src.read_masks(1) == 0
            count += missing.size
            if not missing.any():
                continue
            # Use the same GMT/GDAL node-to-cell conversion, including the NoData rule.
            with tempfile.TemporaryDirectory(dir=tmp) as work:
                surface, _, _ = interpolate(tile, [path], Path(work) / "gmt")
            inside = layout.pad(key, np.isfinite(surface), False)
            cells = int((missing & inside).sum())
            if cells:
                suspected[label] = cells
    return {
        "hull_vertices": len(vertices),
        "checked_cells": count,
        "excluded_cells": int(np.prod(layout.grid.shape)) - count,
        "missing_inside_hull": sum(suspected.values()),
        "blocks": suspected,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    result = check(parser.parse_args().folder)
    print(json.dumps(result, indent=2, ensure_ascii=False))
    if result["missing_inside_hull"]:
        parser.exit(1, "地盤点の凸包の内側に欠測があります。該当区画を確認してください。\n")
