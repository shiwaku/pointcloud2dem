"""埼玉県の LAS / LAZ 4 図郭で、Class 2 → GMT triangulate → GDAL の 0.5 m DEM を検証する。"""

import argparse
import json
import os
import subprocess
import tempfile
from pathlib import Path

import laspy
import numpy as np
import rasterio
from rasterio.transform import from_origin

from .sites import SITES
from .tin_edge import edge_cells, edge_nodes

GROUND = 17_240_747
GROUND_CELLS = 10_314_747
SHEETS = (521, 523, 522, 524)
XMIN, XMAX, YMIN, YMAX = -71500, -68000, 12000, 14437.5
STEP = 0.5
W, H = 7000, 4875
NODATA = -9999
TRANSFORM = from_origin(XMIN, YMAX, STEP, STEP)


def resolve_sheets(folder: Path, sheets=None) -> dict[int, Path]:
    """Choose exactly one LAS or LAZ per reference sheet for both surfaces."""
    if not folder.is_dir():
        raise ValueError("埼玉県の LAS / LAZ を含むフォルダを指定してください。")
    expected = {f"09jc{n}": n for n in (SHEETS if sheets is None else sheets)}
    sources = {}
    for path in folder.rglob("*"):
        n = expected.get(path.stem.lower())
        if n is None or path.suffix.lower() not in {".las", ".laz"} or not path.is_file():
            continue
        if n in sources:
            raise ValueError(f"図郭 09jc{n} が重複しています: {sources[n]} / {path}")
        if any(path.samefile(other) for other in sources.values()):
            raise ValueError(f"同じファイルが複数の図郭に指定されています: {path}")
        sources[n] = path

    missing = [stem for stem, n in expected.items() if n not in sources]
    if missing:
        raise ValueError("LAS / LAZ がない図郭: " + ", ".join(missing))
    has_laz = any(path.suffix.lower() == ".laz" for path in sources.values())
    if has_laz and not laspy.LazBackend.detect_available():
        raise ValueError(
            "LAZ の読み込みには lazrs-python が必要です。environment.yml を確認してください。"
        )
    return sources


def write_ground(src, path):
    """Write GMT input and yield the same points in file order, without rounding XY."""
    with laspy.open(src) as las, path.open("x", encoding="ascii", newline="\n") as out:
        h = las.header
        if h.are_points_compressed != (src.suffix.lower() == ".laz"):
            raise ValueError(f"LAS / LAZ の拡張子と圧縮形式が一致しません: {src.name}")
        if h.point_format.id != 3 or not np.all(h.scales == 0.01) or np.any(h.offsets != 0):
            raise ValueError(f"Unexpected LAS metadata for {src.name}")
        start = 0
        for block in las.chunk_iterator(1_000_000):
            if np.any(block.raw_classification > 31):
                raise ValueError("Unexpected class flags")
            idx = np.flatnonzero(np.asarray(block.classification) == 2)
            x, y, z = block.X[idx], block.Y[idx], block.Z[idx]
            out.writelines(
                f"{pt_id:d},{east:.2f},{north:.2f},{height:.2f}\n"
                for pt_id, east, north, height in zip(
                    idx + start, x * 0.01, y * 0.01, z * 0.01, strict=True
                )
            )
            start += len(block)
            yield x, y


def extract(sources, work, xy_cm=None):
    counts = np.zeros(H * W, dtype=np.uint32)
    files = []
    total = 0
    for n in SHEETS:
        src = sources[n]
        path = work / f"09jc{n}_grd.txt"
        files.append(path.name)
        for x, y in write_ground(src, path):
            x = x - XMIN * 100
            y = y - YMIN * 100
            c = x // 50
            r = H - 1 - y // 50
            if ((c < 0) | (c >= W) | (r < 0) | (r >= H)).any():
                raise ValueError("Ground point outside Saitama test extent")
            np.add.at(counts, r * W + c, 1)
            if xy_cm is not None:
                if total + len(x) > len(xy_cm):
                    raise ValueError("Input exceeds the reference ground point count")
                xy_cm[total : total + len(x), 0] = x
                xy_cm[total : total + len(x), 1] = y
            total += len(x)
        print(src.name, "cumulative ground points", total, flush=True)
    if total != GROUND or np.count_nonzero(counts) != GROUND_CELLS:
        raise ValueError("Input does not match the four reference sheets")
    return files, counts.reshape(H, W)


def command(args, work, *, stdout=None):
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


