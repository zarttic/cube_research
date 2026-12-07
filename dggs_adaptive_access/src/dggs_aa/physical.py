"""B1 physical tiling: pre-cut per-cell lossless products.

For a sampled set of cells we write one COG per (cell, asset) containing only
the cell window with everything outside the cell mask set to NoData, then
measure storage and per-cell open+read latency against the virtual mapping.
"""
from __future__ import annotations

import statistics
import time
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import rasterio
from rasterio.transform import Affine
from rasterio.windows import Window

from .core import Asset, ensure_dir, win_area
from .grid import cell_mask, load_mapping, mapping_path
from .reader import Reader


def build_and_benchmark(cfg: dict[str, Any], assets: list[Asset], n_cells: int = 30,
                        repeats: int = 20, seed: int | None = None) -> pd.DataFrame:
    import random

    root = Path(cfg["_root"])
    out_dir = ensure_dir(root / "results" / "physical_tiling")
    tile_dir = ensure_dir(root / cfg["data"].get("tile_dir", "data/grid/tiles"))
    by_id = {a.asset_id: a for a in assets}
    mapping = load_mapping(mapping_path(cfg))
    rng = random.Random(seed if seed is not None else int(cfg.get("seed", 0)))
    sample = rng.sample(mapping, min(n_cells, len(mapping)))

    rows = []
    reader = Reader(by_id, cache_mib=int(cfg["execution"].get("gdal_cache_mib", 32)),
                    threads=1, reuse_datasets=True)
    with reader:
        for i, m in enumerate(sample):
            asset = by_id[m["asset_id"]]
            w = m["window"]
            mask = cell_mask(m["cell_id"], asset, w)
            arr = reader.read(asset, w)
            tile_arr = np.where(mask, arr, -9999).astype(arr.dtype)
            tf = Affine(*asset.transform) * Affine.translation(w[1], w[0])
            tile_path = tile_dir / f"{m['cell_id']}_{asset.asset_id}.tif"
            side = min(int(cfg["cog"]["blocksize"]), tile_arr.shape[0], tile_arr.shape[1])
            bs = max(16, (side // 16) * 16)
            with rasterio.open(
                tile_path, "w", driver="COG", width=tile_arr.shape[1], height=tile_arr.shape[0],
                count=1, dtype=tile_arr.dtype, crs=asset.crs, transform=tf, nodata=-9999,
                BLOCKSIZE=bs, COMPRESS="DEFLATE", OVERVIEWS="NONE",
            ) as ds:
                ds.write(tile_arr, 1)
            tile_bytes = tile_path.stat().st_size
            apportioned = asset.file_size * (win_area(w) / (asset.width * asset.height))

            t_virtual = []
            t_tile = []
            for _ in range(repeats):
                t0 = time.perf_counter()
                _ = reader.read(asset, w)
                t_virtual.append((time.perf_counter() - t0) * 1e3)
                t0 = time.perf_counter()
                with rasterio.open(tile_path) as ds:
                    _ = ds.read(1)
                t_tile.append((time.perf_counter() - t0) * 1e3)
            rows.append({
                "cell_id": m["cell_id"], "asset_id": asset.asset_id,
                "window": str(w), "tile_bytes": tile_bytes,
                "apportioned_original_bytes": apportioned,
                "storage_ratio": tile_bytes / apportioned if apportioned else None,
                "virtual_ms": statistics.median(t_virtual),
                "tile_ms": statistics.median(t_tile),
            })
    df = pd.DataFrame(rows)
    df.to_csv(out_dir / "physical_tiling.csv", index=False)
    summary = {
        "cells": len(df),
        "virtual_ms_median": float(df["virtual_ms"].median()),
        "tile_ms_median": float(df["tile_ms"].median()),
        "storage_ratio_median": float(df["storage_ratio"].median()),
        "tile_bytes_total": int(df["tile_bytes"].sum()),
        "apportioned_original_bytes_total": float(df["apportioned_original_bytes"].sum()),
    }
    pd.Series(summary).to_json(out_dir / "physical_tiling_summary.json")
    return df
