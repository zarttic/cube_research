"""Multi-region physical COG datasets D0-M / D0-L (V1.4 section 1.3).

Each region is an independent 3x3 Landsat-like mosaic (2048^2, 30 m, 512 block,
DEFLATE, no overviews).  Regions sit at different real-world positions and
different UTM zones; 26 years x 4 variables are generated independently.
Nothing is copied or hard-linked: every asset has its own pixels.

Layouts (region, scene) are shared by all years/variables, exactly as in the
real Landsat case, so cell->window mapping is built once per layout.
"""
from __future__ import annotations

import hashlib
import math
import os
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path
from typing import Any

import numpy as np
import rasterio
from pyproj import Transformer
from rasterio.transform import from_origin
from shapely.geometry import Polygon, mapping
from shapely import wkb as shapely_wkb

from ..core import Asset, ensure_dir, save_assets_csv, write_json

YEARS = tuple(range(2000, 2026))
VARIABLES = ("NDVI", "TGSI", "Albedo", "Desertification")
DATASETS = {"D0_S": 1, "D0_M": 4, "D0_L": 16, "D0_XL": 32}


def dataset_dir(dataset: str) -> Path:
    root = Path(__file__).resolve().parents[3]
    return root / "data" / "cog_v14" / dataset


def _region_grid(n: int) -> list[dict[str, Any]]:
    """4 x ceil(n/4) grid of real Inner-Mongolia positions, ~2.2 deg apart."""
    cols = 4
    rows = int(math.ceil(n / cols))
    out = []
    k = 0
    for r in range(rows):
        for c in range(cols):
            if k >= n:
                break
            lon = 116.0 + c * 2.2
            lat = 40.5 + r * 2.2
            out.append({"region_id": f"r{r}{c}", "lon": lon, "lat": lat})
            k += 1
    return out


