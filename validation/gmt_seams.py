"""東京都区部の連続 20 図郭で GMT の継ぎ目を検証し、一括処理と照合する。"""

import argparse
import json
import tempfile
from itertools import product
from pathlib import Path

import laspy
import numpy as np
import rasterio
from rasterio.transform import from_origin

from .gmt_saitama import NODATA, STEP, cog, command, dem_commands

# 09LD1853～1896 のうち東西 4 × 南北 5 図郭。単位は m。
WEST, NORTH = -6800, -34500
WIDTH, HEIGHT = 400, 300
COLS, ROWS = int(WIDTH / STEP), int(HEIGHT / STEP)
SHEETS = tuple(product(range(5), range(4)))
TARGETS = tuple(product(range(4), range(3)))
OFFSET = 100
TOLERANCE = 0.0001


def name(key):
    row, col = key
    return f"09LD18{row + 5}{col + 3}"


def region(key, offset):
    row, col = key
    west, north = WEST + col * WIDTH + offset, NORTH - row * HEIGHT - offset
    return west, west + WIDTH, north - HEIGHT, north


def neighbors(key, expand=False):
    row, col = key
    if not expand:
        return [key, (row + 1, col), (row, col + 1), (row + 1, col + 1)]
    # 最初の 2 × 2 の周囲を 1 周広げ、原本の存在する範囲に限る。
    return [(r, c) for r, c in SHEETS if row - 1 <= r <= row + 2 and col - 1 <= c <= col + 2]


def extract(folder, work):
    files = {}
    expected = {name(key) for key in SHEETS}
    for path in folder.rglob("*"):
        stem = path.stem.upper()
        if stem in expected and path.is_file() and path.suffix.lower() in (".las", ".laz"):
            if stem in files:
                raise ValueError(f"図郭の重複: {stem}")
            files[stem] = path
    if missing := expected - files.keys():
        raise ValueError("図郭の不足: " + ", ".join(sorted(missing)))
    work.mkdir()
    total = ground = 0
    missing_crs = []
    for key in SHEETS:
        stem = name(key)
        path = files[stem]
        west, east, south, north = region(key, 0)
        with (
            laspy.open(path) as src,
            (work / f"{stem}_grd.txt").open("x", encoding="ascii", newline="\n") as out,
        ):
            header = src.header
            crs = header.parse_crs()
            if crs is None:
                missing_crs.append(stem)
            elif crs.to_epsg() != 6677:
                raise ValueError(f"EPSG:6677 と異なる入力: {path}")
            if (
                header.are_points_compressed != (path.suffix.lower() == ".laz")
                or not np.all(header.scales == 0.001)
                or np.any(header.offsets != 0)
                or not (west <= header.mins[0] <= header.maxs[0] < east)
                or not (south <= header.mins[1] <= header.maxs[1] < north)
            ):
                raise ValueError(f"東京都の検証原本と異なる形式または範囲: {path}")
            start = 0
            for block in src.chunk_iterator(1_000_000):
                ids = np.flatnonzero(
                    (np.asarray(block.classification) == 2) & (np.asarray(block.withheld) == 0)
                )
                xyz = [axis[ids] * 0.001 for axis in (block.X, block.Y, block.Z)]
                out.writelines(
                    f"{i},{x:.3f},{y:.3f},{z:.3f}\n"
                    for i, x, y, z in zip(ids + start, *xyz, strict=True)
                )
                ground += len(ids)
                start += len(block)
            total += start
    if (total, ground) != (118_354_472, 25_045_004):
        raise ValueError(f"東京都の検証点数と不一致: 全 {total} 点、地盤 {ground} 点")
    return {"points": total, "ground": ground, "assumed_epsg_6677": missing_crs}


def run_tin(work, folder, keys, bounds):
    folder.mkdir(parents=True)
    files = [str(work / "ground" / f"{name(key)}_grd.txt") for key in keys]
    for args in dem_commands(files, region=bounds):
        command(args, folder)


def read_grid(folder, bounds, *, nodes=False):
    """GMT の境界を含む格子点と -tap 後の担当画素を別々に読む。"""
    west, east, south, north = bounds
    path = folder / ("ground.vrt" if nodes else "dem_gmt.tif")
    pad = STEP / 2 if nodes else 0
    with rasterio.open(path) as ds:
        window = ds.window(west - pad, south - pad, east + pad, north + pad)
        target = from_origin(west - pad, north + pad, STEP, STEP)
        shape = (int((north - south) / STEP) + nodes, int((east - west) / STEP) + nodes)
        if (
            not ds.crs
            or ds.crs.to_epsg() != 6677
            or ds.nodata != NODATA
            or window.col_off % 1
            or window.row_off % 1
            or ds.window_transform(window) != target
        ):
            raise ValueError(f"照合用の格子と不一致: {path}")
        data = ds.read(1, window=window)
        if data.shape != shape or not np.isfinite(data).all():
            raise ValueError(f"照合用の範囲または標高が不正: {path}")
    return data


def compare(reference, candidate):
    if reference.shape != candidate.shape:
        raise ValueError("比較する格子の寸法が異なります。")
    valid, found = reference != NODATA, candidate != NODATA
    both = valid & found
    delta = np.abs(reference[both] - candidate[both])
    return {
        "cells": reference.size,
        "lost": int((valid & ~found).sum()),
        "extra": int((~valid & found).sum()),
        "changed": int((delta > TOLERANCE).sum()),
        "max_abs_m": float(delta.max(initial=0)),
    }


def differs(stats):
    return any(stats[k] for k in ("lost", "extra", "changed"))


