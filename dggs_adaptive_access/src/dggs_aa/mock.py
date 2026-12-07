"""Synthetic data generator (D0/D1/D2 stand-in) built with rasterio.

The generator is deterministic: the same config on node13 and node14 produces
byte-identical COGs (verified by the manifest sha256), so the two nodes can run
independent shards without shipping imagery over the network.

Pixel content is a global ramp (row * width + col) for ``gradient`` scenes, a
fixed value for ``constant`` scenes and a seeded pseudo-random pattern for
``noise`` scenes.  The ramp makes window/alignment mistakes visible, while the
different textures exercise very different COG compression ratios.
"""
from __future__ import annotations

import csv
import json
import math
import os
from pathlib import Path
from typing import Any, Iterator

import numpy as np
import rasterio
from pyproj import Transformer
from rasterio.transform import Affine, from_origin

from .core import Asset, ensure_dir, sha256_file, write_json


# --------------------------------------------------------------------------- #
# scene layout
# --------------------------------------------------------------------------- #
def _scene_specs(cfg: dict[str, Any]) -> list[dict[str, Any]]:
    m = cfg["data"]["scenes"]
    cols, rows = int(m["cols"]), int(m["rows"])
    W, H = int(m["width"]), int(m["height"])
    pixel = float(m["pixel"])
    overlap = int(m["overlap"])
    ox, oy = m["origin"]
    textures = list(m.get("textures") or [])
    specs = []
    idx = 0
    step_x = (W - overlap) * pixel
    step_y = (H - overlap) * pixel
    for r in range(rows):
        for c in range(cols):
            x0 = float(ox) + c * step_x
            y0 = float(oy) - r * step_y
            specs.append(
                dict(
                    scene=f"s{r}{c}",
                    row=r,
                    col=c,
                    x0=x0,
                    y0=y0,
                    width=W,
                    height=H,
                    pixel=pixel,
                    transform=from_origin(x0, y0, pixel, pixel),
                    texture=(textures[idx % len(textures)] if textures else "gradient"),
                )
            )
            idx += 1
    return specs


def mosaic_bounds(cfg: dict[str, Any]) -> tuple[float, float, float, float]:
    specs = _scene_specs(cfg)
    x0 = min(s["x0"] for s in specs)
    x1 = max(s["x0"] + s["width"] * s["pixel"] for s in specs)
    y1 = max(s["y0"] for s in specs)
    y0 = min(s["y0"] - s["height"] * s["pixel"] for s in specs)
    return (x0, y0, x1, y1)


def _build_aoi(cfg: dict[str, Any], out: Path) -> dict[str, Any]:
    """Central rectangle of the mosaic, converted UTM -> WGS84 GeoJSON."""
    x0, y0, x1, y1 = mosaic_bounds(cfg)
    inset = float(cfg["data"].get("aoi_inset", 0.12))
    dx, dy = (x1 - x0) * inset, (y1 - y0) * inset
    rect = [(x0 + dx, y0 + dy), (x1 - dx, y0 + dy), (x1 - dx, y1 - dy), (x0 + dx, y1 - dy)]
    epsg = int(str(cfg["data"]["scenes"]["crs"]).split(":")[-1])
    tr = Transformer.from_crs(f"EPSG:{epsg}", "EPSG:4326", always_xy=True)
    coords = [list(tr.transform(x, y)) for x, y in rect]
    coords.append(coords[0])
    geojson = {
        "type": "Feature",
        "properties": {"name": "mock-aoi", "crs_epsg": epsg},
        "geometry": {"type": "Polygon", "coordinates": [coords]},
    }
    out.parent.mkdir(parents=True, exist_ok=True)
    with open(out, "w", encoding="utf-8") as fh:
        json.dump(geojson, fh, indent=2)
    return geojson


# --------------------------------------------------------------------------- #
# pixel content
# --------------------------------------------------------------------------- #
def _pixel_block(spec: dict[str, Any], r0: int, c0: int, rows: int, cols: int, seed: int, var: str = '') -> np.ndarray:
    W, H = spec["width"], spec["height"]
    rr = np.arange(r0, r0 + rows, dtype=np.int64)[:, None]
    cc = np.arange(c0, c0 + cols, dtype=np.int64)[None, :]
    texture = spec["texture"]
    if var.lower().startswith("desert"):
        # categorical mock: classes 0..4, never interpolated by downstream code
        if texture == "constant":
            return np.full((rows, cols), 3, dtype="int32")
        if texture == "noise":
            rng = np.random.default_rng((seed + spec["row"] * 977 + spec["col"] * 131) & 0x7FFFFFFF)
            return rng.integers(0, 5, size=(rows, cols), dtype=np.int32)
        return ((rr * W + cc) % 5).astype("int32")
    if texture == "constant":
        return np.full((rows, cols), 42, dtype="int32")
    if texture == "noise":
        rng = np.random.default_rng((seed + spec["row"] * 977 + spec["col"] * 131 + spec["width"]) & 0x7FFFFFFF)
        return rng.integers(1, 2**31 - 1, size=(rows, cols), dtype=np.int32)
    # gradient / ramp
    return ((rr * W + cc) % (2**31 - 1)).astype("int32")


