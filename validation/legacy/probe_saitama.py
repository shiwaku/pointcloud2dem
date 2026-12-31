"""設計検証専用。09jc521～524 の分類・被覆と、選んだ 100 m 四方の補間を調べる。"""

import argparse
import json
import subprocess
import tempfile
from collections import Counter
from pathlib import Path

import laspy
import numpy as np
import rasterio

from ..sites import SITES

PAD = 4


def survey(folder, tmp):
    # 4 図郭の共通格子。1 行ぶん北を余分に確保し 2 m までまとめられるようにする。
    cells = np.zeros((9752, 14000), dtype=np.uint8)
    files, parts = {}, {s: [] for s in SITES}
    for n in range(521, 525):
        path = folder / f"09jc{n}.las"
        tally = Counter()
        with laspy.open(path) as src:
            h = src.header
            if not (h.point_format.id == 3 and np.all(h.scales == 0.01) and np.all(h.offsets == 0)):
                raise ValueError(f"検証対象と異なる LAS 形式: {path}")
            for a in src.chunk_iterator(1_500_000):
                raw = a.raw_classification
                if np.any(raw > 31):
                    raise ValueError("対象外のフラグを検出。検証条件の見直しが必要")
                tally.update({i: int(v) for i, v in enumerate(np.bincount(raw)) if v})
                x, y = (a.X + 7150000) // 25, (a.Y - 1200000) // 25
                if x.min() < 0 or y.min() < 0 or x.max() >= 14000 or y.max() >= 9752:
                    raise ValueError("検証範囲外の点を検出")
                cells[y, x] |= 1
                g = raw == 2
                cells[y[g], x[g]] = 3
                for site, (west, south) in SITES.items():
                    if (
                        h.maxs[0] < west - PAD
                        or h.mins[0] >= west + 100 + PAD
                        or h.maxs[1] < south - PAD
                        or h.mins[1] >= south + 100 + PAD
                    ):
                        continue
                    keep = (
                        (a.X >= (west - PAD) * 100)
                        & (a.X < (west + 100 + PAD) * 100)
                        & (a.Y >= (south - PAD) * 100)
                        & (a.Y < (south + 100 + PAD) * 100)
                    )
                    if keep.any():
                        parts[site].append(a.array[keep])
            assert sum(tally.values()) == h.point_count
            files[path.name] = {"classes": dict(sorted(tally.items())), "crs": str(h.parse_crs())}
    counts = {}
    for k in [1, 2, 4, 8]:
        sub = cells.reshape(9752 // k, k, 14000 // k, k).max(axis=(1, 3))
        counts[str(k / 4)] = {
            "any": int(np.count_nonzero(sub)),
            "ground": int(np.count_nonzero(sub == 3)),
        }
    for site, chunks in parts.items():
        las = laspy.create(point_format=3, file_version="1.2")
        las.header.scales = np.array([0.01] * 3)
        las.points = laspy.PackedPointRecord(np.concatenate(chunks), las.point_format)
        las.write(tmp / f"{site}.las")
    return files, counts


def calculate(pdal, src, box, kind, radius=None):
    x, y, w, h = box
    dst = src.with_suffix(".tif")
    dst.unlink(missing_ok=True)  # この実験の一時ディレクトリ内のみ
    writer = {
        "type": "writers.gdal",
        "filename": str(dst),
        "resolution": 1,
        "origin_x": x - PAD,
        "origin_y": y - PAD,
        "width": w + 2 * PAD,
        "height": h + 2 * PAD,
        "output_type": kind,
        "data_type": "float32",
        "nodata": -9999,
        "window_size": 0,
        "binmode": radius is None,
        "allow_empty": True,
    }
    if radius is not None:
        writer.update(radius=radius, power=2)
    cond = "Classification != 7 && Classification != 18" if kind == "max" else "Classification == 2"
    pipe = [
        {"type": "readers.las", "filename": str(src), "default_srs": "EPSG:6677"},
        {"type": "filters.expression", "expression": f"({cond}) && Withheld == 0"},
        writer,
    ]
    run = subprocess.run(
        [pdal, "pipeline", "--stdin"],
        input=json.dumps(pipe),
        capture_output=True,
        text=True,
        check=False,
    )
    if run.returncode or "Error" in run.stderr or not dst.exists():
        raise RuntimeError(run.stderr + run.stdout)
    with rasterio.open(dst) as ds:
        assert ds.crs.to_epsg() == 6677 and ds.nodata == -9999
        assert ds.bounds == (x - PAD, y - PAD, x + w + PAD, y + h + PAD) and ds.res == (1, 1)
        return ds.read(1, masked=True).filled(np.nan)[PAD:-PAD, PAD:-PAD]


def compare(pdal, tmp, site):
    x, y = SITES[site]
    path = tmp / f"{site}.las"
    pts = laspy.read(path)
    col, row = pts.X // 100 - x, pts.Y // 100 - y
    inside = (col >= 0) & (col < 100) & (row >= 0) & (row < 100)
    box = (x, y, 100, 100)
    dsm = calculate(pdal, path, box, "max")
    result = {
        "sw": [x, y],
        "points": int(inside.sum()),
        "ground": int((inside & (pts.raw_classification == 2)).sum()),
        "dsm": int(np.isfinite(dsm).sum()),
    }
    if not np.any(pts.raw_classification == 2):
        result.update(observed=0, ground_in_buffered_area=0)
        return result
    dem = calculate(pdal, path, box, "mean")
    result["observed"] = int(np.isfinite(dem).sum())
    # 5 セルに 1 セルを丸ごと保留。ラスタは北から、LAS の行番号は南から数える。
    iy, ix = np.indices(dem.shape)
    test = ((ix + 3 * (99 - iy)) % 5 == 0) & np.isfinite(dem)
    hold = ((col + 3 * row) % 5 == 0) & inside
    reduced = tmp / f"{site}_train.las"
    pts[~hold].write(reduced)
    absent = calculate(pdal, reduced, box, "mean")
    assert np.isnan(absent[test]).all()
    result["withheld_cells"] = int(test.sum())
    result["radius_m"] = {}
    for r in [1, 2, 3]:
        idw = calculate(pdal, path, box, "idw", r)
        added = np.isnan(dem) & np.isfinite(idw) & np.isfinite(dsm)
        pred = calculate(pdal, reduced, box, "idw", r)
        ok = test & np.isfinite(pred)
        if r == 1:
            common = ok
        assert ok[common].all()
        err = np.abs(pred[ok] - dem[ok])
        result["radius_m"][str(r)] = {
            "added": int(added.sum()),
            "above_dsm": int((idw[added] > dsm[added]).sum()),
            "predicted": int(ok.sum()),
            "mae_m": round(float(err.mean()), 6),
            "common_mae_m": round(float(np.abs(pred[common] - dem[common]).mean()), 6),
        }
    if site == "D":
        # 境界の両側を別々に処理。片側の入力には境界を越えて 4 m 分の点を含める。
        for kind, radius, ref in [("mean", None, dem), ("max", None, dsm), ("idw", 2, None)]:
            if ref is None:
                ref = calculate(pdal, path, box, kind, radius)
            halves = []
            for offset in [0, 50]:
                sub = tmp / f"half_{offset}.las"
                part = (col >= offset - PAD) & (col < offset + 50 + PAD)
                pts[part].write(sub)
                halves.append(calculate(pdal, sub, (x + offset, y, 50, 100), kind, radius))
            pair = np.hstack(halves)
            np.testing.assert_allclose(pair, ref, atol=1e-4, rtol=0, equal_nan=True)
            result[f"seam_{kind}_max_diff_m"] = float(np.nanmax(np.abs(pair - ref)))
    return result


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("folder", type=Path)
    cli.add_argument("--pdal", default="pdal")
    args = cli.parse_args()
    with tempfile.TemporaryDirectory(prefix="saitama_check_") as work:
        tmp = Path(work)
        files, coverage = survey(args.folder, tmp)
        sites = {s: compare(args.pdal, tmp, s) for s in SITES}
        print(json.dumps({"files": files, "coverage": coverage, "sites": sites}, indent=2))


if __name__ == "__main__":
    main()
