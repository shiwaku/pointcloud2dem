"""Write COGs on a known cell grid and verify the native pixels before publication."""

import xml.etree.ElementTree as ET

import numpy as np
import rasterio

from .partition import NODATA


def read(path):
    with rasterio.open(path) as src:
        return src.read(1, masked=True).filled(np.nan)


def write(path, grid, data, nodata=NODATA, *, tags=None):
    if data.shape != grid.shape:
        raise ValueError(f"格子の寸法が一致しません: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    floating = data.dtype.kind == "f"
    if floating:
        data = data.astype("float32", copy=False)
        if np.isinf(data).any() or np.any(data == nodata):
            raise ValueError(f"標高が NoData と衝突するか有限値ではありません: {path}")
        data = np.where(np.isnan(data), np.float32(nodata), data)
    with rasterio.open(
        path,
        "w",
        driver="COG",
        count=1,
        height=grid.shape[0],
        width=grid.shape[1],
        transform=grid.transform,
        crs=grid.crs,
        dtype=data.dtype,
        nodata=nodata,
        compress="DEFLATE",
        blocksize=512,
        predictor="YES",
        bigtiff="IF_SAFER",
        overview_resampling="AVERAGE" if floating else "NEAREST",
    ) as dst:
        dst.write(data, 1)
        if tags:
            dst.update_tags(**tags)
    with rasterio.open(path) as src:
        if (
            src.crs != rasterio.crs.CRS.from_user_input(grid.crs)
            or src.transform != grid.transform
            or src.shape != grid.shape
            or src.nodata != nodata
            or src.dtypes[0] != data.dtype
            or src.tags(ns="IMAGE_STRUCTURE").get("LAYOUT") != "COG"
            or not np.array_equal(src.read(1), data)
        ):
            raise ValueError(f"書き出した COG が元の格子または値と一致しません: {path}")


def elevation(path, grid, values, **tags):
    write(path, grid, values, tags=tags)
    valid = int(np.isfinite(values).sum())
    minimum = float(np.nanmin(values)) if valid else None
    maximum = float(np.nanmax(values)) if valid else None
    return {
        "cells": values.size,
        "valid": valid,
        "missing": values.size - valid,
        "valid_fraction": valid / values.size,
        "missing_fraction": 1 - valid / values.size,
        "min_m": minimum,
        "max_m": maximum,
    }


def style(low, high):
    """Use the range of an entire surface so adjoining sheets share their colour scale."""
    if low is None:
        low, high = 0.0, 1.0
    if low == high:
        high = low + 1
    root = ET.Element("qgis", version="3.34", styleCategories="Symbology")
    pipe = ET.SubElement(root, "pipe")
    renderer = ET.SubElement(
        pipe,
        "rasterrenderer",
        type="singlebandpseudocolor",
        band="1",
        opacity="1",
        alphaBand="-1",
        classificationMin=str(low),
        classificationMax=str(high),
    )
    ramp = ET.SubElement(
        ET.SubElement(renderer, "rastershader"),
        "colorrampshader",
        colorRampType="INTERPOLATED",
        minimumValue=str(low),
        maximumValue=str(high),
        clip="0",
    )
    colors = ["#135675", "#258c91", "#bbd69b", "#f1e7b0", "#cd885c", "#734756"]
    for i, color in enumerate(colors):
        z = low + (high - low) * i / (len(colors) - 1)
        ET.SubElement(ramp, "item", value=str(z), color=color, alpha="255", label=f"{z:.2f} m")
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)


def quality(folder, grid, dem, dsm):
    valid = np.isfinite(dem)
    surface = np.isfinite(dsm)
    common = valid & surface
    gap = dem - dsm
    reverse = common & (gap > 0)
    write(folder / "dem_above_dsm.tif", grid, np.where(common, reverse, 255).astype("uint8"), 255)
    write(folder / "dem_without_dsm.tif", grid, np.where(valid, ~surface, 255).astype("uint8"), 255)
    # -9999 m can be a legitimate difference even if it is not a valid source elevation.
    write(folder / "dsm_minus_dem.tif", grid, -gap, nodata=float(np.finfo(np.float32).min))
    return {
        "common": int(common.sum()),
        "above": int(reverse.sum()),
        "above_1m": int((gap > 1).sum()),
        "above_max_m": float(gap[reverse].max()) if reverse.any() else None,
    }