def dem_commands(files, region=None, *, indices=False):
    xmin, xmax, ymin, ymax = region if region is not None else (XMIN, XMAX, YMIN, YMAX)
    return [
        [
            "gmt",
            "triangulate",
            *files,
            "-i1,2,3",
            "-Gground.grd",
            f"-I{STEP}",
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
            "EPSG:6677",
            "-a_nodata",
            "-9999",
            "ground.grd",
            "ground.vrt",
        ],
        ["gdalbuildvrt", "mosaic.vrt", "ground.vrt"],
        [
            "gdalwarp",
            "-t_srs",
            "EPSG:6677",
            "-tr",
            str(STEP),
            str(STEP),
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


def build_dem(sources, work):
    xy_cm = np.empty((GROUND, 2), dtype=np.int32)
    files, counts = extract(sources, work, xy_cm)
    np.save(work / "counts.npy", counts)
    cmds = dem_commands(files, indices=True)
    (work / "commands.json").write_text(json.dumps(cmds, indent=2), encoding="utf-8")
    indices = work / "triangles.bin"
    with indices.open("xb") as stream:
        command(cmds[0], work, stdout=stream)
    nodes = edge_nodes(indices, xy_cm, W, H, int(STEP * 100))
    np.save(work / "edge_nodes.npy", nodes)
    for args in cmds[1:]:
        command(args, work)
    return counts


def surface_pipeline(files, dst):
    readers = [
        {"default_srs": "EPSG:6677", "type": "readers.las", "filename": str(f), "tag": f"g{i}"}
        for i, f in enumerate(files)
    ]
    return readers + [
        {
            "type": "filters.expression",
            "inputs": [reader["tag"] for reader in readers],
            "expression": "Classification != 7 && Classification != 18 && Withheld == 0",
        },
        {
            "type": "writers.gdal",
            "output_type": "max",
            "window_size": 0,
            "binmode": True,
            "filename": str(dst),
            "data_type": "float32",
            "resolution": STEP,
            "origin_x": XMIN,
            "origin_y": YMIN,
            "width": W,
            "height": H,
            "nodata": NODATA,
        },
    ]


def build_surface(sources, work, pdal):
    files = [sources[n] for n in sorted(SHEETS)]
    dst = work / "dsm.tif"
    steps = surface_pipeline(files, dst)
    subprocess.run(
        [pdal, "pipeline", "--stream", "--stdin"], input=json.dumps(steps), text=True, check=True
    )
    return dst


def cog(
    path,
    data,
    transform,
    nodata=NODATA,
    *,
    source="Saitama Prefecture, mountainous area point cloud, 09jc521-524",
    processing="GMT triangulate (DEM), PDAL cell max (DSM), 0.5 m",
):
    path.parent.mkdir(exist_ok=True, parents=True)
    a = np.where(np.isfinite(data), data, nodata) if data.dtype.kind == "f" else data
    with rasterio.open(
        path,
        "w",
        driver="COG",
        width=a.shape[1],
        height=a.shape[0],
        count=1,
        crs="EPSG:6677",
        transform=transform,
        dtype=a.dtype,
        nodata=nodata,
        compress="DEFLATE",
        blocksize=512,
        predictor="YES",
        overview_resampling="AVERAGE" if data.dtype.kind == "f" else "NEAREST",
    ) as ds:
        ds.write(a, 1)
        ds.update_tags(SOURCE=source, PROCESSING=processing, TIN_MAX_EDGE="unlimited")
    with rasterio.open(path) as ds:
        if ds.transform != transform or ds.crs.to_epsg() != 6677 or ds.nodata != nodata:
            raise ValueError(f"Grid mismatch: {path}")
        np.testing.assert_array_equal(ds.read(1), a)


def export(work, surface, out):
    counts = np.load(work / "counts.npy")
    with rasterio.open(work / "dem_gmt.tif") as ds:
        if ds.res != (STEP, STEP) or ds.crs.to_epsg() != 6677 or ds.nodata != NODATA:
            raise ValueError("Unexpected GMT/GDAL output")
        z = ds.read(1, masked=True).filled(np.nan)
        transform = ds.transform
        left, top = (~transform) * (XMIN, YMAX)
        pads = (top, ds.height - H - top, left, ds.width - W - left)
        if not all(v in (0, 1) for v in pads):
            raise ValueError(f"Unexpected -tap alignment: {pads}")
        pad = np.array(pads, dtype=int).reshape(2, 2)
    with rasterio.open(surface) as ds:
        if (
            ds.transform != TRANSFORM
            or ds.shape != (H, W)
            or ds.crs.to_epsg() != 6677
            or ds.nodata != NODATA
        ):
            raise ValueError("Unexpected DSM")
        dsm = ds.read(1, masked=True).filled(np.nan)
    # Keep the exact GDAL -tap extent without resampling the cell maxima.
    dsm = np.pad(dsm, pad, constant_values=np.nan)
    counts = np.pad(counts, pad, constant_values=0)
    valid = np.isfinite(z)
    covered = np.isfinite(dsm)
    common = valid & covered
    if not valid.any() or counts.sum() != GROUND or covered.sum() != 22_530_597:
        raise ValueError("Unexpected Saitama coverage")
    out.mkdir(exist_ok=False, parents=True)
    cog(out / "dem/dem_gmt.tif", z, transform)
    cog(out / "dsm/dsm.tif", dsm, transform)
    cog(out / "qa/ground_count.tif", counts, transform, None)
    edge = edge_cells(np.load(work / "edge_nodes.npy"), pad, valid)
    cog(
        out / "qa/tin_edge.tif",
        edge,
        transform,
        255,
        processing="GMT TIN circumcircle reaches the grid boundary (1 = inspect, 0 = unmarked)",
    )
    status = np.where(valid, np.where(counts > 0, 1, 2), 0).astype("uint8")
    cog(out / "qa/dem_status.tif", status, transform, 255)
    cog(
        out / "qa/dem_without_dsm.tif",
        np.where(valid, ~covered, 255).astype("uint8"),
        transform,
        255,
    )
    cog(out / "qa/dsm_minus_dem.tif", dsm - z, transform)
    reverse = np.where(common, z > dsm, 255).astype("uint8")
    cog(out / "qa/dem_above_dsm.tif", reverse, transform, 255)
    gaps = z[reverse == 1] - dsm[reverse == 1]
    above_1m_no_ground = int(np.count_nonzero(common & (z - dsm > 1) & (counts == 0)))
    results = {
        "method": "gmt triangulate",
        "resolution_m": STEP,
        "max_edge_m": None,
        "ground_points": GROUND,
        "width": z.shape[1],
        "height": z.shape[0],
        "left": transform.c,
        "top": transform.f,
        "valid": int(valid.sum()),
        "ground": int((counts > 0).sum()),
        "tin_edge_cells": int((edge == 1).sum()),
        "common": int(common.sum()),
        "dsm": int(covered.sum()),
        "above": len(gaps),
        "outside_dsm": int((valid & ~covered).sum()),
        "dsm_only": int((covered & ~valid).sum()),
        "above_p95_m": round(float(np.percentile(gaps, 95)), 4),
        "above_max_m": round(float(gaps.max()), 4),
        "above_1m": int((gaps > 1).sum()),
        "above_1m_no_ground": above_1m_no_ground,
        "min_m": float(np.nanmin(z)),
        "max_m": float(np.nanmax(z)),
        "sites": {},
    }
    for name, (x, y) in SITES.items():
        col, row = map(int, (~transform) * (x, y + 100))
        window = np.s_[row : row + 200, col : col + 200]
        results["sites"][name] = {
            "tin": int(valid[window].sum()),
            "dsm": int(covered[window].sum()),
            "above": int((reverse[window] == 1).sum()),
        }
    summary = json.dumps(results, indent=2, allow_nan=False)
    (out / "qa/summary.json").write_text(summary + "\n", encoding="utf-8")
    (out / "qa/dem_commands.json").write_bytes((work / "commands.json").read_bytes())
    (out / "qa/gmt.log").write_bytes((work / "gmt.log").read_bytes())
    print(summary)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "folder", type=Path, help="09jc521〜524 の LAS / LAZ を含むフォルダ（混在可）"
    )
    parser.add_argument("-o", "--out", type=Path, default=Path("output/saitama_gmt_05m"))
    parser.add_argument("--pdal", default=os.getenv("PDAL_EXE", "pdal"))
    args = parser.parse_args()
    if args.out.exists() or args.out.resolve().is_relative_to(args.folder.resolve()):
        parser.error("Choose a new output directory outside the input directory.")
    try:
        sources = resolve_sheets(args.folder)
        with tempfile.TemporaryDirectory(prefix="saitama_gmt_") as tmp:
            work = Path(tmp)
            build_dem(sources, work)
            surface = build_surface(sources, work, args.pdal)
            export(work, surface, args.out)
    except (ValueError, OSError, laspy.errors.LaspyException) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
