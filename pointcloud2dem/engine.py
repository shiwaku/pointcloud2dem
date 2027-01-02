"""Stream aligned products, check seams, and reuse verified work by product and block."""

import shutil
import subprocess
from pathlib import Path
from uuid import uuid4

import laspy
import numpy as np
import rasterio
import shapely
from rasterio.transform import array_bounds
from rasterio.windows import Window

from . import raster
from .catalog import boundary_source, check_grid, digest
from .clip import _inside, _windows
from .grid import Layout, Parts
from .n03 import select_boundary
from .partition import NODATA, TOLERANCE, Sample, compare, neighborhood, refine
from .state import save_json
from .tin import interpolate
from .workspace import workspace


def versions(products):
    tools = {
        "numpy": np.__version__,
        "laspy": laspy.__version__,
        "rasterio": rasterio.__version__,
        "gdal": rasterio.__gdal_version__,
        "algorithm": 2,
    }
    if "dem" in products:
        for cmd in ("gmt", "gdalwarp", "gdal_translate", "gdalbuildvrt"):
            result = subprocess.run([cmd, "--version"], capture_output=True, text=True, check=True)
            version = (result.stdout or result.stderr).strip()
            if not version:
                # Some GMT Windows bundles print no GDAL version. Track both
                # the executable and the adjacent library by content instead.
                exe = Path(shutil.which(cmd))
                version = {p.name: digest(p) for p in [exe, *exe.parent.glob("gdal*.dll")]}
            tools[cmd] = version
    return tools


