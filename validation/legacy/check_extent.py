"""埼玉 4 図郭を PDAL で一括処理して設計の検算値を得る。一時ラスタは終了時に破棄。"""

import argparse
import json
import subprocess
import tempfile
from pathlib import Path

import numpy as np
import rasterio


def run(folder, pdal, tmp, stat):
    readers = [
        {
            "type": "readers.las",
            "filename": str(folder / f"09jc{n}.las"),
            "tag": f"r{n}",
            "default_srs": "EPSG:6677",
        }
        for n in range(521, 525)
    ]
    cond = "Classification != 7 && Classification != 18" if stat == "max" else "Classification == 2"
    keep = {
        "type": "filters.expression",
        "inputs": [r["tag"] for r in readers],
        "expression": f"({cond}) && Withheld == 0",
    }
    path = tmp / f"{stat}.tif"
    writer = {
        "type": "writers.gdal",
        "filename": str(path),
        "output_type": stat,
        "origin_x": -71500,
        "origin_y": 12000,
        "resolution": 1,
        "width": 3500,
        "height": 2438,
        "data_type": "float32",
        "nodata": -9999,
        "window_size": 0,
        "binmode": stat != "idw",
    }
    if stat == "idw":
        writer.update(radius=2, power=2)
    proc = subprocess.run(
        [pdal, "pipeline", "--stream", "--stdin"],
        input=json.dumps(readers + [keep, writer]),
        text=True,
        capture_output=True,
        check=False,
    )
    if proc.returncode or "Error" in proc.stderr or not path.exists():
        raise RuntimeError(proc.stderr + proc.stdout)
    with rasterio.open(path) as ds:
        assert ds.bounds == (-71500, 12000, -68000, 14438)
        assert ds.res == (1, 1) and ds.crs.to_epsg() == 6677 and ds.nodata == -9999
        return ds.read(1, masked=True).filled(np.nan)


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("folder", type=Path)
    cli.add_argument("--pdal", default="pdal")
    args = cli.parse_args()
    with tempfile.TemporaryDirectory(prefix="saitama_extent_") as tmp:
        ground, dsm, idw = (
            run(args.folder, args.pdal, Path(tmp), stat) for stat in ("mean", "max", "idw")
        )
        observed = np.isfinite(ground)
        covered = np.isfinite(dsm)
        assert observed.sum() == 4_127_386 and np.all(covered[observed])
        added = ~observed & covered & np.isfinite(idw)
        dem = np.where(added, idw, ground)
        # C の南西端は (-71200, 12700)。北からの行番号に変換する。
        c = np.s_[14438 - 12800 : 14438 - 12700, -71200 + 71500 : -71100 + 71500]
        assert np.isnan(dem[c]).all() and covered[c].all()
        print(
            json.dumps(
                {
                    "cells": dem.size,
                    "dsm": int(covered.sum()),
                    "observed": int(observed.sum()),
                    "added": int(added.sum()),
                    "missing_in_dsm_coverage": int((covered & np.isnan(dem)).sum()),
                    "dem": int(np.isfinite(dem).sum()),
                    "above_dsm": int((dem > dsm).sum()),
                    "dem_range": [float(np.nanmin(dem)), float(np.nanmax(dem))],
                    "dsm_range": [float(np.nanmin(dsm)), float(np.nanmax(dsm))],
                },
                indent=2,
            )
        )


if __name__ == "__main__":
    main()
