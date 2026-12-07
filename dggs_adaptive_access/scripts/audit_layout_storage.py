"""Measure layout reuse and sample-check H3 windows against native COGs."""

from __future__ import annotations

import argparse
import json
from collections import defaultdict
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import rasterio
from pyproj import CRS
from rasterio.windows import Window

from dggs_aa.core import load_assets_csv
from dggs_aa.grid import cell_mask, cell_polygon_projected, polygon_window
from dggs_aa.v14.oracle import independent_mask, independent_window, window_covers


def audit(root: Path, samples: int) -> dict:
    assets = load_assets_csv(root / "assets.csv")
    layouts = pd.read_parquet(root / "layouts.parquet")
    windows = pd.read_parquet(root / "cell_layout_r8.parquet")
    layout_by_id = {row["layout_id"]: row for row in layouts.to_dict("records")}
    by_layout = defaultdict(list)
    geometry = defaultdict(list)
    block_layouts = set()
    for asset in assets:
        layout = layout_by_id[asset.scene]
        affine = tuple(float(value) for value in layout["affine"])
        if (asset.transform != tuple(float(f"{v:.12g}") for v in affine)
                or CRS(asset.crs) != CRS(layout["crs"])
                or (asset.width, asset.height) != (layout["width"], layout["height"])):
            raise ValueError(f"Asset {asset.asset_id} disagrees with its layout")
        asset = replace(asset, transform=affine)
        by_layout[asset.scene].append(asset)
        key = (asset.crs, asset.transform, asset.width, asset.height)
        geometry[key].append(asset)
        block_layouts.add((key, asset.block_width, asset.block_height, asset.dtype, asset.count))

    if (set(by_layout) != set(layouts.layout_id)
            or not set(windows.layout_id).issubset(by_layout)
            or windows.duplicated(["cell_id", "layout_id"]).any()):
        raise ValueError(f"Inconsistent catalog keys in {root}")

    checks = []
    for row in windows.sample(min(samples, len(windows)), random_state=20261204).itertuples(index=False):
        stored = (row.r0, row.c0, row.r1, row.c1)
        group = by_layout[row.layout_id]
        reference = group[0]
        native = {"crs": reference.crs, "affine": reference.transform,
                  "width": reference.width, "height": reference.height}
        oracle_window = independent_window(row.cell_id, native)
        oracle_mask = independent_mask(row.cell_id, native, stored)
        geom_mask = cell_mask(row.cell_id, reference, stored)
        for asset in (group[0], group[-1]) if len(group) > 1 else group:
            recomputed = polygon_window(cell_polygon_projected(row.cell_id, asset), asset)
            with rasterio.open(asset.uri) as source:
                actual_grid = (CRS(source.crs), tuple(source.transform)[:6], source.width, source.height)
                expected_grid = (CRS(asset.crs), asset.transform, asset.width, asset.height)
                window = Window(stored[1], stored[0], stored[3] - stored[1], stored[2] - stored[0])
                values = source.read(1, window=window, masked=True)
            checks.append({
                "cell": row.cell_id, "layout": row.layout_id, "asset": asset.asset_id,
                "native_grid_match": actual_grid == expected_grid,
                "recomputed_window_match": recomputed == stored,
                "oracle_window_covered": oracle_window is not None and window_covers(stored, oracle_window),
                "geometry_mask_diff_pixels": int(np.count_nonzero(geom_mask ^ oracle_mask)),
                "valid_mask_diff_pixels": int(np.count_nonzero((geom_mask ^ oracle_mask) & ~np.ma.getmaskarray(values))),
                "valid_pixels": int(np.count_nonzero(geom_mask & ~np.ma.getmaskarray(values))),
            })

    paths = ("assets.csv", "layouts.parquet", "cell_layout_r8.parquet")
    return {
        "dataset": str(root), "assets": len(assets), "catalog_layouts": len(layouts),
        "exact_spatial_grids": len(geometry), "tile_structure_keys": len(block_layouts),
        "assets_on_shared_grids": sum(len(group) for group in geometry.values() if len(group) > 1),
        "grids_shared_across_years": sum(len({a.year for a in group}) > 1 for group in geometry.values()),
        "catalog_bytes": {name: (root / name).stat().st_size for name in paths},
        "cell_layout_rows": len(windows),
        "equivalent_per_asset_window_rows": sum(len(by_layout[lid]) for lid in windows.layout_id),
        "sample_seed": 20261204, "checks": checks,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("datasets", type=Path, nargs="+")
    parser.add_argument("--samples", type=int, default=12)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    if args.samples <= 0:
        parser.error("--samples must be positive")
    results = [audit(path, args.samples) for path in args.datasets]
    report = {"utc": datetime.now(timezone.utc).isoformat(), "datasets": results}
    with args.out.open("x", encoding="utf-8") as stream:
        json.dump(report, stream, indent=2)
        stream.write("\n")
    for row in results:
        checks = row["checks"]
        print(row["dataset"], "assets", row["assets"], "spatial grids", row["exact_spatial_grids"],
              "cross-year grids", row["grids_shared_across_years"], "windows", row["cell_layout_rows"],
              "per-asset windows", row["equivalent_per_asset_window_rows"], "sample checks", len(checks),
              "grid/window mismatches", sum(not (c["native_grid_match"] and c["recomputed_window_match"]) for c in checks),
              "oracle window misses", sum(not c["oracle_window_covered"] for c in checks),
              "oracle valid-mask differing pixels", sum(c["valid_mask_diff_pixels"] for c in checks), flush=True)


if __name__ == "__main__":
    main()
