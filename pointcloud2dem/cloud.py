"""Classified LAS/LAZ inspection, class selection and exact cell assignment."""

import hashlib
from dataclasses import dataclass
from fractions import Fraction
from math import lcm
from pathlib import Path

import laspy
import numpy as np
import pyproj
from pyproj import CRS

from .catalog import digest
from .partition import NODATA

CHUNK = 500_000


@dataclass(frozen=True)
class Selection:
    ground: tuple[int, ...] = (2,)
    exclude: tuple[int, ...] = (7, 18)
    surface: tuple[int, ...] | None = None

    def __post_init__(self):
        if not self.ground or self.surface == ():
            raise ValueError("採用するクラスを 1 つ以上指定してください。")
        if set(self.exclude).intersection(self.ground + (self.surface or ())):
            raise ValueError("採用クラスと除外クラスが重複しています。")
        if any(not 0 <= k <= 255 for k in self.ground + self.exclude + (self.surface or ())):
            raise ValueError("クラスは 0〜255 の整数で指定してください。")

    def masks(self, block):
        codes = np.asarray(block.classification)
        keep = ~np.asarray(block.withheld, dtype=bool) & ~np.isin(codes, self.exclude)
        ground = keep & np.isin(codes, self.ground)
        surface = keep if self.surface is None else keep & np.isin(codes, self.surface)
        return keep, ground, surface


def inputs(paths):
    """Resolve aliases before opening any output. Refuse ambiguous duplicate records."""
    found = {}
    ids = {}
    for path in paths:
        path = Path(path).resolve()
        files = (
            sorted(
                f for f in path.rglob("*") if f.is_file() and f.suffix.lower() in {".las", ".laz"}
            )
            if path.is_dir()
            else [path]
        )
        if not files:
            raise ValueError(f"LAS・LAZ がありません: {path}")
        for f in files:
            if not f.is_file() or f.suffix.lower() not in {".las", ".laz"}:
                raise ValueError(f"LAS または LAZ を指定してください: {f}")
            sha = digest(f)
            if sha in ids:
                raise ValueError(f"点群の内容が重複しています: {ids[sha]} / {f}")
            ids[sha] = f
            found[f.resolve()] = sha
    if not found:
        raise ValueError("処理対象の点群がありません。")
    # A directory is sorted above, but repeated -i options define the file
    # order. Delaunay triangulations need not be unique for tied coordinates.
    return found


