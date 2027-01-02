"""皆野町で南側に地盤点を追加する前後の DEM を比較する。"""

import argparse
import json
import os
from pathlib import Path

import laspy
import numpy as np
import rasterio

from pointcloud2dem.clip import clip
from pointcloud2dem.workspace import workspace

from . import gmt_saitama as gmt

# Chichibu has a namesake 09jc621 in the Honjo distribution.
# Values are the western edge in metres, total records, and Class 2 records.
SOUTH = {621: (-72000, 235_308_201, 8_644_553), 622: (-70000, 131_120_194, 6_273_855)}
SOURCE = "Saitama Prefecture, Chichibu, 09jc521-524 and 09jc621-622"


def resolve_south(folder):
    """Reject a different survey with the same sheet name before gridding the base."""
    sources = gmt.resolve_sheets(folder, sheets=SOUTH)
    for n, (west, points, _) in SOUTH.items():
        with laspy.open(sources[n]) as las:
            h = las.header
            if not (
                h.point_count == points
                and west <= h.mins[0] <= h.maxs[0] < west + 2000
                and 10500 <= h.mins[1] <= h.maxs[1] < gmt.YMIN
            ):
                raise ValueError(f"秩父の 09jc{n} と点数または範囲が異なります。")
    return sources


def add_south(sources, work):
    """Add two whole sheets to the TIN, keeping the original -R and input order."""
    extra = work / "south"
    extra.mkdir()
    files = [f"../09jc{n}_grd.txt" for n in gmt.SHEETS]
    for n, (_, _, ground) in SOUTH.items():
        src = sources[n]
        path = extra / f"09jc{n}_grd.txt"
        count = sum(len(x) for x, _ in gmt.write_ground(src, path))
        if count != ground:
            raise ValueError(f"秩父の 09jc{n} と地盤点数が異なります。")
        print(src.name, "ground points", count, flush=True)
        files.append(path.name)
    for cmd in gmt.dem_commands(files):
        gmt.command(cmd, extra)
    dem = extra / "dem_gmt.tif"
    with rasterio.open(dem, "r+") as ds:
        ds.update_tags(SOURCE=SOURCE, PROCESSING="GMT triangulate, 0.5 m", TIN_MAX_EDGE="unlimited")
    return dem


def coverage(dem, dsm, inside):
    valid = inside & np.isfinite(dem)
    both = valid & np.isfinite(dsm)
    gaps = dem[both] - dsm[both]
    return {
        "inside": int(inside.sum()),
        "valid": int(valid.sum()),
        "missing": int((inside & ~valid).sum()),
        "common": len(gaps),
        "above": int((gaps > 0).sum()),
        "above_1m": int((gaps > 1).sum()),
        "above_10m": int((gaps > 10).sum()),
        "max_dem_minus_dsm_m": round(float(gaps.max()), 5) if gaps.size else None,
    }


def compare(before, after, dsm, inside, edge, transform):
    """Compare already clipped products. NoData elevations are represented as NaN."""
    # The outer -tap padding is not the last row of the source cloud.
    y = gmt.YMIN + gmt.STEP / 2
    row = int(((~transform) * (gmt.XMIN, y))[1])
    if not 0 <= row < len(before) or (transform * (0.5, row + 0.5))[1] != y:
        raise ValueError("南端の行が元の格子と一致しません。")
    valid = np.isfinite(before)
    expanded = np.isfinite(after)
    if np.any(~inside & (valid | expanded | np.isfinite(dsm))):
        raise ValueError("指定区域の外に標高値が残っています。")
    delta = after - before
    marked = edge == 1
    if not np.array_equal(edge != 255, valid) or not np.isin(edge, [0, 1, 255]).all():
        raise ValueError("外周の品質レイヤが元の DEM と一致しません。")
    sites = []
    for r, c in zip(*np.nonzero((before - dsm) > 10), strict=True):
        x0, y0 = transform * (int(c) + 0.5, int(r) + 0.5)
        sites.append(
            {
                "x": x0,
                "y": y0,
                "dsm_m": round(float(dsm[r, c]), 3),
                "four_m": round(float(before[r, c]), 5),
                "six_m": round(float(after[r, c]), 5) if expanded[r, c] else None,
                "four_minus_dsm_m": round(float(before[r, c] - dsm[r, c]), 5),
                "six_minus_dsm_m": round(float(after[r, c] - dsm[r, c]), 5)
                if expanded[r, c]
                else None,
                "tin_edge": bool(marked[r, c]),
            }
        )
    changes = []
    magnitude = np.abs(delta)
    for threshold in (0.0001, 0.1, 1.0):
        selected = magnitude > threshold
        changes.append(
            {
                "threshold_m": threshold,
                "changed": int(selected.sum()),
                "marked": int((selected & marked).sum()),
            }
        )
    report = {
        "south_y_m": y,
        "south_row": {},
        "town": {},
        "gained": int((~valid & expanded).sum()),
        "lost": int((valid & ~expanded).sum()),
        "sites_above_10m": sorted(sites, key=lambda site: -site["four_minus_dsm_m"]),
        "tin_edge": {
            "marked": int(marked.sum()),
            "south_marked_above_1m": int((marked[row] & (before[row] - dsm[row] > 1)).sum()),
            "absolute_dem_changes": changes,
            "max_unmarked_change_m": round(
                float(np.max(magnitude, where=valid & expanded & ~marked, initial=0)), 6
            ),
        },
    }
    for label, dem in (("four", before), ("six", after)):
        report["town"][label] = coverage(dem, dsm, inside)
        report["south_row"][label] = coverage(dem[row], dsm[row], inside[row])
    return report, delta


