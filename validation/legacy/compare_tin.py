"""埼玉の検証区で TIN と IDW を比較する設計検証。生成物は一時ファイルのみ。"""

import argparse
import json
import subprocess
import tempfile
from pathlib import Path

import laspy
import numpy as np
import rasterio

from ..sites import SITES
from .probe_saitama import PAD, calculate, survey


def tin(pdal, path, box, edge):
    x, y, w, h = box
    dst = path.with_suffix(f".{edge}.tif")
    stages = [
        {"type": "readers.las", "filename": str(path), "default_srs": "EPSG:6677"},
        {"type": "filters.delaunay"},
        {
            "type": "filters.faceraster",
            "resolution": 1,
            "origin_x": x,
            "origin_y": y,
            "width": w,
            "height": h,
            "max_triangle_edge_length": edge,
            "nodata": -9999,
        },
        {"type": "writers.raster", "filename": str(dst), "nodata": -9999, "data_type": "float32"},
    ]
    cmd = subprocess.run(
        [pdal, "pipeline", "--stdin"],
        input=json.dumps(stages),
        capture_output=True,
        text=True,
        check=False,
    )
    if cmd.returncode or "Error" in cmd.stderr or not dst.is_file():
        raise RuntimeError(cmd.stderr + cmd.stdout)
    with rasterio.open(dst) as ds:
        assert ds.bounds == (x, y, x + w, y + h) and ds.crs.to_epsg() == 6677
        assert ds.nodata == -9999 and ds.res == (1, 1)
        return ds.read(1, masked=True).filled(np.nan)


def plane_test(pdal, tmp):
    # z = 100 + 2x + 3y. 左下の中心から各方向に整数間隔。
    pts = laspy.create(point_format=3, file_version="1.2")
    pts.x = np.array([0.0, 4.0, 0.0, 4.0])
    pts.y = np.array([0.0, 0.0, 4.0, 4.0])
    pts.z = np.array([100.0, 108.0, 112.0, 120.0])
    path = tmp / "plane.las"
    pts.write(path)
    z = tin(pdal, path, (-1, -1, 6, 6), 50)
    iy, ix = np.indices((4, 4))
    ref = 100 + 2 * (ix + 0.5) + 3 * (3.5 - iy)
    np.testing.assert_allclose(z[1:5, 1:5], ref, rtol=0, atol=1e-4)
    assert np.isfinite(z).sum() == 16
    assert np.isnan(tin(pdal, path, (-1, -1, 6, 6), 2)).all()
    return True


def unique_xy(pts):
    # 同一 XY の Z は中央値を 1 cm 単位に丸める。XY 昇順で処理順を固定。
    if not len(pts.points):
        return pts
    order = np.lexsort((pts.Z, pts.Y, pts.X))
    x, y = pts.X[order], pts.Y[order]
    starts = np.r_[0, np.flatnonzero((x[1:] != x[:-1]) | (y[1:] != y[:-1])) + 1]
    counts = np.diff(np.r_[starts, len(order)])
    out = pts[order[starts]]
    multiple = np.flatnonzero(counts > 1)
    low = order[starts[multiple] + (counts[multiple] - 1) // 2]
    high = order[starts[multiple] + counts[multiple] // 2]
    out.Z[multiple] = np.rint((pts.Z[low].astype(np.float64) + pts.Z[high]) / 2).astype(np.int32)
    return out


def compare(pdal, tmp, label):
    path = tmp / f"{label}.las"
    x, y = SITES[label]
    box = x, y, 100, 100
    raw = laspy.read(path)
    dem_pts = raw[raw.raw_classification == 2]  # この LAS ではフラグがすべて 0
    dsm = calculate(pdal, path, box, "max")
    if len(dem_pts.points) == 0:
        return {"ground": 0, "dsm": int(np.isfinite(dsm).sum()), "tin": 0}
    pts = unique_xy(dem_pts)
    source = tmp / f"{label}_ground.las"
    pts.write(source)
    col = pts.X // 100 - x
    row = pts.Y // 100 - y
    inside = (col >= 0) & (row >= 0) & (col < 100) & (row < 100)
    hold = inside & ((col + 3 * row) % 5 == 0)
    reduced = tmp / f"{label}_train.las"
    pts[~hold].write(reduced)
    ref = calculate(pdal, source, box, "mean")
    iy, ix = np.indices(ref.shape)
    test = np.isfinite(ref) & ((ix + 3 * (99 - iy)) % 5 == 0)
    assert np.isnan(calculate(pdal, reduced, box, "mean")[test]).all()
    pred = calculate(pdal, reduced, box, "idw", 2)
    result = {
        "withheld": int(test.sum()),
        "duplicate_xy_with_padding": len(dem_pts.points) - len(pts.points),
        "dsm": int(np.isfinite(dsm).sum()),
        "observed": int(np.isfinite(ref).sum()),
        "idw_predicted": int((test & np.isfinite(pred)).sum()),
        "edges": {},
    }
    for e in (2, 3, 4):
        z = tin(pdal, source, box, e)
        estimate = tin(pdal, reduced, box, e)
        paired = test & np.isfinite(pred) & np.isfinite(estimate)
        row_result = {
            "tin": int(np.isfinite(z).sum()),
            "above_dsm": int((z > dsm).sum()),
            "observed_without_tin": int((np.isfinite(ref) & np.isnan(z)).sum()),
            "predicted": int((test & np.isfinite(estimate)).sum()),
            "paired": int(paired.sum()),
            "tin_mae_m": round(float(np.abs(estimate[paired] - ref[paired]).mean()), 5),
            "idw_mae_m": round(float(np.abs(pred[paired] - ref[paired]).mean()), 5),
        }
        if label == "D":
            halves = []
            for start in (0, 50):
                sub = tmp / f"half_{start}.las"
                pts[(col >= start - PAD) & (col < start + 50 + PAD)].write(sub)
                halves.append(tin(pdal, sub, (x + start, y, 50, 100), e))
            diff = np.hstack(halves)
            row_result["seam_mask_changes"] = int((np.isnan(diff) != np.isnan(z)).sum())
            row_result["seam_max_m"] = float(np.nanmax(np.abs(diff - z)))
        result["edges"][e] = row_result
    return result


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("folder", type=Path)
    cli.add_argument("--pdal", default="pdal")
    args = cli.parse_args()
    with tempfile.TemporaryDirectory(prefix="tin_test_") as work:
        tmp = Path(work)
        plane = plane_test(args.pdal, tmp)
        survey(args.folder, tmp)
        print(
            json.dumps(
                {"plane": plane, "sites": {s: compare(args.pdal, tmp, s) for s in SITES}}, indent=2
            )
        )


if __name__ == "__main__":
    main()