def cell_index(raw, scale, offset, step):
    """Floor LAS integer coordinates exactly, including negative cell boundaries."""
    a = Fraction(str(scale)) / Fraction(str(step))
    b = Fraction(str(offset)) / Fraction(str(step))
    divisor = lcm(a.denominator, b.denominator)
    multiplier = a.numerator * (divisor // a.denominator)
    origin = b.numerator * (divisor // b.denominator)
    dtype = (
        np.int64 if (2**31 * abs(multiplier) + abs(origin) < 2**63 and divisor < 2**63) else object
    )
    return ((raw.astype(dtype) * multiplier + origin) // divisor).astype(np.int64)


def scaled(raw, scale, offset):
    """Round decimal LAS coordinates to Float64 once, as for GMT decimal text."""
    a, b = Fraction(str(scale)), Fraction(str(offset))
    divisor = lcm(a.denominator, b.denominator)
    multiplier = a.numerator * (divisor // a.denominator)
    origin = b.numerator * (divisor // b.denominator)
    if 2**31 * abs(multiplier) + abs(origin) <= 2**53 and divisor <= 2**53:
        return (raw.astype(np.int64) * multiplier + origin) / divisor
    return np.fromiter(
        ((int(v) * multiplier + origin) / divisor for v in raw), dtype=np.float64, count=len(raw)
    )


def indices(block, header, step):
    return tuple(
        cell_index(raw, header.scales[i], header.offsets[i], step)
        for i, raw in enumerate((block.X, block.Y))
    )


def coordinates(header, supplied):
    parsed = header.parse_crs()
    vertical = None
    if parsed is not None and parsed.is_compound:
        parts = parsed.sub_crs_list
        vertical = next((part for part in parts if part.is_vertical), None)
        parsed = next((part for part in parts if part.is_projected or part.is_geographic), None)
    if parsed is None and supplied is None:
        raise ValueError("水平 CRS がありません。--epsg で指定してください。")
    if parsed is not None and supplied is not None and not parsed.to_2d().equals(supplied):
        raise ValueError(f"既知の CRS {parsed.name} と指定した CRS {supplied.name} が矛盾します。")
    crs = parsed if parsed is not None else supplied
    if not crs.is_projected or any(a.unit_conversion_factor != 1 for a in crs.axis_info):
        raise ValueError("メートル単位の投影座標系が必要です。")
    if vertical is not None and any(a.unit_conversion_factor != 1 for a in vertical.axis_info):
        raise ValueError("鉛直座標の単位がメートルではありません。")
    if vertical is not None:
        vertical = vertical.to_string()
    elif len(crs.axis_info) > 2:
        vertical = crs.to_string()
    return crs.to_2d(), vertical, parsed is None


class Occupancy:
    """Sparse bitmaps avoid allocating the bounding rectangle of distant returns."""

    def __init__(self):
        self.blocks = {}

    def add(self, x, y):
        if not len(x):
            return
        # One bitmap per 1,024 x 1,024 cell block.
        local = (y % 1024) * 1024 + x % 1024
        bx, by = x // 1024, y // 1024
        order = np.lexsort((bx, by))
        cut = (np.diff(bx[order]) != 0) | (np.diff(by[order]) != 0)
        for rows in np.split(order, np.flatnonzero(cut) + 1):
            i = rows[0]
            key = (int(bx[i]), int(by[i]))
            k = local[rows]
            block = self.blocks.setdefault(key, set())
            if isinstance(block, set):
                if len(block) + len(k) < 2048:
                    block.update(k.tolist())
                    continue
                if block:
                    k = np.concatenate((np.asarray(list(block)), k))
                block = self.blocks[key] = np.zeros(1024 * 1024 // 8, dtype=np.uint8)
            np.bitwise_or.at(block, k // 8, (1 << (k % 8)).astype("uint8"))

    def count(self):
        return sum(
            len(a) if isinstance(a, set) else int(np.unpackbits(a).sum())
            for a in self.blocks.values()
        )


def inspect_file(path, sha, step, selection, supplied):
    with laspy.open(path) as src:
        h = src.header
        if not h.point_count:
            raise ValueError("点数が 0 です。")
        if h.are_points_compressed != (path.suffix.lower() == ".laz"):
            raise ValueError("拡張子と圧縮形式が異なります。")
        if not np.isfinite([h.scales, h.offsets]).all() or (h.scales <= 0).any():
            raise ValueError("座標のスケールまたはオフセットが不正です。")
        crs, vertical, assumed = coordinates(h, supplied)
        classes = np.zeros(256, dtype=np.int64)
        total = ground = surface = excluded = withheld = 0
        lo, hi = np.full(3, 2**31, dtype=np.int64), np.full(3, -(2**31), dtype=np.int64)
        cells = Occupancy()
        # LAS and its lossless LAZ copy have different container hashes.
        records = hashlib.sha256()
        for value in (h.scales, h.offsets):
            records.update(np.asarray(value, dtype="<f8").tobytes())
        records.update(bytes([h.point_format.id]))
        for chunk in src.chunk_iterator(CHUNK):
            if not len(chunk):
                continue
            total += len(chunk)
            records.update(chunk.array.tobytes())
            classes += np.bincount(np.asarray(chunk.classification), minlength=256)
            for i, axis in enumerate((chunk.X, chunk.Y, chunk.Z)):
                lo[i], hi[i] = min(lo[i], axis.min()), max(hi[i], axis.max())
            keep, g, s = selection.masks(chunk)
            withheld += int(np.count_nonzero(chunk.withheld))
            excluded += len(chunk) - int(keep.sum())
            ground += int(g.sum())
            surface += int(s.sum())
            xy = indices(chunk[g], h, step)
            cells.add(*xy)
            z = (chunk.Z[g | s] * h.scales[2] + h.offsets[2]).astype("float32")
            if not np.isfinite(z).all() or (z == NODATA).any():
                raise ValueError("標高が NoData と衝突するか Float32 で表現できません。")
        if total != h.point_count:
            raise ValueError(f"ヘッダーと読み取り点数が異なります ({h.point_count} / {total})。")
        lower = lo * h.scales + h.offsets
        upper = hi * h.scales + h.offsets
        if not np.allclose([lower, upper], [h.mins, h.maxs], rtol=0, atol=h.scales / 2):
            raise ValueError("ヘッダーと実際の点群の範囲が一致しません。")
        limits = [
            int(cell_index(axis[i : i + 1], h.scales[i], h.offsets[i], step)[0])
            for axis in (lo, hi)
            for i in (0, 1)
        ]
        x0, y0, x1, y1 = limits
        occupied = cells.count()
        return {
            "path": str(path),
            "sha256": sha,
            "point_sha256": records.hexdigest(),
            "points": total,
            "min_xyz": lower.tolist(),
            "max_xyz": upper.tolist(),
            "scale": h.scales.tolist(),
            "offset": h.offsets.tolist(),
            "crs": crs.to_string(),
            "crs_assumed": assumed,
            "xy_unit": "m",
            "vertical_crs": vertical,
            "z_unit": "m" if vertical else "unknown (assumed m)",
            "classes": {str(i): int(n) for i, n in enumerate(classes) if n},
            "excluded": excluded,
            "withheld": withheld,
            "ground": ground,
            "surface": surface,
            "ground_cells": occupied,
            "ground_fraction": occupied / ((x1 - x0 + 1) * (y1 - y0 + 1)),
            "extent": [x0, y0, x1 + 1, y1 + 1],
        }


def inspect(paths, step, selection, epsg=None, *, previous=None):
    if not np.isfinite(step) or step <= 0:
        raise ValueError("格子間隔は正の有限値で指定してください。")
    supplied = CRS.from_epsg(epsg) if epsg else None
    signature = {
        "step": step,
        "epsg": epsg,
        "ground": list(selection.ground),
        "exclude": list(selection.exclude),
        "surface": list(selection.surface or ()),
        "laspy": laspy.__version__,
        "pyproj": pyproj.__version__,
        "algorithm": 2,
    }
    cached = {}
    if previous and previous.get("signature") == signature:
        cached = {r["path"]: r for r in previous["files"]}
    records = []
    for path, sha in inputs(paths).items():
        if str(path) in cached and cached[str(path)]["sha256"] == sha:
            records.append(cached[str(path)])
            continue
        try:
            record = inspect_file(path, sha, step, selection, supplied)
        except Exception as error:
            raise ValueError(f"点群を読み取れません: {path} ({error})") from error
        records.append(record)
    if (
        len({r["crs"] for r in records}) > 1
        or len({r["vertical_crs"] for r in records if r["vertical_crs"]}) > 1
    ):
        raise ValueError(
            "座標系が混在しています: "
            + ", ".join(f"{r['path']} ({r['crs']}, {r['vertical_crs']})" for r in records)
        )
    seen = {}
    for r in records:
        first = seen.setdefault(r["point_sha256"], r["path"])
        if first != r["path"]:
            raise ValueError(f"点群の内容が重複しています: {first} / {r['path']}")
    warnings = []
    if any(r["vertical_crs"] is None for r in records):
        warnings.append(
            "鉛直基準が不明な入力があります。Z をメートルと仮定し、変換せずに使用します。"
        )
    for r in records:
        if sum(r["classes"].get(k, 0) for k in ("0", "1")) * 2 >= r["points"]:
            warnings.append(f"未分類の点が半数以上です: {r['path']}")
    return {
        "signature": signature,
        "input_roots": [str(Path(path).resolve()) for path in paths],
        "files": records,
        "warnings": warnings,
        "no_ground": [r["path"] for r in records if not r["ground"]],
    }
