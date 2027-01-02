"""東京 20 図郭の外周と、指定した図郭を除いた配置で GMT 分割処理を検証する。"""

import argparse
import json
from pathlib import Path

from rasterio.transform import from_origin

from pointcloud2dem.partition import TOLERANCE, Sample, compare, refine
from pointcloud2dem.workspace import workspace

from . import gmt_seams as g


def envelope(keys):
    boxes = [g.region(k, 0) for k in keys]
    return tuple(
        f(axis) for f, axis in zip((min, max, min, max), zip(*boxes, strict=True), strict=True)
    )


def run(work, keys, out, *, reference=False, start=1, limit=2):
    """One rectangular, unshifted, half-open output footprint per present source sheet."""
    keys = tuple(sorted(keys))
    if not keys or not set(keys) <= set(g.SHEETS) or len(keys) != len(set(keys)):
        raise ValueError("東京の検証用図郭を重複なく指定してください。")
    if out.exists():
        raise FileExistsError(out)
    if reference:
        g.run_tin(work, work / "reference", keys, envelope(keys))
    folders, checks = {}, {}
    jobs = 0

    def produce(targets, sources):
        nonlocal jobs
        jobs += 1
        folder = work / f"job-{jobs:04}"
        g.run_tin(work, folder, sources, envelope(targets))
        batch = {}
        for key in targets:
            bounds = g.region(key, 0)
            folders[key] = folder
            data = g.read_grid(folder, bounds)
            if reference:
                checks[key] = compare(g.read_grid(work / "reference", bounds), data)
            batch[key] = Sample.from_nodes(g.read_grid(folder, bounds, nodes=True), checks.get(key))
        return batch

    report = refine(keys, produce, label=g.name, start=start, limit=limit)
    report.update(
        resolution_m=g.STEP,
        tolerance_m=TOLERANCE,
        cells=len(keys) * g.COLS * g.ROWS,
        excluded=[g.name(k) for k in g.SHEETS if k not in keys],
        interpolations=jobs,
    )
    stage = work / "result"
    (stage / "qa").mkdir(parents=True)
    (stage / "qa/summary.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8"
    )
    if report["passed"]:
        for key in keys:
            bounds = g.region(key, 0)
            g.cog(
                stage / "dem" / f"{g.name(key)}.tif",
                g.read_grid(folders[key], bounds),
                from_origin(bounds[0], bounds[3], g.STEP, g.STEP),
                source="Tokyo Metropolitan Government, point cloud of the 23 wards",
                processing="GMT triangulate, Class 2, adaptive neighbouring sheets, 0.5 m",
            )
    if out.exists():
        raise FileExistsError(out)
    stage.rename(out)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("-o", "--out", type=Path, required=True)
    parser.add_argument("--omit", action="append", choices=list(map(g.name, g.SHEETS)), default=[])
    parser.add_argument(
        "--reference", action="store_true", help="同じ入力の一括 DEM と全画素を照合"
    )
    parser.add_argument("--start-radius", type=int, default=1)
    parser.add_argument("--max-radius", type=int, default=2)
    args = parser.parse_args()
    out = args.out.resolve()
    if out.exists() or out.is_relative_to(args.folder.resolve()):
        parser.error("入力フォルダの外に新しい出力先を指定してください。")
    keys = tuple(k for k in g.SHEETS if g.name(k) not in args.omit)
    if not keys or not 0 <= args.start_radius <= args.max_radius:
        parser.error("対象図郭と参照範囲の設定を確認してください。")
    out.parent.mkdir(exist_ok=True, parents=True)
    with workspace(out.parent, ".layout-") as tmp:
        work = Path(tmp)
        g.extract(args.folder, work / "ground", keys)
        report = run(
            work,
            keys,
            out,
            reference=args.reference,
            start=args.start_radius,
            limit=args.max_radius,
        )
    print(out / "qa/summary.json")
    if not report["passed"]:
        parser.exit(1, f"不一致が残ったため DEM は出力しませんでした。{report['unresolved']}\n")


if __name__ == "__main__":
    main()
