"""汎用 CLI の一括版と分割版を、格子と各レイヤの値・欠測位置で照合する。"""

import argparse
import json
from contextlib import ExitStack
from pathlib import Path

import numpy as np
import rasterio
from rasterio.windows import Window

from pointcloud2dem.partition import TOLERANCE

LAYERS = {
    "dem": "dem/{}.tif",
    "dsm": "dsm/{}.tif",
    **{
        name: "qa/{}/" + name + ".tif"
        for name in (
            "ground_count",
            "dem_status",
            "dem_above_dsm",
            "dem_without_dsm",
            "dsm_minus_dem",
        )
    },
}


def _read_manifest(folder):
    data = json.loads((folder / "manifest.json").read_text(encoding="utf8"))
    if data.get("tool") != "pointcloud2dem" or data["status"] != "complete":
        raise ValueError(f"処理が完了していません: {folder}")
    if set(data["config"]["products"]) != {"dem", "dsm"}:
        raise ValueError("両面の成果を指定してください。")
    return data


def _grid(src, transform, shape, crs):
    if (
        src.count != 1
        or src.shape != shape
        or not src.transform.almost_equals(transform, precision=1e-8)
        or src.crs != crs
        or src.tags(ns="IMAGE_STRUCTURE").get("LAYOUT") != "COG"
    ):
        raise ValueError(f"成果の格子または形式が異なります: {src.name}")