class Run:
    def __init__(self, state, inspection, selection, settings):
        self.state = state
        self.layout = Layout(
            inspection["files"],
            settings["resolution"],
            settings["block_size"],
            settings["name"],
            settings["grid_margin"],
        )
        self.settings = settings
        self.selection = selection
        self.products = settings["products"]
        self.limit = settings["max_radius"]
        self.duplicate_mode = settings["duplicate_xy"]
        self.check_xy = settings["check_duplicate_xy"] and "dem" in self.products
        self.support = {}
        self.tools = versions(self.products)
        self.inspection = inspection
        self.clip_options = None
        self.boundary = None
        self.initial = {}
        self.seams = None
        self.reference = None

    def set_reference(self, path):
        if "dem" not in self.products:
            raise ValueError("一括 DEM との比較には DEM の作成を指定してください。")
        with rasterio.open(path) as src:
            check_grid(src, src)
            grid = self.layout.grid
            window = self._window(src, grid)
            if (
                src.crs != rasterio.crs.CRS.from_user_input(grid.crs)
                or not src.window_transform(window).almost_equals(grid.transform, precision=1e-8)
                or window.col_off < 0
                or window.row_off < 0
                or window.col_off + window.width > src.width
                or window.row_off + window.height > src.height
            ):
                raise ValueError("一括 DEM の座標系、格子または範囲が出力と合いません。")
        self.reference = {"path": str(path.resolve()), "sha256": digest(path)}

    @staticmethod
    def _window(src, tile):
        col, row = (~src.transform) * (tile.transform.c, tile.transform.f)
        return Window(round(col), round(row), tile.shape[1], tile.shape[0])

    def compare_reference(self, key, label):
        with rasterio.open(self.reference["path"]) as src:
            window = self._window(src, self.layout.outputs[key])
            expected = src.read(1, window=window, masked=True)
        if np.any((expected.data == NODATA) & ~np.ma.getmaskarray(expected)):
            raise ValueError("一括 DEM の有効値が出力の NoData と衝突します。")
        with rasterio.open(self.state.cache / f"dem/{label}.tif") as src:
            return compare(expected.filled(NODATA), src.read(1))

    def region(self, path, prefectures, municipalities, layer):
        grid = self.layout.grid
        signature = boundary_source(path)
        geom, meta = select_boundary(
            path,
            grid.crs,
            array_bounds(*grid.shape, grid.transform),
            prefectures=prefectures,
            municipalities=municipalities,
            layer=layer,
        )
        shapely.prepare(geom)
        self.boundary = geom
        self.clip_options = {
            "path": str(Path(path).resolve()),
            "layer": layer,
            "n03": meta,
            "n03_source": signature,
            "rule": "pixel center",
            "shapely": shapely.__version__,
        }
        self.boundary_path = path

    def name(self, key):
        return self.layout.label(key)

    def deps(self, key, product, sources):
        shared = {
            "grid": self.layout.outputs[key].metadata(),
            "inputs": self.layout.dependencies(sources),
            "exclude": list(self.selection.exclude),
            "tools": {
                k: v
                for k, v in self.tools.items()
                if product == "dem"
                or k not in ("gmt", "gdalwarp", "gdal_translate", "gdalbuildvrt")
            },
        }
        if self.layout.tiles[key] != self.layout.outputs[key]:
            shared["core"] = self.layout.tiles[key].metadata()
        if product == "dem":
            shared.update(
                classes=list(self.selection.ground),
                point_order="input" if len(self.layout.tiles) > 1 else None,
                sources=[self.name(s) for s in sources],
                radius=max(max(abs(k[0] - key[0]), abs(k[1] - key[1])) for k in sources),
            )
            if self.duplicate_mode != "keep":
                shared["duplicate_xy"] = self.duplicate_mode
        else:
            shared["classes"] = list(self.selection.surface or ())
        return shared

    def xy_dependencies(self, key, sources):
        deps = self.deps(key, "dem", sources)
        # Changing which height is chosen leaves the range and XY unchanged.
        deps.pop("duplicate_xy", None)
        deps.update(range_algorithm=1, tolerance_m=TOLERANCE)
        return deps

    def plan(self):
        state = self.state
        ground, surface = set(), set()
        for key in self.layout.tiles:
            label = self.name(key)
            for product in self.products:
                stage = f"{product}/{label}"
                group = (key,)
                if product == "dem":
                    old = state.records.get(stage, {}).get("dependencies", {})
                    # Previous versions also stored the retry limit. It changes
                    # which neighbours may be tried, not the current interpolation.
                    old.pop("limit", None)
                    radius = min(self.limit, max(1, old.get("radius", 1)))
                    self.initial[key] = radius
                    group = neighborhood(key, self.layout.tiles, radius)
                    if self.check_xy and state.plan(
                        f"duplicate-xy/{label}", self.xy_dependencies(key, group)
                    ):
                        ground.update(group)
                if state.plan(stage, self.deps(key, product, group)):
                    if product == "dem":
                        ground.update(group)
                    else:
                        surface.add(key)
        return ground, surface

    def dem(self, targets, sources):
        # A single ordered stream can serve all targets using this neighbourhood.
        with workspace(self.parts.work, ".tin-") as temp:
            return self._dem(targets, sources, Path(temp))

    def _dem(self, targets, sources, work):
        samples = {}
        inputs = None
        for key in targets:
            label = self.name(key)
            name = f"dem/{label}"
            self.support[key] = sources
            deps = self.deps(key, "dem", sources)
            if self.state.plan(name, deps):
                if inputs is None:
                    self.parts.build(sources, ())
                    inputs = self.parts.ground_inputs(sources, work, self.duplicate_mode)
                tile = self.layout.outputs[key]
                with self.state.write(name, deps) as (folder, stats):
                    job = work / uuid4().hex
                    z, nodes, cmds = interpolate(self.layout.tiles[key], inputs, job)
                    z = self.layout.pad(key, z, np.nan)
                    samples[key] = Sample.from_nodes(nodes)
                    stats.update(
                        raster.elevation(
                            folder / f"dem/{label}.tif",
                            tile,
                            z,
                            PROCESSING="GMT triangulate",
                            TIN_MAX_EDGE="unlimited",
                        )
                    )
                    qa = folder / "qa" / label
                    count = self.layout.pad(key, self.parts.counts(key), 0)
                    status = np.where(np.isfinite(z), np.where(count > 0, 1, 2), 0).astype("uint8")
                    raster.write(qa / "ground_count.tif", tile, count, None)
                    raster.write(qa / "dem_status.tif", tile, status, 255)
                    stats.update(
                        ground_points=int(count.sum()),
                        ground_cells=int(np.count_nonzero(count)),
                        interpolated_without_ground=int((status == 2).sum()),
                        triangulated=bool(cmds),
                    )
                    if self.duplicate_mode != "keep":
                        stats["duplicate_xy"] = self.parts.duplicates(key).summary()
                    save_json(qa / "dem_commands.json", cmds)
                    if cmds:
                        (qa / "gmt.log").write_bytes((job / "gmt.log").read_bytes())
                    (folder / "internal").mkdir()
                    np.savez(
                        folder / f"internal/{label}.npz",
                        **{k: getattr(samples[key], k) for k in ("north", "south", "east", "west")},
                    )
            else:
                with np.load(
                    self.state.cache / f"internal/{label}.npz", allow_pickle=False
                ) as edges:
                    samples[key] = Sample(**edges)
            if self.reference:
                samples[key].reference = self.compare_reference(key, label)
        return samples

    def duplicate_range(self, key):
        """Propagate the Z range through the original point order and the same TIN."""
        state = self.state
        label = self.name(key)
        sources = self.support[key]
        stage = f"duplicate-xy/{label}"
        deps = self.xy_dependencies(key, sources)
        if not state.plan(stage, deps):
            return
        self.parts.build(sources, ())
        with state.write(stage, deps) as (folder, stats):
            qa = folder / "qa" / label
            local = self.parts.duplicates(key)
            local.write(qa / "duplicate_xy.csv")
            stats.update(local.summary())
            valid = np.isfinite(raster.read(state.cache / f"dem/{label}.tif"))
            with workspace(self.parts.work, ".xy-") as tmp:
                work = Path(tmp)
                paths = self.parts.ground_inputs(sources, work, "range")
                if paths:
                    # For fixed XY both TIN interpolation and the half-cell
                    # bilinear shift are linear in Z. Use the local Z span as
                    # the input field, without adding or removing vertices.
                    z, _, commands = interpolate(self.layout.tiles[key], paths, work / "gmt")
                    spread = self.layout.pad(key, z, np.nan)
                    if not np.array_equal(valid, np.isfinite(spread)):
                        raise ValueError(f"同一 XY の点検で有効範囲が変わりました: {label}")
                    np.maximum(spread, 0, out=spread)
                    save_json(qa / "duplicate_xy_commands.json", commands)
                else:
                    spread = np.zeros(valid.shape, dtype="float32")
                    spread[~valid] = np.nan
            raster.write(
                qa / "duplicate_z_range.tif",
                self.layout.outputs[key],
                spread,
                tags={"PROCESSING": "TIN of ground Z range at identical XY", "UNIT": "m"},
            )
            stats.update(
                checked_cells=int(valid.sum()),
                affected_cells=int((spread > TOLERANCE).sum()),
                max_range_m=float(spread[valid].max(initial=0)),
            )

    def dsm(self, key):
        label = self.name(key)
        stage = f"dsm/{label}"
        if self.state.actions[stage]["action"] == "build":
            with self.state.write(stage, self.deps(key, "dsm", (key,))) as (folder, stats):
                stats.update(
                    raster.elevation(
                        folder / f"dsm/{label}.tif",
                        self.layout.outputs[key],
                        self.layout.pad(key, self.parts.maximum(key), np.nan),
                        PROCESSING="Maximum per cell, no interpolation",
                    )
                )

    def derived(self, key):
        state = self.state
        tile = self.layout.outputs[key]
        label = self.name(key)
        grid = tile.metadata()
        files = {p: f"{p}/{label}.tif" for p in self.products}
        hashes = {}
        for product, rel in files.items():
            stage = f"{product}/{label}"
            if not state.dry_run or state.actions[stage]["action"] == "reuse":
                hashes[product] = state.records[stage]["files"][rel]
            else:
                hashes[product] = None
        if len(files) == 2:
            stage = f"qa/{label}"
            dependencies = {
                "grid": grid,
                "heights": hashes,
                "algorithm": self.tools["algorithm"],
                "difference_dtype": "float32",
            }
            pending = "標高を再計算" if None in hashes.values() else None
            if state.plan(stage, dependencies, pending) and not state.dry_run:
                with state.write(stage, dependencies) as (folder, stats):
                    stats.update(
                        raster.quality(
                            folder / "qa" / label,
                            tile,
                            raster.read(state.cache / files["dem"]),
                            raster.read(state.cache / files["dsm"]),
                        )
                    )
        if not self.clip_options:
            return
        mask_name = f"mask/{label}"
        rel = f"clipped/qa/{label}.tif"
        deps = {"grid": grid, **self.clip_options}
        if state.plan(mask_name, deps) and not state.dry_run:
            with state.write(mask_name, deps) as (folder, stats):
                mask = np.zeros(tile.shape, dtype="uint8")
                with rasterio.open(state.cache / next(iter(files.values()))) as src:
                    for window in _windows(src):
                        mask[window.toslices()] = _inside(self.boundary, src, window)
                raster.write(folder / rel, tile, mask, 255)
                stats.update(inside=int(mask.sum()), cells=mask.size)
        for product, path in files.items():
            name = f"clip-{product}/{label}"
            dependency = {**deps, "height": hashes[product]}
            pending = "標高を再計算" if hashes[product] is None else None
            if state.plan(name, dependency, pending) and not state.dry_run:
                with state.write(name, dependency) as (folder, stats):
                    z = raster.read(state.cache / path)
                    before = int(np.isfinite(z).sum())
                    with rasterio.open(state.cache / rel) as src:
                        z[src.read(1) != 1] = np.nan
                    stats.update(
                        raster.elevation(
                            folder / "clipped" / path,
                            tile,
                            z,
                            CLIP_SOURCE="MLIT N03",
                            CLIP_RULE="pixel center",
                        )
                    )
                    stats.update(before=before, removed=before - stats["valid"])

    def styles(self):
        for product in self.products:
            for clipped in (False, True) if self.clip_options else (False,):
                prefix = ("clip-" if clipped else "") + product
                folder = ("clipped/" if clipped else "") + product
                labels = [self.name(key) for key in self.layout.tiles]
                stats = [self.state.records[f"{prefix}/{label}"]["stats"] for label in labels]
                qml = raster.style(
                    min((s["min_m"] for s in stats if s["valid"]), default=None),
                    max((s["max_m"] for s in stats if s["valid"]), default=None),
                )
                for label in labels:
                    self.state.style(f"{prefix}/{label}", f"{folder}/{label}.qml", qml)

    def summary(self):
        state = self.state
        stages = {name: state.records[name]["stats"] for name in sorted(state.active)}
        result = {
            "grid": self.layout.grid.metadata(),
            "tiles": len(self.layout.tiles),
            "stages": stages,
            "seams": self.seams,
            "warnings": self.inspection["warnings"],
        }
        aggregates = {}
        for product in self.products:
            totals = [s for name, s in stages.items() if name.startswith(product + "/")]
            valid = sum(t["valid"] for t in totals)
            count = sum(t["cells"] for t in totals)
            if not valid:
                raise ValueError(
                    f"{product} の全区画が欠測です。点群のクラス、範囲、共線性を確認してください。"
                )
            aggregates[product] = {
                "valid": valid,
                "cells": count,
                "missing": count - valid,
                "valid_fraction": valid / count,
                "missing_fraction": 1 - valid / count,
                "min_m": min(t["min_m"] for t in totals if t["valid"]),
                "max_m": max(t["max_m"] for t in totals if t["valid"]),
            }
        result["products"] = aggregates
        if self.check_xy:
            checks = {
                k.split("/", 1)[1]: v for k, v in stages.items() if k.startswith("duplicate-xy/")
            }
            result["duplicate_xy"] = {
                "policy": self.duplicate_mode,
                "tolerance_m": TOLERANCE,
                **{
                    key: sum(c[key] for c in checks.values())
                    for key in (
                        "repeated_xy",
                        "extra_points",
                        "conflicting_xy",
                        "checked_cells",
                        "affected_cells",
                    )
                },
                "max_input_range_m": max(c["max_input_range_m"] for c in checks.values()),
                "max_range_m": max(c["max_range_m"] for c in checks.values()),
                "affected_blocks": [k for k, v in checks.items() if v["affected_cells"]],
            }
        if self.clip_options:
            if not any(s["valid"] for name, s in stages.items() if name.startswith("clip-")):
                raise ValueError("指定区域に有効な標高セルがありません。")
            result["clip"] = {
                **self.clip_options,
                "inside_cells": sum(
                    s["inside"] for name, s in stages.items() if name.startswith("mask/")
                ),
            }
        return result

    def run(self, usage):
        state = self.state
        ground, surface = self.plan()
        if state.dry_run:
            for key in self.layout.tiles:
                self.derived(key)
            return {
                "grid": self.layout.grid.metadata(),
                "actions": state.actions,
                "reference": self.reference,
                "note": "共有位置や一括 DEM との比較で差が見つかった場合は追加で再処理します。",
            }
        state.data.pop("error", None)
        state.data.pop("resources", None)
        state.data.pop("seams", None)
        state.data.update(
            status="running",
            tools=self.tools,
            inspection=self.inspection,
            config=self.settings,
            region=self.clip_options,
            reference=self.reference,
        )
        state.begin()
        try:
            with workspace(state.out, ".points-") as tmp:
                self.parts = Parts(self.layout, self.selection, Path(tmp).resolve())
                usage.temp = tmp
                self.parts.build(ground, surface)
                usage.sample_disk()
                if "dem" in self.products:
                    self.seams = refine(
                        self.layout.tiles,
                        self.dem,
                        label=self.name,
                        initial=self.initial,
                        start=min(self.limit, 1),
                        limit=self.limit,
                    )
                    state.data["seams"] = self.seams
                    if not self.seams["passed"]:
                        raise ValueError(
                            f"標高または欠測に差が残っています。manifest.json を確認してください。{self.seams['unresolved']}"
                        )
                for key in self.layout.tiles:
                    if self.check_xy:
                        self.duplicate_range(key)
                    if "dsm" in self.products:
                        self.dsm(key)
                    self.derived(key)
            result = self.summary()
            for source in self.inspection["files"]:
                if digest(Path(source["path"])) != source["sha256"]:
                    raise ValueError(f"処理中に原本が変更されました: {source['path']}")
            if (
                self.clip_options
                and boundary_source(self.boundary_path) != self.clip_options["n03_source"]
            ):
                raise ValueError("処理中に行政区域の原本が変更されました。")
            if self.reference and digest(Path(self.reference["path"])) != self.reference["sha256"]:
                raise ValueError("処理中に一括 DEM が変更されました。")
            self.styles()
            state.publish()
            save_json(state.out / "qa/summary.json", result)
            save_json(state.out / "config.json", self.settings)
            state.data.update(status="complete", resources=usage.report())
            state.save()
            return {
                "grid": result["grid"],
                "products": result["products"],
                **({"duplicate_xy": result["duplicate_xy"]} if self.check_xy else {}),
                "actions": state.actions,
            }
        except BaseException as exc:
            state.data.update(
                status="failed", error=str(exc), actions=state.actions, resources=usage.report()
            )
            state.save()
            raise