def edge_errors(grids):
    """同一座標にある GMT 格子点を比較。隣接する画素中心の自然な高低差は含めない。"""
    errors = {}
    for (r, c), a in grids.items():
        for other in ((r, c + 1), (r + 1, c)):
            if other not in grids:
                continue
            b = grids[other]
            stats = compare(a[:, -1], b[:, 0]) if r == other[0] else compare(a[-1], b[0])
            if differs(stats):
                errors[((r, c), other)] = stats
    return errors


def summarize(folders, reference, offset):
    if set(folders) not in (set(SHEETS), set(TARGETS)):
        raise ValueError("一括結果の比較に必要な出力図郭がそろっていません。")
    rows, cols = (5, 4) if len(folders) == len(SHEETS) else (4, 3)
    mosaic = np.full((rows * ROWS, cols * COLS), NODATA, dtype="float32")
    seam = np.zeros(mosaic.shape, dtype=bool)
    for (r, c), folder in folders.items():
        y, x = r * ROWS, c * COLS
        mosaic[y : y + ROWS, x : x + COLS] = read_grid(folder, region((r, c), offset))
        if r:
            seam[y - 1 : y + 1] = True
        if c:
            seam[:, x - 1 : x + 1] = True
    start = int(offset / STEP)
    ref = reference[start : start + len(mosaic), start : start + mosaic.shape[1]]
    # 全方式で同じ 1,100 m 四方を比較する。各方式の外周と内部境界は別集計。
    lo = int(OFFSET / STEP) - start
    common = np.s_[lo : 4 * ROWS - start, lo : 3 * COLS - start]
    return {
        "extent": compare(ref, mosaic),
        "seams": compare(ref[seam], mosaic[seam]),
        "common": compare(ref[common], mosaic[common]),
    }


def run_set(work, mode, offset, reference, report):
    keys = SHEETS if mode == "single" else TARGETS
    folders = {key: work / mode / name(key) for key in keys}
    for key, folder in folders.items():
        sources = [key] if mode == "single" else neighbors(key)
        run_tin(work, folder, sources, region(key, offset))
    report[mode] = summarize(folders, reference, offset)
    return folders


def inspect_edges(folders):
    return edge_errors({k: read_grid(f, region(k, OFFSET), nodes=True) for k, f in folders.items()})


def validate(work):
    bounds = WEST, WEST + 4 * WIDTH, NORTH - 5 * HEIGHT, NORTH
    run_tin(work, work / "all", SHEETS, bounds)
    reference = read_grid(work / "all", bounds)
    report = {}
    run_set(work, "single", 0, reference, report)
    run_set(work, "shift0", 0, reference, report)
    folders = run_set(work, "shift100", OFFSET, reference, report)
    errors = inspect_edges(folders)
    report["edge_errors"] = {f"{name(a)}/{name(b)}": v for (a, b), v in errors.items()}
    # 再処理対象は一括結果を使わず、共有辺の両側から選ぶ。
    retry = sorted({key for pair in errors for key in pair})
    report["retried"] = {}
    for key in retry:
        sources = neighbors(key, expand=True)
        report["retried"][name(key)] = len(sources)
        folders[key] = work / "expanded" / name(key)
        run_tin(work, folders[key], sources, region(key, OFFSET))
    report["expanded"] = summarize(folders, reference, OFFSET)
    if inspect_edges(folders) or differs(report["expanded"]["extent"]):
        raise ValueError(f"再処理後も継ぎ目または一括結果と不一致: {report['expanded']}")
    return report, folders


def export(folders, report, out, *, reference=None):
    """一括結果との全画素照合後に、重ならない担当範囲だけを COG にする。"""
    out.mkdir(parents=True, exist_ok=False)
    source = "Tokyo Metropolitan Government, point cloud of the 23 wards"
    for key, folder in folders.items():
        bounds = region(key, OFFSET)
        data = read_grid(folder, bounds)
        cog(
            out / "dem" / f"{name(key)}_SE100.tif",
            data,
            from_origin(bounds[0], bounds[3], STEP, STEP),
            source=source,
            processing="GMT triangulate, Class 2, 0.5 m, output shifted east/south by 100 m",
        )
    if reference is not None:
        west, _, _, north = region(TARGETS[0], OFFSET)
        _, east, south, _ = region(TARGETS[-1], OFFSET)
        cog(
            out / "reference" / "one.tif",
            read_grid(reference, (west, east, south, north)),
            from_origin(west, north, STEP, STEP),
            source=source,
            processing="GMT triangulate, Class 2, 0.5 m, 20 sheets cropped to the 12 output areas",
        )
    (out / "qa").mkdir()
    (out / "qa/summary.json").write_text(
        json.dumps(report, indent=2, allow_nan=False) + "\n", encoding="utf-8"
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path, help="東京都区部の検証用 LAS / LAZ 20 図郭")
    parser.add_argument("-o", "--out", required=True, type=Path, help="新規の検証出力先")
    parser.add_argument(
        "--keep-reference", action="store_true", help="12 枚と同じ範囲の一括 DEM も別に保存"
    )
    args = parser.parse_args()
    if args.out.exists() or args.out.resolve().is_relative_to(args.folder.resolve()):
        parser.error("入力の外に新しい出力先を指定してください。")
    with tempfile.TemporaryDirectory(prefix="gmt_seams_") as tmp:
        work = Path(tmp).resolve()
        inputs = extract(args.folder, work / "ground")
        results, folders = validate(work)
        report = {"input": inputs, **results}
        export(folders, report, args.out, reference=work / "all" if args.keep_reference else None)
    print(json.dumps(report, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
