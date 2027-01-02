"""同じ XY に異なる標高がある地盤点を、出力区画ごとに点検する。"""

import csv
from dataclasses import dataclass

import numpy as np


@dataclass
class DuplicateXY:
    groups: int
    extra_points: int
    # One row per conflicting XY. Columns are x, y, minimum z, maximum z and count.
    conflicts: np.ndarray
    # Only repeated points need a lookup when streaming the data in its original order.
    changes: dict

    def summary(self):
        span = self.conflicts[:, 3] - self.conflicts[:, 2]
        return {
            "repeated_xy": self.groups,
            "extra_points": self.extra_points,
            "conflicting_xy": len(span),
            "max_input_range_m": float(span.max(initial=0)),
        }

    def write(self, path):
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w", encoding="utf-8", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(["x_m", "y_m", "min_z_m", "max_z_m", "ground_points"])
            for x, y, low, high, count in self.conflicts:
                writer.writerow([x, y, low, high, int(count)])


def inspect_xy(fragments):
    """Check exact Float64 XY as supplied to GMT, never rounded pixel identifiers.

    Equal XY belong to the same half-open block, even across LAS files. Only the
    current block is sorted. Keep sparse corrections indexed by original fragment
    and row, so a change in the set of neighbouring blocks cannot change a tie.
    """
    fragments = list(fragments)
    total = sum(part.rows for part in fragments)
    empty = DuplicateXY(0, 0, np.empty((0, 5)), {})
    if total < 2:
        return empty
    xyz = np.empty((3, total), dtype=np.float64)
    offset = 0
    for part in fragments:
        xyz[:, offset : offset + part.rows] = part.read()[:, :3].T
        offset += part.rows
    x, y, z = xyz
    order = np.lexsort((y, x))
    equal = x[order[1:]] == x[order[:-1]]
    equal &= y[order[1:]] == y[order[:-1]]
    if not equal.any():
        return empty

    # Find adjacent runs of two or more points, including the first and last runs.
    edges = np.diff(np.pad(equal.astype(np.int8), 1))
    starts, stops = np.flatnonzero(edges == 1), np.flatnonzero(edges == -1) + 1
    counts = stops - starts
    repeated = np.zeros(total, dtype=bool)
    repeated[:-1] |= equal
    repeated[1:] |= equal
    ids = order[repeated]
    offsets = np.cumsum(counts) - counts
    heights = z[ids]
    low = np.minimum.reduceat(heights, offsets)
    high = np.maximum.reduceat(heights, offsets)
    conflict = low != high
    first = ids[offsets[conflict]]
    rows = np.column_stack((x[first], y[first], low[conflict], high[conflict], counts[conflict]))
    result = DuplicateXY(len(starts), int(equal.sum()), rows, {})
    if not len(rows):
        return result

    ids = ids[np.repeat(conflict, counts)]
    groups = np.repeat(np.arange(len(rows)), counts[conflict])
    by_row = np.argsort(ids)
    ids, groups = ids[by_row], groups[by_row]
    offset = 0
    start = 0
    for part in fragments:
        end = np.searchsorted(ids, offset + part.rows)
        if start != end:
            local = ids[start:end] - offset
            result.changes[part] = local, rows[groups[start:end], 2:4]
        offset += part.rows
        start = end
    return result


def read_ground(part, changes, mode):
    """Preserve all rows, including identical XY, and adjust only the Z sent to GMT."""
    data = part.read()
    if mode == "range":
        data[:, 2] = 0
    if part in changes:
        rows, limits = changes[part]
        low, high = limits.T
        if mode == "range":
            data[rows, 2] = high - low
        elif mode == "min":
            data[rows, 2] = low
        elif mode == "max":
            data[rows, 2] = high
        else:
            raise ValueError(f"未知の同一座標の処理方法です: {mode}")
    return data
