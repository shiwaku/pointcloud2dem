"""区画の担当範囲を保ち、共有格子点に差が残る区画の参照範囲だけを広げる。"""

from dataclasses import dataclass
from itertools import product

import numpy as np

NODATA = -9999
TOLERANCE = 0.0001
Key = tuple[int, int]


def compare(reference, candidate):
    if reference.shape != candidate.shape:
        raise ValueError("比較する格子の寸法が異なります。")
    if not np.isfinite(reference).all() or not np.isfinite(candidate).all():
        raise ValueError("標高に非有限値があります。")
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


@dataclass
class Sample:
    """Retain only the four node sequences, not the interior of each grid."""

    north: np.ndarray
    east: np.ndarray
    south: np.ndarray
    west: np.ndarray
    reference: dict | None = None

    @classmethod
    def from_nodes(cls, nodes, reference=None):
        if nodes.ndim != 2 or min(nodes.shape) < 2:
            raise ValueError("担当範囲には最低 1 セルが必要です。")
        return cls(
            nodes[0].copy(), nodes[:, -1].copy(), nodes[-1].copy(), nodes[:, 0].copy(), reference
        )


def shared(samples):
    """Compare coincident nodes. Diagonals matter even if both side neighbours are absent."""
    for key, a in sorted(samples.items()):
        r, c = key
        for other, side, target in (
            ((r, c + 1), a.east, "west"),
            ((r + 1, c), a.south, "north"),
        ):
            if other in samples:
                yield key, other, compare(side, getattr(samples[other], target))
        for dc, end, start in ((1, -1, 0), (-1, 0, -1)):
            other = (r + 1, c + dc)
            if other in samples:
                yield key, other, compare(a.south[[end]], samples[other].north[[start]])


def neighborhood(key, keys, radius):
    r, c = key
    return tuple(
        k
        for k in product(range(r - radius, r + radius + 1), range(c - radius, c + radius + 1))
        if k in keys
    )


def refine(keys, produce, *, label=str, start=1, limit=2, initial=None):
    """Run a bounded local comparison, optionally including independent reference checks.

    produce(targets, sources) returns a Sample for each target. Targets with the
    same sources can share a triangulation. A retry never moves any output cell.
    """
    ordered = tuple(sorted(keys))
    keys = set(ordered)
    if not keys or len(keys) != len(ordered):
        raise ValueError("出力区画が空または重複しています。")
    if not 0 <= start <= limit:
        raise ValueError("参照範囲の上限が初期値を下回っています。")
    # A larger radius cannot add anything beyond the extent of the layout.
    rows, cols = zip(*ordered, strict=True)
    span = max(max(rows) - min(rows), max(cols) - min(cols))
    limit = min(limit, span)
    radii = {k: min(max(start, (initial or {}).get(k, start)), limit) for k in ordered}
    pending = set(keys)
    samples, rounds = {}, []
    while pending:
        groups = {}
        for k in sorted(pending):
            sources = neighborhood(k, keys, radii[k])
            groups.setdefault(sources, []).append(k)
        for sources, targets in groups.items():
            batch = produce(tuple(targets), sources)
            if set(batch) != set(targets):
                raise ValueError("処理結果と担当区画が一致しません。")
            samples.update(batch)
        failed = set()
        errors = {}
        sides = corners = 0
        for a, b, stats in shared(samples):
            if a[0] == b[0] or a[1] == b[1]:
                sides += 1
            else:
                corners += 1
            if differs(stats):
                failed.update((a, b))
                errors[f"{label(a)}/{label(b)}"] = stats
        checks = {k: s.reference for k, s in samples.items() if s.reference is not None}
        if checks and set(checks) != keys:
            raise ValueError("一括比較の結果が一部の区画で欠けています。")
        mismatch = {label(k): v for k, v in checks.items() if differs(v)}
        failed.update(k for k, v in checks.items() if differs(v))
        rounds.append(
            {
                "processed": {label(k): radii[k] for k in sorted(pending)},
                "edge_errors": errors,
                "reference_errors": mismatch,
            }
        )
        pending = set()
        for k in failed:
            previous = neighborhood(k, keys, radii[k])
            for radius in range(radii[k] + 1, limit + 1):
                if neighborhood(k, keys, radius) != previous:
                    radii[k] = radius
                    pending.add(k)
                    break

    result = {
        "passed": not failed,
        "scope": "all_cells" if checks else "shared_nodes_only",
        "sides": sides,
        "corners": corners,
        "rounds": rounds,
        "unresolved": [label(k) for k in sorted(failed)],
        "reason": "参照範囲の上限に達したか、追加できる入力図郭がありません。" if failed else None,
        "sources": {label(k): [label(s) for s in neighborhood(k, keys, radii[k])] for k in ordered},
    }
    if checks:
        result["final"] = {
            k: sum(s[k] for s in checks.values()) for k in ("cells", "lost", "extra", "changed")
        }
        result["final"]["max_abs_m"] = max(s["max_abs_m"] for s in checks.values())
    return result
