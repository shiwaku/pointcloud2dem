"""Cover adaptive TIN windows without relying on any named real-world input."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np
import rasterio

from pointcloud2dem.partition import NODATA, Sample, compare, neighborhood, refine
from validation import gmt_layout as layout
from validation import gmt_seams as g


def sample(value=0, *, check=False):
    nodes = np.zeros((3, 3), dtype=np.float32)
    nodes[1, 1] = value
    stats = compare(np.zeros_like(nodes), nodes) if check else None
    return Sample.from_nodes(nodes, stats)


class PartitionTests(unittest.TestCase):
    def test_corner_only_connections_and_missing_sources(self):
        keys = {(0, 0), (1, 1), (2, 0), (4, 5)}
        self.assertEqual(neighborhood((1, 1), keys, 1), ((0, 0), (1, 1), (2, 0)))

        def produce(targets, sources):
            nodes = np.full((3, 3), NODATA if sources == ((1, 1),) else 0)
            return {key: Sample.from_nodes(nodes) for key in targets}

        report = refine(keys, produce, start=0, limit=1)
        self.assertTrue(report["passed"])
        self.assertEqual(report["scope"], "shared_nodes_only")
        self.assertEqual((report["sides"], report["corners"]), (0, 2))
        self.assertEqual(len(report["rounds"][0]["edge_errors"]), 2)
        self.assertNotIn("(4, 5)", report["rounds"][1]["processed"])

    def test_retry_both_sides_then_check_remaining_edges(self):
        keys = [(0, 0), (0, 1), (0, 2), (0, 3)]

        def produce(targets, sources):
            result = {}
            for key in targets:
                z = np.zeros((2, 3))
                if key == (0, 0) and len(sources) == 1:
                    z[:, -1] = 4
                if key == (0, 1) and len(sources) == 3:
                    z[:, -1] = NODATA
                result[key] = Sample.from_nodes(z)
            return result

        report = refine(keys, produce, start=0, limit=2)
        self.assertTrue(report["passed"])
        self.assertEqual([len(r["edge_errors"]) for r in report["rounds"]], [1, 1, 0])
        self.assertEqual(set(report["rounds"][2]["processed"]), {"(0, 1)", "(0, 2)"})
        self.assertNotIn("(0, 3)", report["rounds"][1]["processed"])

    def test_matching_edges_do_not_certify_interiors(self):
        keys = [(0, 0), (0, 1)]

        def produce(targets, sources):
            return {k: sample(2, check=True) for k in targets}

        report = refine(keys, produce, start=0, limit=1)
        self.assertFalse(report["passed"])
        self.assertEqual(report["scope"], "all_cells")
        self.assertEqual(report["rounds"][-1]["edge_errors"], {})
        self.assertEqual(report["unresolved"], list(map(str, keys)))
        self.assertTrue(report["reason"])
        with self.assertRaises(ValueError):
            refine(keys * 2, produce)
        with self.assertRaises(ValueError):
            refine(keys, lambda *_: {})

    def test_gmt_uses_fixed_footprints_around_a_hole_and_stops_on_failure(self):
        with (
            tempfile.TemporaryDirectory() as td,
            patch.multiple(g, WEST=0, NORTH=6, WIDTH=2, HEIGHT=2, COLS=4, ROWS=4),
        ):
            root = Path(td).resolve()
            keys = [(r, c) for r in range(3) for c in range(3) if (r, c) not in {(1, 1), (0, 2)}]
            for limit in (0, 2):
                work = root / str(limit)
                (work / "ground").mkdir(parents=True)
                for key in keys:
                    west, east, south, north = g.region(key, 0)
                    points = [
                        (x, y)
                        for x in (west + 0.25, east - 0.25)
                        for y in (south + 0.25, north - 0.25)
                    ]
                    (work / "ground" / f"{g.name(key)}_grd.txt").write_text(
                        "".join(f"{i},{x},{y},{100 + x + y}\n" for i, (x, y) in enumerate(points)),
                        encoding="ascii",
                    )
                out = root / f"out-{limit}"
                report = layout.run(work, keys, out, reference=True, start=0, limit=limit)
                self.assertTrue((out / "qa/summary.json").is_file())
                if limit == 0:
                    self.assertFalse(report["passed"])
                    self.assertFalse((out / "dem").exists())
                    continue
                self.assertTrue(report["passed"])
                self.assertEqual(report["final"]["cells"], len(keys) * 16)
                self.assertEqual(len(list((out / "dem").glob("*.tif"))), len(keys))
                owners = np.zeros((12, 12), dtype=int)
                for r, c in keys:
                    with rasterio.open(out / "dem" / f"{g.name((r, c))}.tif") as src:
                        self.assertEqual(src.shape, (4, 4))
                        self.assertEqual((src.bounds.left, src.bounds.top), (2 * c, 6 - 2 * r))
                        owners[r * 4 : r * 4 + 4, c * 4 : c * 4 + 4] += 1
                self.assertEqual(int(owners.sum()), 112)
                self.assertEqual(owners.max(), 1)
                self.assertEqual(owners[4:8, 4:8].sum(), 0)
