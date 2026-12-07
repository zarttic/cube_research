"""E1.1 logical vs physical tiling: storage, build, increment, query (D0-S).

P1 stores one small COG per (cell, variable, year) with the native window and a
nodata mask.  P2 is the logical organisation: source COGs + cell/layout window
mapping.  Replace and append accounting are reported separately.
"""
from __future__ import annotations

import json
import os
import random
import time
from pathlib import Path
from typing import Any

import h3
import numpy as np
import pandas as pd
import rasterio
import shapely
from shapely import wkb as shapely_wkb
from pyproj import Transformer
from rasterio.transform import Affine
from shapely.geometry import Polygon

from ..core import ensure_dir, load_assets_csv, write_json
from ..grid import polygon_mask, polygon_window

NODATA = -2147483648
VARS = ["NDVI", "TGSI", "Albedo", "Desertification"]


def _root() -> Path:
    return Path(__file__).resolve().parents[3]


def _disk_usage(path: Path) -> int:
    return int(path.stat().st_blocks) * 512


def _select_cells(layout: dict[str, Any], n: int = 1000) -> list[str]:
    poly = shapely.from_wkb(layout["wkb"]).buffer(0.0)
    hshape = h3.geo_to_h3shape(poly.__geo_interface__)
    pool = set(h3.polygon_to_cells(hshape, 8))
    seed = sorted(pool)[len(pool) // 2]
    chosen: list[str] = []
    seen: set[str] = set()
    radius = 0
    while len(chosen) < n and radius < 80:
        ring = [c for c in h3.grid_disk(seed, radius) if c in pool and c not in seen]
        ring.sort()
        for c in ring:
            seen.add(c)
            chosen.append(c)
            if len(chosen) >= n:
                break
        radius += 1
    return chosen[:n]


def _layout_from_assets(assets) -> dict[str, Any]:
    a = next(x for x in assets if x.scene == "s11")
    corners = [(a.bounds[0], a.bounds[3]), (a.bounds[2], a.bounds[3]),
               (a.bounds[2], a.bounds[1]), (a.bounds[0], a.bounds[1])]
    tr = Transformer.from_crs(a.crs, "EPSG:4326", always_xy=True)
    ll = [tr.transform(x, y) for x, y in corners]
    poly = Polygon(ll)
    return {"layout_id": "s11", "crs": a.crs, "affine": a.transform,
            "width": a.width, "height": a.height,
            "bbox": tuple(poly.bounds), "wkb": shapely_wkb.dumps(poly),
            "footprint": poly}


def _windows(cells: list[str], layout: dict[str, Any]) -> dict[str, tuple]:
    tr = Transformer.from_crs("EPSG:4326", layout["crs"], always_xy=True)
    shim = type("A", (), {"transform": layout["affine"], "width": layout["width"],
                          "height": layout["height"]})()
    out = {}
    for c in cells:
        ring = h3.cell_to_boundary(c)
        xs, ys = tr.transform([p[1] for p in ring], [p[0] for p in ring])
        poly = Polygon(zip(xs, ys))
        w = polygon_window(poly, shim)
        if w is not None:
            out[c] = w
    return out


def build_tiles(assets: dict[tuple[int, str], str], cells: list[str],
                windows: dict[str, tuple], years: list[int], out: Path,
                force: bool = False) -> dict[str, Any]:
    t0 = time.perf_counter()
    n_files = 0
    for year in years:
        for var in VARS:
            src = assets.get((year, var))
            if not src:
                continue
            with rasterio.open(src) as ds:
                profile = dict(driver="COG", count=1, dtype="int32",
                               crs=ds.crs, nodata=NODATA, BLOCKSIZE=64,
                               COMPRESS="DEFLATE", OVERVIEWS="NONE",
                               BIGTIFF="IF_SAFER")
                for cell in cells:
                    w = windows.get(cell)
                    if w is None:
                        continue
                    path = out / var / str(year) / f"{cell}.tif"
                    if path.exists() and not force:
                        continue
                    path.parent.mkdir(parents=True, exist_ok=True)
                    arr = ds.read(1, window=rasterio.windows.Window(
                        w[1], w[0], w[3] - w[1], w[2] - w[0])).astype("int32")
                    tf = ds.window_transform(rasterio.windows.Window(
                        w[1], w[0], w[3] - w[1], w[2] - w[0]))
                    tr = Transformer.from_crs("EPSG:4326", ds.crs, always_xy=True)
                    ring = h3.cell_to_boundary(cell)
                    xs, ys = tr.transform([p[1] for p in ring], [p[0] for p in ring])
                    poly = Polygon(zip(xs, ys))
                    mask = polygon_mask(poly, type("A", (), {
                        "transform": (ds.transform.a, ds.transform.b, ds.transform.c,
                                      ds.transform.d, ds.transform.e, ds.transform.f),
                        "width": ds.width, "height": ds.height})(), w)
                    arr = arr.copy()
                    arr[~mask] = NODATA
                    p = dict(profile, width=w[3] - w[1], height=w[2] - w[0],
                             transform=tf)
                    with rasterio.open(path, "w", **p) as dst:
                        dst.write(arr, 1)
                    n_files += 1
            if n_files % 5000 < 400:
                print(f"    tiles {var} {year}: {n_files}", flush=True)
    return {"build_ms": (time.perf_counter() - t0) * 1e3, "files": n_files}


def _dir_bytes(path: Path) -> tuple[int, int, int]:
    apparent = allocated = files = 0
    for p in path.rglob("*.tif"):
        try:
            st = p.stat()
        except OSError:
            continue
        apparent += st.st_size
        allocated += int(st.st_blocks) * 512
        files += 1
    return apparent, allocated, files


def run_storage(n_cells: int = 1000) -> Path:
    root = _root()
    out_root = ensure_dir(root / "results/v14/storage")
    data = ensure_dir(root / "data/v14_storage")
    assets = load_assets_csv(root / "data/inventory/assets.csv")
    layout = _layout_from_assets(assets)
    cells = _select_cells(layout, n_cells)
    windows = _windows(cells, layout)
    print(f"cells={len(cells)} windows={len(windows)}", flush=True)
    by_key = {(a.year, a.variable): a.uri for a in assets if a.scene == "s11"}

    # mapping / logical auxiliary
    map_path = out_root / "cell_layout.csv"
    map_path.write_text("cell_id,asset_layout,r0,c0,r1,c1\n" + "".join(
        f"{c},s11,{w[0]},{w[1]},{w[2]},{w[3]}\n" for c, w in windows.items()),
        encoding="utf-8")
    map_bytes = map_path.stat().st_size

    rows = []
    tile_root = data / "tiles"
    for n_years in (1, 6, 13, 26):
        years = list(range(2000, 2000 + n_years))
        out = tile_root / f"y{n_years}"
        res = build_tiles(by_key, list(windows), windows, years, out, force=False)
        app, alloc, files = _dir_bytes(out)
        src_bytes = sum((root / "data/cog").joinpath(Path(by_key[(y, v)]).name).stat().st_size
                        for y in years for v in VARS if (y, v) in by_key)
        rows.append({
            "years": n_years, "cells": len(windows), "files": files,
            "build_ms": res["build_ms"], "tile_apparent_bytes": app,
            "tile_allocated_bytes": alloc, "source_bytes": src_bytes,
            "mapping_bytes": map_bytes,
            "replace_ratio_tile_over_source": app / src_bytes if src_bytes else None,
            "append_ratio_source_plus_tile_over_source": (app + src_bytes) / src_bytes if src_bytes else None,
        })
        print(f"years={n_years} files={files} tile={app/2**20:.1f}MiB "
              f"src={src_bytes/2**20:.1f}MiB", flush=True)

    # incremental: marginal cost of one additional year (rebuild 2025 only)
    inc_out = tile_root / "y26"
    t0 = time.perf_counter()
    add = build_tiles(by_key, list(windows), windows, [2025], inc_out, force=True)
    add_ms = (time.perf_counter() - t0) * 1e3
    _, _, inc_files = _dir_bytes(inc_out)

    # query latency: tile vs virtual window
    rng = random.Random(20261202)
    sample = rng.sample(list(windows), min(300, len(windows)))
    lat_tile, lat_virt = [], []
    equal = 0
    for cell in sample:
        year = rng.choice([2000, 2010, 2020, 2025])
        var = rng.choice(VARS)
        src = by_key.get((year, var))
        if not src:
            continue
        w = windows[cell]
        path = tile_root / "y26" / var / str(year) / f"{cell}.tif"
        if not path.exists():
            continue
        t0 = time.perf_counter()
        with rasterio.open(path) as ds:
            a = ds.read(1)
        lat_tile.append((time.perf_counter() - t0) * 1e3)
        t0 = time.perf_counter()
        with rasterio.open(src) as ds:
            b = ds.read(1, window=rasterio.windows.Window(w[1], w[0], w[3] - w[1], w[2] - w[0]))
        lat_virt.append((time.perf_counter() - t0) * 1e3)
        if a.shape == b.shape and np.array_equal(a, b):
            equal += 1
    query = {"samples": len(lat_tile), "pixel_equal": equal,
             "tile_ms_median": float(np.median(lat_tile)) if lat_tile else None,
             "virtual_ms_median": float(np.median(lat_virt)) if lat_virt else None}
    write_json(out_root / "storage.json", {"rows": rows, "query": query,
                                            "increment": {"add_year_ms": add_ms,
                                                          "files": inc_files,
                                                          "cells": len(windows)}})
    pd.DataFrame(rows).to_csv(out_root / "storage_scale.csv", index=False)
    return out_root / "storage.json"
