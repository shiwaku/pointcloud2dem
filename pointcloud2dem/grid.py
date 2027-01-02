"""半開区間の整数セルで区画を管理し、同じ点を複数の成果に集計しない。"""

from collections import defaultdict
from dataclasses import dataclass
from itertools import groupby, product
from pathlib import Path

import laspy
import numpy as np
from rasterio.transform import from_origin

from .cloud import CHUNK, indices, scaled
from .duplicates import inspect_xy, read_ground


@dataclass(frozen=True)
class Grid:
    west: int
    south: int
    east: int
    north: int
    step: float
    crs: str

    @property
    def shape(self):
        return self.north - self.south, self.east - self.west

    @property
    def transform(self):
        return from_origin(self.west * self.step, self.north * self.step, self.step, self.step)

    def metadata(self):
        height, width = self.shape
        return {
            "crs": self.crs,
            "width": width,
            "height": height,
            "transform": list(self.transform)[:6],
        }


class Layout:
    def __init__(self, records, step, block, name, margin=0):
        self.records = records
        xs, ys, xe, ye = zip(*(r["extent"] for r in records), strict=True)
        main = self.core = Grid(min(xs), min(ys), max(xe), max(ye), step, records[0]["crs"])
        self.width, self.height = block or main.shape[::-1]
        self.name = name
        self.files = {}
        self.tiles = {}
        # A file may span blocks, and a single block may read several files.
        for i, info in enumerate(records):
            w, s, e, n = info["extent"]
            rows = range((main.north - n) // self.height, (main.north - s - 1) // self.height + 1)
            cols = range((w - main.west) // self.width, (e - main.west - 1) // self.width + 1)
            for r, c in product(rows, cols):
                left, top = main.west + c * self.width, main.north - r * self.height
                self.files.setdefault((r, c), []).append(i)
                self.tiles[r, c] = Grid(
                    left,
                    max(top - self.height, main.south),
                    min(left + self.width, main.east),
                    top,
                    step,
                    main.crs,
                )

        # Only the outside of the entire survey can receive a NoData margin.
        # In particular, never insert a blank row or column along a shared edge.
        def footprint(tile):
            if not margin:
                return tile
            return Grid(
                tile.west - margin * (tile.west == main.west),
                tile.south - margin * (tile.south == main.south),
                tile.east + margin * (tile.east == main.east),
                tile.north + margin * (tile.north == main.north),
                step,
                main.crs,
            )

        self.grid = footprint(main)
        self.outputs = {k: footprint(tile) for k, tile in self.tiles.items()}

    def pad(self, key, data, fill):
        core, out = self.tiles[key], self.outputs[key]
        if core == out:
            return data
        widths = (
            (out.north - core.north, core.south - out.south),
            (core.west - out.west, out.east - core.east),
        )
        return np.pad(data, widths, constant_values=fill)

    def label(self, key):
        if len(self.tiles) == 1:
            return self.name
        return f"{self.name}_r{key[0]:05}_c{key[1]:05}"

    def dependencies(self, keys):
        idx = sorted({i for key in keys for i in self.files[key]})
        return [[self.records[i]["path"], self.records[i]["sha256"]] for i in idx]


def _groups(rows, cols, width, height, ncols):
    groups = (rows // height) * ncols + cols // width
    values = np.unique(groups)
    if len(values) == 1:
        yield divmod(int(values[0]), ncols), slice(None)
        return
    order = np.argsort(groups, kind="stable")
    offsets = np.searchsorted(groups[order], values)
    for key, ix in zip(values, np.split(order, offsets[1:]), strict=True):
        yield divmod(int(key), ncols), ix


@dataclass(frozen=True)
class Fragment:
    """A ground-point run from one LAS chunk, with source order on split chunks."""

    path: Path
    offset: int
    rows: int
    columns: int

    def read(self):
        return np.fromfile(
            self.path, dtype=np.float64, count=self.rows * self.columns, offset=self.offset
        ).reshape(self.rows, self.columns)


class Parts:
    """Stream the necessary points once per source block. Never concatenate all input LAS files."""

    def __init__(self, layout, selection, work):
        self.layout = layout
        self.selection = selection
        self.work = work
        self.built = {"ground": set(), "surface": set()}
        self.fragments = defaultdict(dict)
        self._duplicates = {}

    def path(self, key, kind):
        return self.work / f"{kind}-{key[0]}-{key[1]}.bin"

    def duplicates(self, key):
        if key not in self.built["ground"]:
            raise ValueError("点検する区画の地盤点が未処理です。")
        if key not in self._duplicates:
            self._duplicates[key] = inspect_xy(self.fragments[key].values())
        return self._duplicates[key]

    def ground_inputs(self, keys, folder, mode="keep"):
        """Preserve the input file and record order even through a cut across one LAS.

        GMT can choose a different valid triangulation for tied points in a
        different order. Merge only the selected runs, one LAS chunk at a time.
        """
        changes = {}
        chunks = defaultdict(list)
        for key in keys:
            if mode != "keep":
                changes.update(self.duplicates(key).changes)
            for seq, part in self.fragments[key].items():
                chunks[seq].append(part)
        ordered = [chunks[seq] for seq in sorted(chunks)]
        if mode == "range" and not changes:
            return []
        if not changes and all(len(parts) == 1 and parts[0].columns == 3 for parts in ordered):
            # Whole files in the right order can go straight to GMT.
            inputs = [path for path, _ in groupby(parts[0].path for parts in ordered)]
            if len(set(inputs)) == len(inputs):
                return inputs
        merged = folder / f"selected-{mode}.bin"
        with merged.open("wb") as stream:
            for parts in ordered:
                if len(parts) == 1:
                    data = read_ground(parts[0], changes, mode)
                else:
                    data = np.concatenate([read_ground(p, changes, mode) for p in parts])
                    data = data[np.argsort(data[:, 3])]
                np.ascontiguousarray(data[:, :3]).tofile(stream)
        return [merged]

    def build(self, ground, surface):
        ground = set(ground) - self.built["ground"]
        surface = set(surface) - self.built["surface"]
        targets = ground | surface
        if not targets:
            return
        layout = self.layout
        frame = layout.core
        ncols = (frame.shape[1] + layout.width - 1) // layout.width
        for key in ground:
            self.path(key, "ground").touch(exist_ok=False)
            self.path(key, "counts").touch(exist_ok=False)
        for key in surface:
            self.path(key, "surface").touch(exist_ok=False)
        for i in sorted({i for key in targets for i in layout.files[key]}):
            path = layout.records[i]["path"]
            with laspy.open(path) as src:
                for chunk_id, chunk in enumerate(src.chunk_iterator(CHUNK)):
                    _, g, s = self.selection.masks(chunk)
                    x, y = indices(chunk, src.header, frame.step)
                    cols, rows = x - frame.west, frame.north - 1 - y
                    for key, ix in _groups(rows, cols, layout.width, layout.height, ncols):
                        if key in ground and g[ix].any():
                            chosen = chunk[ix][g[ix]]
                            xyz = np.column_stack(
                                [
                                    scaled(a, src.header.scales[i], src.header.offsets[i])
                                    for i, a in enumerate((chosen.X, chosen.Y, chosen.Z))
                                ]
                            )
                            if not isinstance(ix, slice):
                                # This chunk crosses a block boundary. Preserve the
                                # original row ID to merge it with its neighbours.
                                xyz = np.column_stack((xyz, ix[g[ix]]))
                            ground_path = self.path(key, "ground")
                            with ground_path.open("ab") as stream:
                                self.fragments[key][i, chunk_id] = Fragment(
                                    ground_path, stream.tell(), *xyz.shape
                                )
                                xyz.astype(np.float64, copy=False).tofile(stream)
                            # Use the exact LAS integer bins, even at fractional step boundaries.
                            rr = rows[ix][g[ix]] % layout.height
                            cc = cols[ix][g[ix]] % layout.width
                            with self.path(key, "counts").open("ab") as stream:
                                (rr * layout.tiles[key].shape[1] + cc).tofile(stream)
                        if key in surface and s[ix].any():
                            # Store only the cell and its local maximum per input chunk.
                            tile = layout.tiles[key]
                            rr, cc = (
                                rows[ix][s[ix]] % layout.height,
                                cols[ix][s[ix]] % layout.width,
                            )
                            cells = rr * tile.shape[1] + cc
                            z = chunk.Z[ix][s[ix]] * src.header.scales[2] + src.header.offsets[2]
                            order = np.argsort(cells, kind="stable")
                            ids, offsets = np.unique(cells[order], return_index=True)
                            values = np.maximum.reduceat(z[order], offsets)
                            with self.path(key, "surface").open("ab") as stream:
                                np.column_stack((ids, values)).tofile(stream)
        self.built["ground"].update(ground)
        self.built["surface"].update(surface)

    def maximum(self, key):
        data = np.full(self.layout.tiles[key].shape, -np.inf, dtype="float32")
        with self.path(key, "surface").open("rb") as stream:
            while (records := np.fromfile(stream, dtype=np.float64, count=2 * CHUNK)).size:
                ids, z = records.reshape(-1, 2).T
                np.maximum.at(data.ravel(), ids.astype(np.int64), z)
        data[~np.isfinite(data)] = np.nan
        return data

    def counts(self, key):
        tile = self.layout.tiles[key]
        data = np.zeros(tile.shape, dtype=np.uint32)
        with self.path(key, "counts").open("rb") as stream:
            while (records := np.fromfile(stream, dtype=np.int64, count=CHUNK)).size:
                np.add.at(data.ravel(), records, 1)
        return data
