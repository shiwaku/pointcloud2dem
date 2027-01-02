"""分割した DEM・DSM の行政区域クリッピングと dem2tiles への受け渡しを検証する。"""

import argparse
import itertools
import json
from pathlib import Path

import numpy as np
import rasterio
from rasterio.windows import Window

from pointcloud2dem.clip import clip
from pointcloud2dem.workspace import workspace

from .check_dem2tiles import FORMATS, inventory, read_tile, sources


def split(source, out, divisions):
    """Split on pixel edges with no resampling, including empty sheets."""
    with rasterio.open(source) as src:
        if not 1 <= divisions <= min(src.shape):
            raise ValueError("分割数がラスタの寸法に合いません。")
        ys, xs = (np.linspace(0, n, divisions + 1, dtype=int) for n in src.shape)
        data = src.read(1)
        for r, (top, bottom) in enumerate(itertools.pairwise(ys)):
            directory = out / f"row-{r:02}"
            directory.mkdir(parents=True)
            for c, (left, right) in enumerate(itertools.pairwise(xs)):
                window = Window(left, top, right - left, bottom - top)
                with rasterio.open(
                    directory / f"col-{c:02}.tif",
                    "w",
                    driver="COG",
                    crs=src.crs,
                    transform=src.window_transform(window),
                    width=window.width,
                    height=window.height,
                    count=1,
                    dtype=src.dtypes[0],
                    nodata=src.nodata,
                    compress="DEFLATE",
                    overview_resampling="AVERAGE",
                ) as dst:
                    dst.write(data[top:bottom, left:right], 1)


def compare_rasters(original, pieces):
    """Map each part onto the reference lattice and check ownership and all native values."""
    with rasterio.open(original) as src:
        expected = src.read(1)
        masks = src.read_masks(1)
        visited = np.zeros(src.shape, dtype=bool)
        for path in pieces:
            with rasterio.open(path) as tile:
                col, row = (~src.transform) * tile.transform * (0, 0)
                x, y = round(col), round(row)
                window = Window(x, y, tile.width, tile.height)
                if (
                    tile.crs != src.crs
                    or tile.transform != src.window_transform(window)
                    or x < 0
                    or y < 0
                    or x + tile.width > src.width
                    or y + tile.height > src.height
                ):
                    raise ValueError(f"格子が異なります: {path}")
                region = window.toslices()
                if visited[region].any():
                    raise ValueError(f"出力範囲が重複しています: {path}")
                visited[region] = True
                np.testing.assert_array_equal(tile.read_masks(1), masks[region])
                np.testing.assert_array_equal(tile.read(1), expected[region])
        if not visited.all():
            raise ValueError("分割後の成果に未割当のセルがあります。")
        return {"cells": expected.size, "valid": int(np.count_nonzero(masks))}


def prepare(dem, dsm, n03, out, divisions):
    if out.exists():
        raise FileExistsError(out)
    out.parent.mkdir(exist_ok=True, parents=True)
    with workspace(out.parent, ".batch-") as tmp:
        base = Path(tmp)
        stage = base / "result"
        options = {"n03": n03, "prefectures": ["11"], "municipalities": ["11362"]}
        clip(dem=dem, dsm=dsm, out=stage / "one", **options)
        for key, path in (("dem", dem), ("dsm", dsm)):
            print("split", key, flush=True)
            split(path, base / key, divisions)
        print("clip", divisions**2, flush=True)
        report = clip(dem=base / "dem", dsm=base / "dsm", out=stage / "many", **options)
        comparison = {}
        for key in ("dem", "dsm", "qa"):
            part = stage / "many" / key
            pieces = sorted(part.glob("*.tif"))
            if len(pieces) != divisions**2:
                raise ValueError("出力枚数が一致しません。")
            comparison[key] = compare_rasters(
                stage / "one" / key / ("clip_mask.tif" if key == "qa" else f"{key}.tif"), pieces
            )
        comparison["sheets"] = len(report["sheets"])
        comparison["categories"] = {
            state: sum(item["area"] == state for item in report["sheets"])
            for state in ("inside", "partial", "outside")
        }
        for key in ("dem", "dsm"):
            comparison[key].update(report["products"][key])
        comparison["n03"] = report["n03"]
        comparison["n03_source"] = report["n03_source"]
        (stage / "comparison.json").write_text(
            json.dumps(comparison, ensure_ascii=False, indent=2) + "\n", encoding="utf8"
        )
        if out.exists():
            raise FileExistsError(out)
        stage.rename(out)
    return comparison


def compare_tiles(one, many):
    result = {}
    for kind in FORMATS:
        a, b = inventory(one, kind), inventory(many, kind)
        if a.keys() != b.keys():
            raise ValueError(f"XYZ が不一致: {kind} {sorted(a.keys() ^ b.keys())[:5]}")
        valid = pixels = 0
        for xyz in sorted(a):
            x, y = read_tile(a[xyz], kind), read_tile(b[xyz], kind)
            np.testing.assert_array_equal(np.isfinite(x), np.isfinite(y), err_msg=f"{kind} {xyz}")
            np.testing.assert_array_equal(x, y, err_msg=f"{kind} {xyz}")
            valid += int(np.isfinite(x).sum())
            pixels += x.size
        result[kind] = {"tiles": len(a), "pixels": pixels, "valid": valid}
    return result


def check(out):
    report = json.loads((out / "comparison.json").read_text(encoding="utf8"))
    report["tiles"] = {}
    for key in ("dem", "dsm"):
        a, b = (out / "tiles" / variant / key for variant in ("one", "many"))
        sources(out / "one" / key, a)
        sources(out / "many" / key, b)
        report["tiles"][key] = compare_tiles(a, b)
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    subs = parser.add_subparsers(required=True, dest="action")
    prep = subs.add_parser("prepare")
    for name in ("dem", "dsm", "n03", "out"):
        prep.add_argument(f"--{name}", type=Path, required=True)
    prep.add_argument("--divisions", type=int, default=32)
    subs.add_parser("check").add_argument("out", type=Path)
    pair = subs.add_parser("compare", help="同じ面のタイル出力 2 組を全画素で照合")
    pair.add_argument("one", type=Path)
    pair.add_argument("many", type=Path)
    args = vars(parser.parse_args())
    action = args.pop("action")
    result = {"prepare": prepare, "check": check, "compare": compare_tiles}[action](**args)
    print(json.dumps(result, ensure_ascii=False, indent=2))