def _epsg(lon: float) -> int:
    return 32600 + int((lon + 180.0) // 6.0) + 1


def _scene_specs(region: dict[str, Any], width=2048, height=2048, pixel=30.0,
                 overlap=256) -> list[dict[str, Any]]:
    epsg = _epsg(region["lon"])
    tr = Transformer.from_crs("EPSG:4326", f"EPSG:{epsg}", always_xy=True)
    cx, cy = tr.transform(region["lon"], region["lat"])
    span_x = (3 * width - 2 * overlap) * pixel
    span_y = (3 * height - 2 * overlap) * pixel
    ox, oy = cx - span_x / 2.0, cy + span_y / 2.0
    specs = []
    textures = ("gradient", "noise", "constant", "gradient", "noise",
                "constant", "gradient", "noise", "constant")
    idx = 0
    for r in range(3):
        for c in range(3):
            x0 = ox + c * (width - overlap) * pixel
            y0 = oy - r * (height - overlap) * pixel
            specs.append({
                "region": region["region_id"], "scene": f"s{r}{c}",
                "row": r, "col": c, "epsg": epsg, "x0": x0, "y0": y0,
                "width": width, "height": height, "pixel": pixel,
                "texture": textures[idx], "overlap": overlap,
            })
            idx += 1
    return specs


def _var_code(var: str) -> int:
    return {"NDVI": 1, "TGSI": 2, "Albedo": 3, "Desertification": 4}.get(var, 0)


def _block_values(spec: dict, year: int, var: str, r0: int, c0: int,
                  rows: int, cols: int) -> np.ndarray:
    W, H = spec["width"], spec["height"]
    rr = np.arange(r0, r0 + rows, dtype=np.int64)[:, None]
    cc = np.arange(c0, c0 + cols, dtype=np.int64)[None, :]
    vc = _var_code(var)
    if var == "Desertification":
        return ((rr * W + cc + year * 7 + spec["row"] * 11) % 5).astype("int32")
    if spec["texture"] == "noise":
        seed = (int(hashlib.blake2b(
            f"{spec['region']}{spec['scene']}{year}{var}".encode(),
            digest_size=8).hexdigest(), 16) & 0x7FFFFFFF)
        # block-local stream: content is deterministic for the whole asset
        rng = np.random.default_rng(seed ^ (r0 * 1315423911) ^ (c0 * 2654435761))
        return rng.integers(1, 2**31 - 1, size=(rows, cols), dtype=np.int32)
    if spec["texture"] == "constant":
        return np.full((rows, cols), 42 + (year % 7) * 3 + vc, dtype="int32")
    return ((rr * W + cc + year * 17 + vc * 100003) % (2**31 - 1)).astype("int32")


def _write_asset(task: dict[str, Any]) -> dict[str, Any]:
    spec = task["spec"]
    year, var = task["year"], task["var"]
    path = Path(task["path"])
    path.parent.mkdir(parents=True, exist_ok=True)
    if task.get("force") or not path.exists():
        W, H = spec["width"], spec["height"]
        nodata = -1 if spec["texture"] == "noise" else None
        profile = dict(
            driver="COG", width=W, height=H, count=1, dtype="int32",
            crs=f"EPSG:{spec['epsg']}",
            transform=from_origin(spec["x0"], spec["y0"], spec["pixel"], spec["pixel"]),
            BLOCKSIZE=512, COMPRESS="DEFLATE", OVERVIEWS="NONE",
            BIGTIFF="IF_SAFER", NUM_THREADS=1,
        )
        if nodata is not None:
            profile["nodata"] = nodata
        with rasterio.open(path, "w", **profile) as ds:
            step = 512
            for r0 in range(0, H, step):
                rows = min(step, H - r0)
                for c0 in range(0, W, step):
                    cols = min(step, W - c0)
                    ds.write(_block_values(spec, year, var, r0, c0, rows, cols),
                             1, window=rasterio.windows.Window(c0, r0, cols, rows))
            if nodata is not None:
                patch = np.full((min(256, H), min(256, W)), nodata, dtype="int32")
                ds.write(patch, 1, window=rasterio.windows.Window(0, 0, patch.shape[1], patch.shape[0]))
    with rasterio.open(path) as ds:
        prof = ds.profile
        tf = ds.transform
        bounds = tuple(ds.bounds)
        bw, bh = ds.block_shapes[0][1], ds.block_shapes[0][0]
        comp = prof.get("compress")
        nodata = ds.nodata
        itemsize = int(np.dtype(ds.dtypes[0]).itemsize)
    aid = f"{spec['region']}_{spec['scene']}_{year}_{var}"
    return {
        "asset_id": aid,
        "variable": var, "year": int(year), "uri": str(path),
        "crs": str(prof["crs"]),
        "transform": (tf.a, tf.b, tf.c, tf.d, tf.e, tf.f),
        "width": int(prof["width"]), "height": int(prof["height"]),
        "count": int(prof["count"]), "dtype": str(prof["dtype"]),
        "nodata": float(nodata) if nodata is not None else None,
        "block_width": int(bw), "block_height": int(bh),
        "compression": str(comp).lower() if comp else None,
        "driver": str(ds.driver), "file_size": path.stat().st_size,
        "bounds": bounds, "scene": f"{spec['region']}_{spec['scene']}",
        "texture": spec["texture"], "itemsize": itemsize,
    }


def _layout_row(spec: dict[str, Any]) -> dict[str, Any]:
    W, H, px = spec["width"], spec["height"], spec["pixel"]
    x0, y0 = spec["x0"], spec["y0"]
    corners = [(x0, y0), (x0 + W * px, y0), (x0 + W * px, y0 - H * px), (x0, y0 - H * px)]
    tr = Transformer.from_crs(f"EPSG:{spec['epsg']}", "EPSG:4326", always_xy=True)
    ll = [tr.transform(x, y) for x, y in corners]
    poly = Polygon(ll)
    return {
        "layout_id": f"{spec['region']}_{spec['scene']}",
        "region_id": spec["region"], "scene": spec["scene"],
        "crs": f"EPSG:{spec['epsg']}",
        "affine": [px, 0.0, x0, 0.0, -px, y0],
        "width": int(W), "height": int(H),
        "block_width": 512, "block_height": 512,
        "bbox": list(poly.bounds),
        "footprint_wkb": shapely_wkb.dumps(poly),
        "footprint_geojson": mapping(poly),
    }


def build_cog_dataset(dataset: str = "D0_M", n_regions: int | None = None,
                      workers: int = 16, force: bool = False,
                      years: tuple[int, ...] = YEARS) -> dict[str, Any]:
    import pandas as pd

    n_regions = n_regions or DATASETS.get(dataset, 4)
    out = ensure_dir(dataset_dir(dataset))
    regions = _region_grid(n_regions)
    specs = [s for r in regions for s in _scene_specs(r)]

    tasks = []
    for spec in specs:
        for year in years:
            for var in VARIABLES:
                tasks.append({"spec": spec, "year": year, "var": var,
                              "force": force,
                              "path": str(out / spec["region"]
                                          / f"{spec['scene']}_{year}_{var}.tif")})
    print(f"{dataset}: {len(regions)} regions, {len(specs)} layouts, "
          f"{len(tasks)} COGs", flush=True)

    rows: list[dict[str, Any]] = []
    if workers <= 1:
        for i, t in enumerate(tasks):
            rows.append(_write_asset(t))
            if i % 1000 == 0:
                print(f"  {i}/{len(tasks)}", flush=True)
    else:
        with ProcessPoolExecutor(max_workers=workers) as ex:
            futs = [ex.submit(_write_asset, t) for t in tasks]
            for i, f in enumerate(as_completed(futs)):
                rows.append(f.result())
                if i % 500 == 0:
                    print(f"  {i}/{len(tasks)}", flush=True)

    assets = [Asset(**r) for r in sorted(rows, key=lambda x: x["asset_id"])]
    save_assets_csv(out / "assets.csv", assets)
    layouts = pd.DataFrame([_layout_row(s) for s in specs]).sort_values("layout_id")
    layouts.drop(columns=["footprint_geojson"]).to_parquet(out / "layouts.parquet", index=False)
    aoi_dir = ensure_dir(out / "aoi")
    for s in specs:
        if s["scene"] != "s11":
            continue
        row = _layout_row(s)
        geojson = {"type": "Feature",
                   "properties": {"region_id": s["region"],
                                  "crs": row["crs"]},
                   "geometry": row["footprint_geojson"]}
        write_json(aoi_dir / f"{s['region']}.geojson", geojson)
    summary = {
        "dataset": dataset, "regions": len(regions), "layouts": len(specs),
        "assets": len(assets),
        "total_bytes": int(sum(a.file_size for a in assets)),
        "years": [min(years), max(years)], "variables": list(VARIABLES),
        "block": 512, "compression": "DEFLATE",
        "path": str(out),
    }
    write_json(out / "dataset_summary.json", summary)
    return summary


# --------------------------------------------------------------------------- #
# mapping: cell -> (layout, native window) for each region AOI
# --------------------------------------------------------------------------- #
def build_mapping(dataset: str = "D0_M", res: int = 8) -> dict[str, Any]:
    import h3
    import pandas as pd
    from shapely import wkb as swkb
    from ..core import load_assets_csv, clamp_window
    from ..grid import polygon_window

    out = dataset_dir(dataset)
    assets = load_assets_csv(out / "assets.csv")
    layouts = pd.read_parquet(out / "layouts.parquet")
    layout_by_region: dict[str, list[dict[str, Any]]] = {}
    for row in layouts.to_dict("records"):
        row["affine"] = tuple(float(v) for v in row["affine"])
        layout_by_region.setdefault(row["region_id"], []).append(row)

    aois = {}
    for p in sorted((out / "aoi").glob("*.geojson")):
        import json
        aois[p.stem] = json.loads(p.read_text(encoding="utf-8"))

    rows = []
    cells_by_region: dict[str, list[str]] = {}
    for region, aoi in aois.items():
        hshape = h3.geo_to_h3shape(aoi["geometry"])
        cells = sorted(h3.polygon_to_cells(hshape, res))
        cells_by_region[region] = cells
        for layout in layout_by_region.get(region, []):
            tr = Transformer.from_crs("EPSG:4326", layout["crs"], always_xy=True)
            for cell in cells:
                ring = h3.cell_to_boundary(cell)
                xs, ys = tr.transform([p[1] for p in ring], [p[0] for p in ring])
                poly = Polygon(zip(xs, ys))
                shim = type("A", (), {"transform": layout["affine"],
                                      "height": layout["height"],
                                      "width": layout["width"],
                                      "asset_id": layout["layout_id"]})()
                w = polygon_window(poly, shim)
                if w is None:
                    continue
                rows.append({"cell_id": cell, "layout_id": layout["layout_id"],
                             "region_id": region,
                             "r0": w[0], "c0": w[1], "r1": w[2], "c1": w[3]})
        print(f"  mapping {region}: {len(cells)} cells", flush=True)
    df = pd.DataFrame(rows)
    df.to_parquet(out / f"cell_layout_r{res}.parquet", index=False)
    write_json(out / f"cells_r{res}.json",
               {r: c for r, c in cells_by_region.items()})
    return {"dataset": dataset, "rows": len(df), "regions": len(cells_by_region),
            "cells": {r: len(c) for r, c in cells_by_region.items()},
            "path": str(out / f"cell_layout_r{res}.parquet")}