def read(path, grid, *, categorical=False):
    with rasterio.open(path) as src:
        if (src.shape, src.crs, src.transform) != grid:
            raise ValueError(f"格子が異なります: {path}")
        if categorical:
            return src.read(1)
        return src.read(1, masked=True).filled(np.nan)


def evaluate(base, south_dem, n03, out):
    dsm = base / "dsm/dsm.tif"
    with rasterio.open(dsm) as src:
        grid = (src.shape, src.crs, src.transform)
    transform = grid[2]
    raw_dsm = read(dsm, grid)
    full = {}
    for label, path in (("four", base / "dem/dem_gmt.tif"), ("six", south_dem)):
        raw = read(path, grid)
        full[label] = coverage(raw, raw_dsm, np.ones(raw.shape, dtype=bool))
        info = clip(
            n03=n03,
            out=out / label,
            dem=path,
            dsm=dsm,
            prefectures=["11"],
            municipalities=["11362"],
        )
    four, six = out / "four", out / "six"
    surface = read(four / "dsm/dsm.tif", grid)
    mask = read(four / "qa/clip_mask.tif", grid, categorical=True)
    np.testing.assert_array_equal(surface, read(six / "dsm/dsm.tif", grid))
    np.testing.assert_array_equal(mask, read(six / "qa/clip_mask.tif", grid, categorical=True))
    edge = read(base / "qa/tin_edge.tif", grid, categorical=True)
    edge[mask != 1] = 255
    report, delta = compare(
        read(four / "dem/dem.tif", grid),
        read(six / "dem/dem.tif", grid),
        surface,
        mask == 1,
        edge,
        transform,
    )
    report.update(
        grid=info["grid"],
        n03=info["n03"],
        before_clipping=full,
        ground_points={"four": gmt.GROUND, **{f"09jc{n}": c for n, (_, _, c) in SOUTH.items()}},
    )
    qa = out / "qa"
    gmt.cog(
        qa / "tin_edge.tif",
        edge,
        transform,
        255,
        processing="Four-sheet GMT TIN edge, MLIT N03 11362 (1 = inspect, 0 = unmarked)",
    )
    gmt.cog(
        qa / "dem_change.tif",
        delta,
        transform,
        source=SOURCE,
        processing="DEM with southern sheets minus original DEM (m), MLIT N03 11362",
    )
    summary = json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False)
    (qa / "summary.json").write_text(summary + "\n", encoding="utf-8")
    print(summary)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path, help="秩父の 09jc521〜524 の LAS / LAZ")
    parser.add_argument(
        "--south", type=Path, required=True, help="秩父の 09jc621・622 の LAS / LAZ"
    )
    parser.add_argument("--n03", type=Path, required=True, help="国土数値情報の行政区域データ")
    parser.add_argument("-o", "--out", type=Path, default=Path("output/saitama_south"))
    parser.add_argument("--pdal", default=os.getenv("PDAL_EXE", "pdal"))
    args = parser.parse_args()
    out = args.out.resolve()
    if out.exists() or any(
        out.is_relative_to(p.resolve()) for p in (args.folder, args.south, args.n03)
    ):
        parser.error("入力フォルダの外に新しい出力先を指定してください。")
    if not args.n03.exists():
        parser.error("国土数値情報の行政区域データが見つかりません。")
    try:
        sources = gmt.resolve_sheets(args.folder)
        south = resolve_south(args.south)
        out.parent.mkdir(parents=True, exist_ok=True)
        with workspace(out.parent, ".south-") as tmp:
            work = Path(tmp)
            gmt.build_dem(sources, work)
            gmt.export(work, gmt.build_surface(sources, work, args.pdal), work / "base")
            south_dem = add_south(south, work)
            result = work / "result"
            evaluate(work / "base", south_dem, args.n03, result)
            if out.exists():
                raise FileExistsError(out)
            result.rename(out)
    except (ValueError, OSError, laspy.errors.LaspyException) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
