"""Saitama validation only: 1 m TIN, IDW baseline and DSM for QGIS."""

import argparse
import json
from pathlib import Path
from tempfile import TemporaryDirectory

import laspy
import numpy as np
import rasterio
from rasterio.transform import from_origin

from ..sites import SITES
from .check_extent import run
from .compare_tin import tin, unique_xy

BOX = (-71500, 12000, 3500, 2438)
TRANSFORM = from_origin(-71500, 14438, 1, 1)
NODATA = -9999


def make_tin(folder, tmp, pdal):
    chunks = []
    for number in range(521, 525):
        with laspy.open(folder / f"09jc{number}.las") as src:
            h = src.header
            if not (h.point_format.id == 3 and np.all(h.scales == 0.01) and np.all(h.offsets == 0)):
                raise ValueError(f"Unexpected input format: 09jc{number}")
            for chunk in src.chunk_iterator(2_000_000):
                if np.any(chunk.raw_classification > 31):
                    raise ValueError("Unexpected classification flags")
                chunks.append(chunk.array[chunk.raw_classification == 2])
    pts = laspy.create(point_format=3, file_version="1.2")
    pts.header.scales = np.full(3, 0.01)
    pts.points = laspy.PackedPointRecord(np.concatenate(chunks), pts.point_format)
    del chunks
    if len(pts.points) != 17_240_747:
        raise ValueError("Expected original 09jc521-524 LAS")
    idx = (14437 - pts.Y // 100) * 3500 + (pts.X // 100 + 71500)
    counts = np.bincount(idx, minlength=3500 * 2438).reshape(2438, 3500).astype("uint32")
    print("Sorting class 2 points", flush=True)
    ground = unique_xy(pts)
    del idx, pts
    ground.write(tmp / "ground.las")
    print("TIN vertices", len(ground.points), flush=True)
    num = len(ground.points)
    del ground
    z = tin(pdal, tmp / "ground.las", BOX, 4)
    return z, counts, num


def cog(path, data, nodata=NODATA):
    path.parent.mkdir(exist_ok=True, parents=True)
    a = (
        np.where(np.isfinite(data), data, nodata).astype(data.dtype)
        if data.dtype.kind == "f"
        else data
    )
    with rasterio.open(
        path,
        "w",
        driver="COG",
        width=BOX[2],
        height=BOX[3],
        count=1,
        crs="EPSG:6677",
        transform=TRANSFORM,
        dtype=a.dtype,
        nodata=nodata,
        compress="DEFLATE",
        blocksize=512,
        predictor="YES",
        overview_resampling="AVERAGE" if data.dtype.kind == "f" else "NEAREST",
    ) as ds:
        ds.write(a, 1)
        ds.update_tags(
            SOURCE="Saitama Prefecture, mountainous area point cloud, 09jc521-524",
            PROCESSING="pointcloud2dem validation",
        )
    with rasterio.open(path) as ds:
        assert ds.transform == TRANSFORM and ds.crs.to_epsg() == 6677 and ds.nodata == nodata
        np.testing.assert_array_equal(ds.read(1), a)


def save(out, z, counts, num, mean, dsm, idw):
    out.mkdir(parents=True, exist_ok=False)
    valid = np.isfinite(z)
    surface = np.isfinite(dsm)
    common = surface & valid
    status = np.where(valid, np.where(counts > 0, 1, 2), 0).astype("uint8")
    reversal = np.where(common, z > dsm, 255).astype("uint8")
    baseline = np.where(np.isfinite(mean), mean, np.where(surface, idw, np.nan))
    assert np.array_equal(counts > 0, np.isfinite(mean))
    assert np.isfinite(baseline).sum() == 5_363_098 and surface.sum() == 5_840_782
    cog(out / "dem/dem_tin.tif", z)
    cog(out / "dsm/dsm.tif", dsm)
    cog(out / "qa/ground_count.tif", counts, None)
    cog(out / "qa/dem_status.tif", status, 255)
    cog(out / "qa/dem_above_dsm.tif", reversal, 255)
    cog(out / "qa/dsm_minus_dem.tif", dsm - z)
    cog(out / "reference/dem_idw.tif", baseline)
    cog(out / "reference/tin_minus_idw.tif", z - baseline)
    results = {
        "vertices": num,
        "valid": int(valid.sum()),
        "ground": int((counts > 0).sum()),
        "common": int(common.sum()),
        "dsm": int(surface.sum()),
        "above": int((reversal == 1).sum()),
        "min_m": float(np.nanmin(z)),
        "max_m": float(np.nanmax(z)),
        "sites": {},
    }
    for name, (x, y) in SITES.items():
        window = np.s_[14438 - y - 100 : 14438 - y, x + 71500 : x + 71600]
        results["sites"][name] = {
            "tin": int(valid[window].sum()),
            "dsm": int(surface[window].sum()),
            "above": int((reversal[window] == 1).sum()),
        }
    summary = json.dumps(results, indent=2)
    (out / "qa/summary.json").write_text(summary + "\n", encoding="utf-8")
    print(summary)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("-o", "--out", type=Path, default=Path("output/saitama"))
    parser.add_argument("--pdal", default="pdal")
    args = parser.parse_args()
    if args.out.exists() or args.out.resolve().is_relative_to(args.folder.resolve()):
        parser.error("Choose a new output directory outside the input directory.")
    with TemporaryDirectory(prefix="saitama_dem_") as tmp:
        work = Path(tmp)
        z, counts, num = make_tin(args.folder, work, args.pdal)
        save(
            args.out,
            z,
            counts,
            num,
            *(run(args.folder, args.pdal, work, s) for s in ("mean", "max", "idw")),
        )


if __name__ == "__main__":
    main()