def _write_asset(spec: dict[str, Any], out: Path, year: int, var: str, cfg: dict[str, Any]) -> Asset:
    W, H = spec["width"], spec["height"]
    bs = int(cfg["cog"]["blocksize"])
    comp = str(cfg["cog"].get("compression", "DEFLATE")).upper()
    nodata = -1 if cfg["data"].get("nodata_patch", False) and spec["texture"] == "noise" else None
    profile = dict(
        driver="COG",
        width=W,
        height=H,
        count=1,
        dtype="int32",
        crs=cfg["data"]["scenes"]["crs"],
        transform=spec["transform"],
        BLOCKSIZE=bs,
        COMPRESS=comp,
        OVERVIEWS="NONE",
        BIGTIFF="IF_SAFER",
        NUM_THREADS=1,
    )
    if nodata is not None:
        profile["nodata"] = nodata
    out.parent.mkdir(parents=True, exist_ok=True)
    with rasterio.open(out, "w", **profile) as ds:
        step = bs
        for r0 in range(0, H, step):
            rows = min(step, H - r0)
            for c0 in range(0, W, step):
                cols = min(step, W - c0)
                arr = _pixel_block(spec, r0, c0, rows, cols, cfg.get("seed", 0), var)
                ds.write(arr, 1, window=rasterio.windows.Window(c0, r0, cols, rows))
        if nodata is not None and not var.lower().startswith("desert"):
            patch = np.full((min(256, H), min(256, W)), nodata, dtype="int32")
            ds.write(patch, 1, window=rasterio.windows.Window(0, 0, patch.shape[1], patch.shape[0]))

    with rasterio.open(out) as ds:
        prof = ds.profile
        transform = ds.transform
        bounds = tuple(ds.bounds)
        bw, bh = ds.block_shapes[0][1], ds.block_shapes[0][0]
        itemsize = np.dtype(ds.dtypes[0]).itemsize
        actual_nodata = ds.nodata
        driver = ds.driver
        compression = ds.profile.get("compress")
    aid = f"{spec['scene']}_{year}_{var}"
    return Asset(
        asset_id=aid,
        variable=var,
        year=int(year),
        uri=str(out),
        crs=str(prof["crs"]),
        transform=(transform.a, transform.b, transform.c, transform.d, transform.e, transform.f),
        width=int(prof["width"]),
        height=int(prof["height"]),
        count=int(prof["count"]),
        dtype=str(prof["dtype"]),
        nodata=(float(actual_nodata) if actual_nodata is not None else None),
        block_width=int(bw),
        block_height=int(bh),
        compression=(str(compression).lower() if compression else None),
        driver=str(driver),
        file_size=out.stat().st_size,
        bounds=tuple(bounds),
        scene=spec["scene"],
        texture=spec["texture"],
        itemsize=int(itemsize),
    )


# --------------------------------------------------------------------------- #
# public entry points
# --------------------------------------------------------------------------- #
def generate(cfg: dict[str, Any], out_dir: str | Path | None = None, force: bool = False) -> list[Asset]:
    root = Path(cfg["_root"])
    out_dir = Path(out_dir) if out_dir else root / cfg["data"]["cog_dir"]
    ensure_dir(out_dir)

    years = [int(y) for y in cfg["data"]["years"]]
    variables = [str(v) for v in cfg["data"]["variables"]]
    specs = _scene_specs(cfg)

    assets: list[Asset] = []
    manifest: list[dict[str, Any]] = []
    for spec in specs:
        for year in years:
            for var in variables:
                fn = out_dir / f"{spec['scene']}_{year}_{var}.tif"
                if force or not fn.exists():
                    asset = _write_asset(spec, fn, year, var, cfg)
                else:
                    asset = _describe(fn, spec, year, var)
                assets.append(asset)
                manifest.append(
                    {
                        "asset_id": asset.asset_id,
                        "file": str(fn.relative_to(root)),
                        "size_bytes": asset.file_size,
                        "sha256": sha256_file(fn),
                        "texture": spec["texture"],
                        "year": year,
                        "variable": var,
                        "crs": asset.crs,
                        "block": [asset.block_height, asset.block_width],
                    }
                )
    aoi_path = root / cfg["data"]["aoi_file"]
    aoi = _build_aoi(cfg, aoi_path)

    inv_dir = root / cfg["data"]["inventory_dir"]
    ensure_dir(inv_dir)
    write_json(inv_dir / "mock_manifest.json", {"assets": manifest, "aoi": aoi})
    write_json(inv_dir / "aoi.geojson", aoi)
    return assets


def _describe(fn: Path, spec: dict[str, Any], year: int, var: str) -> Asset:
    with rasterio.open(fn) as ds:
        prof = ds.profile
        transform = ds.transform
        bounds = tuple(ds.bounds)
        bw, bh = ds.block_shapes[0][1], ds.block_shapes[0][0]
        return Asset(
            asset_id=f"{spec['scene']}_{year}_{var}",
            variable=var,
            year=int(year),
            uri=str(fn),
            crs=str(prof["crs"]),
            transform=(transform.a, transform.b, transform.c, transform.d, transform.e, transform.f),
            width=int(prof["width"]),
            height=int(prof["height"]),
            count=int(prof["count"]),
            dtype=str(prof["dtype"]),
            nodata=(float(ds.nodata) if ds.nodata is not None else None),
            block_width=int(bw),
            block_height=int(bh),
            compression=(str(prof.get("compress")).lower() if prof.get("compress") else None),
            driver=str(ds.driver),
            file_size=fn.stat().st_size,
            bounds=tuple(bounds),
            scene=spec["scene"],
            texture=spec["texture"],
            itemsize=int(np.dtype(ds.dtypes[0]).itemsize),
        )


def scene_footprint_geojson(spec: dict[str, Any], epsg_src: int) -> dict[str, Any]:
    W, H, px = spec["width"], spec["height"], spec["pixel"]
    x0, y0 = spec["x0"], spec["y0"]
    ring = [(x0, y0), (x0 + W * px, y0), (x0 + W * px, y0 - H * px), (x0, y0 - H * px), (x0, y0)]
    tr = Transformer.from_crs(f"EPSG:{epsg_src}", "EPSG:4326", always_xy=True)
    coords = [list(tr.transform(x, y)) for x, y in ring]
    return {"type": "Polygon", "coordinates": [coords]}