def _targets(manifest, shape):
    """Derive the expected block addresses from source extents, independently of file names."""
    cfg = manifest["config"]
    width, height = cfg["block_size"]
    margin = cfg["grid_margin"]
    files = manifest["inspection"]["files"]
    left = min(r["extent"][0] for r in files)
    top = max(r["extent"][3] for r in files)
    keys = set()
    for record in files:
        x0, y0, x1, y1 = record["extent"]
        for row in range((top - y1) // height, (top - y0 - 1) // height + 1):
            for col in range((x0 - left) // width, (x1 - left - 1) // width + 1):
                keys.add((row, col))
    targets = {}
    for row, col in sorted(keys):
        label = cfg["name"]
        if len(keys) > 1:
            label += f"_r{row:05}_c{col:05}"
        x = col * width + (margin if col else 0)
        y = row * height + (margin if row else 0)
        right, bottom = (col + 1) * width + margin, (row + 1) * height + margin
        if right >= shape[1] - margin:
            right = shape[1]
        if bottom >= shape[0] - margin:
            bottom = shape[0]
        targets[label] = Window(x, y, right - x, bottom - y)
    return targets


def _measure(stats, expected, actual):
    a, b = np.ma.getmaskarray(expected), np.ma.getmaskarray(actual)
    valid = ~a & ~b
    difference = np.abs(expected.data.astype("float64") - actual.data)
    difference[~valid] = 0
    if not np.isfinite(difference).all():
        raise ValueError("標高の比較で非有限値を検出しました。")
    for name, value in (
        ("lost", ~a & b),
        ("extra", a & ~b),
        ("different", difference != 0),
        ("changed", difference > TOLERANCE),
    ):
        stats[name] = stats.get(name, 0) + int(value.sum())
    stats["max_abs"] = max(stats.get("max_abs", 0.0), float(difference.max(initial=0)))
    return difference


def _check_range(stats, path, grid, valid, delta, window, extremes):
    with rasterio.open(path) as src:
        _grid(src, grid.window_transform(window), valid.shape, grid.crs)
        values = src.read(1, masked=True)
    if not np.array_equal(valid, ~np.ma.getmaskarray(values)):
        raise ValueError(f"標高差の影響範囲と DEM の有効範囲が異なります: {path}")
    spread = values.filled(0)
    if not np.isfinite(spread).all() or (spread < 0).any():
        raise ValueError(f"負の値または非有限値を含む標高の変動幅です: {path}")
    flagged = spread > TOLERANCE
    changed = delta > TOLERANCE
    for key, mask in (
        ("flagged", flagged),
        ("detected", changed & flagged),
        ("missed", changed & ~flagged),
        ("exceeds_range", delta > spread + TOLERANCE),
    ):
        stats[key] = stats.get(key, 0) + int(mask.sum())
    if extremes:
        lo, hi = (s.read(1, window=window, masked=True) for s in extremes)
        if any(not np.array_equal(valid, ~np.ma.getmaskarray(d)) for d in (lo, hi)):
            raise ValueError("最高値・最低値で作成した DEM の有効範囲が異なります。")
        residual = np.abs((hi.astype("float64") - lo).filled(0) - spread)
        stats["max_range_error_m"] = max(
            stats.get("max_range_error_m", 0.0), float(residual.max(initial=0))
        )
        stats["range_errors"] = stats.get("range_errors", 0) + int((residual > TOLERANCE).sum())


def compare(one, parts, extremes=None):
    original = _read_manifest(one)
    trial = _read_manifest(parts)
    cfg, options = original["config"], trial["config"]
    if cfg["block_size"] or not options["block_size"]:
        raise ValueError("一括版、分割版の順で指定してください。")
    if any(
        cfg[k] != options[k]
        for k in ("resolution", "grid_margin", "ground_classes", "dsm_classes", "exclude_classes")
    ):
        raise ValueError("格子間隔、余白、採用クラスをそろえてください。")
    if [f["sha256"] for f in original["inspection"]["files"]] != [
        f["sha256"] for f in trial["inspection"]["files"]
    ]:
        raise ValueError("入力点群の内容またはファイルの順序が異なります。")
    if cfg.get("duplicate_xy", "keep") != options.get("duplicate_xy", "keep"):
        raise ValueError("同一 XY の標高の扱いをそろえてください。")
    if extremes and not options.get("check_duplicate_xy", False):
        raise ValueError("分割版の --check-duplicate-xy を有効にしてください。")
    layers = {k: {} for k in LAYERS}
    sensitivity = {}
    with ExitStack() as stack:
        refs = {
            key: stack.enter_context(rasterio.open(one / template.format(cfg["name"])))
            for key, template in LAYERS.items()
        }
        bounds = [stack.enter_context(rasterio.open(p)) for p in extremes or ()]
        grid = refs["dem"]
        for ref in [*refs.values(), *bounds]:
            _grid(ref, grid.transform, grid.shape, grid.crs)
        targets = _targets(trial, grid.shape)
        for product in ("dem", "dsm"):
            actual = {f.stem for f in (parts / product).glob("*.tif")}
            if actual != targets.keys():
                raise ValueError(f"{product} の区画が過不足なく出力されていません。")
        coverage = np.zeros(grid.shape, dtype=bool)
        for label, window in targets.items():
            region = coverage[window.toslices()]
            if region.any() or region.shape != (window.height, window.width):
                raise ValueError(f"出力範囲の重複または範囲外の区画: {label}")
            region[:] = True
            for key, template in LAYERS.items():
                ref = refs[key]
                with rasterio.open(parts / template.format(label)) as ds:
                    _grid(ds, grid.window_transform(window), region.shape, grid.crs)
                    if (ref.dtypes, ref.nodata) != (ds.dtypes, ds.nodata):
                        raise ValueError(f"データ型か欠測値が異なります: {ds.name}")
                    expected = ref.read(1, window=window, masked=True)
                    actual = ds.read(1, masked=True)
                delta = _measure(layers[key], expected, actual)
                if key == "dem" and options.get("check_duplicate_xy", False):
                    _check_range(
                        sensitivity,
                        parts / "qa" / label / "duplicate_z_range.tif",
                        grid,
                        ~np.ma.getmaskarray(actual),
                        delta,
                        window,
                        bounds,
                    )
        excluded = {
            k: int((~coverage & (refs[k].read_masks(1) != 0)).sum()) for k in ("dem", "dsm")
        }
    return {
        "passed": not any(r["changed"] + r["lost"] + r["extra"] for r in layers.values())
        and not sensitivity.get("range_errors"),
        "tolerance_m": TOLERANCE,
        "sheets": len(targets),
        "checked_cells": int(coverage.sum()),
        "excluded_cells": int((~coverage).sum()),
        "excluded_valid_in_reference": excluded,
        "layers": layers,
        "duplicate_xy": sensitivity,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("one", type=Path)
    parser.add_argument("parts", type=Path)
    parser.add_argument("--extremes", type=Path, nargs=2, metavar=("MIN_DEM", "MAX_DEM"))
    args = parser.parse_args()
    result = compare(**vars(args))
    print(json.dumps(result, indent=2, allow_nan=False))
    if not result["passed"]:
        parser.exit(1, "一括版と分割版で欠測位置または許容差を超える値の違いがあります。\n")
