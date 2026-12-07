"""E7: real Landsat multi-year NDVI/TGSI/Albedo data preparation and access.

Available real data (2018-2021, Naiman Banner, 71 scenes) are read only from
/home/sanddev.  Derived index COGs are written under data/real_v14/D2.

Desertification levels are available only for the northwest arid region
(73.5-107E); they do not overlap the Naiman AOI, so R3 is reported unavailable
instead of being faked.
"""
from __future__ import annotations

import json
import os
import random
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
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
from shapely.geometry import Polygon, box

from ..core import Asset, ensure_dir, load_assets_csv, save_assets_csv, write_json
from ..grid import polygon_window

BASE = Path("/home/sanddev/sandification_system_data/inner_mongolia_naiman_2018_2021/raw")
D2 = Path(__file__).resolve().parents[3] / "data/real_v14/D2"
VARS = ("NDVI", "TGSI", "Albedo")
SCALE, OFFSET = 2.75e-5, -0.2


def _root() -> Path:
    return Path(__file__).resolve().parents[3]


def scene_list() -> list[dict[str, Any]]:
    df = pd.read_csv(_root() / "manifests/v12/real_assets.csv")
    out = []
    for scene, path in df.drop_duplicates("scene")[["scene", "path"]].itertuples(index=False):
        d = Path(path).parent
        m = scene.split("_")
        year = int(m[3][:4])
        out.append({"scene": scene, "dir": str(d), "year": year})
    return sorted(out, key=lambda x: x["scene"])


def _write_scene(task: dict[str, Any]) -> list[dict[str, Any]]:
    d = Path(task["dir"])
    scene, year = task["scene"], task["year"]
    out = D2 / "cog"
    out.mkdir(parents=True, exist_ok=True)
    paths = {b: d / f"{b}.tif" for b in ("blue", "green", "red", "nir08", "swir16", "swir22", "qa_pixel")}
    with rasterio.open(paths["red"]) as ds:
        prof, tf, crs, H, W = ds.profile, ds.transform, ds.crs, ds.height, ds.width
    arr = {}
    for b in ("blue", "green", "red", "nir08", "swir16", "swir22"):
        with rasterio.open(paths[b]) as ds:
            arr[b] = ds.read(1).astype("float32") * SCALE + OFFSET
    with rasterio.open(paths["qa_pixel"]) as ds:
        qa = ds.read(1)
    bad = (qa & 0b11111) != 0
    valid = (~bad) & (qa != 0)
    del qa, bad
    out_rows = []
    red, nir = arr["red"], arr["nir08"]
    with np.errstate(divide="ignore", invalid="ignore"):
        ndvi = np.where(valid & ((nir + red) != 0), (nir - red) / (nir + red), -9999.0).astype("float32")
        swir, green = arr["swir16"], arr["green"]
        tgsi = np.where(valid & ((swir + green) != 0), (swir - green) / (swir + green), -9999.0).astype("float32")
        alb = (0.356 * arr["blue"] + 0.130 * red + 0.373 * nir
               + 0.085 * swir + 0.072 * arr["swir22"] - 0.0018)
        alb = np.where(valid, alb, -9999.0).astype("float32")
    del arr
    for var, a in (("NDVI", ndvi), ("TGSI", tgsi), ("Albedo", alb)):
        p = out / f"{scene}_{var}.tif"
        profile = dict(driver="COG", width=W, height=H, count=1, dtype="float32",
                       crs=crs, transform=tf, nodata=-9999.0, BLOCKSIZE=512,
                       COMPRESS="DEFLATE", OVERVIEWS="NONE", BIGTIFF="IF_SAFER")
        with rasterio.open(p, "w", **profile) as dst:
            dst.write(a, 1)
        with rasterio.open(p) as ds:
            b = ds.bounds
            bw, bh = ds.block_shapes[0][1], ds.block_shapes[0][0]
        out_rows.append({
            "asset_id": f"{scene}_{var}", "variable": var, "year": year,
            "uri": str(p), "crs": str(crs),
            "transform": (tf.a, tf.b, tf.c, tf.d, tf.e, tf.f),
            "width": W, "height": H, "count": 1, "dtype": "float32",
            "nodata": -9999.0, "block_width": bw, "block_height": bh,
            "compression": "deflate", "driver": "GTiff",
            "file_size": p.stat().st_size, "bounds": tuple(b),
            "scene": scene, "texture": "real", "itemsize": 4,
        })
    return out_rows


def build_d2(workers: int = 8, force: bool = False) -> dict[str, Any]:
    scenes = scene_list()
    tasks = []
    for s in scenes:
        if force or not all((D2 / "cog" / f"{s['scene']}_{v}.tif").exists() for v in VARS):
            tasks.append(s)
    print(f"D2: {len(scenes)} scenes, {len(tasks)} to build", flush=True)
    rows = []
    if workers <= 1:
        for i, t in enumerate(tasks):
            rows.extend(_write_scene(t))
            print(f"  {i+1}/{len(tasks)}", flush=True)
    else:
        with ProcessPoolExecutor(max_workers=workers) as ex:
            futs = [ex.submit(_write_scene, t) for t in tasks]
            for i, f in enumerate(as_completed(futs)):
                rows.extend(f.result())
                if i % 5 == 0:
                    print(f"  {i+1}/{len(tasks)}", flush=True)
    # scan existing if some were skipped
    all_assets = []
    for s in scenes:
        for v in VARS:
            p = D2 / "cog" / f"{s['scene']}_{v}.tif"
            if not p.exists():
                continue
            with rasterio.open(p) as ds:
                tf = ds.transform
                b = ds.bounds
                bw, bh = ds.block_shapes[0][1], ds.block_shapes[0][0]
                all_assets.append(Asset(
                    asset_id=f"{s['scene']}_{v}", variable=v, year=s["year"],
                    uri=str(p), crs=str(ds.crs),
                    transform=(tf.a, tf.b, tf.c, tf.d, tf.e, tf.f),
                    width=ds.width, height=ds.height, count=1,
                    dtype=str(ds.dtypes[0]), nodata=-9999.0,
                    block_width=bw, block_height=bh, compression="deflate",
                    driver=ds.driver, file_size=p.stat().st_size, bounds=tuple(b),
                    scene=s["scene"], texture="real", itemsize=4))
    save_assets_csv(D2 / "assets.csv", all_assets)
    # layouts = scenes
    lrows = []
    for s in scenes:
        p = D2 / "cog" / f"{s['scene']}_NDVI.tif"
        if not p.exists():
            continue
        with rasterio.open(p) as ds:
            tf = ds.transform
            crs = ds.crs
            corners = [(ds.bounds.left, ds.bounds.top), (ds.bounds.right, ds.bounds.top),
                       (ds.bounds.right, ds.bounds.bottom), (ds.bounds.left, ds.bounds.bottom)]
            tr = Transformer.from_crs(crs, "EPSG:4326", always_xy=True)
            ll = [tr.transform(x, y) for x, y in corners]
            poly = Polygon(ll)
            lrows.append({"layout_id": s["scene"], "region_id": s["scene"].split("_")[2][:6],
                          "crs": str(crs),
                          "affine": [tf.a, tf.b, tf.c, tf.d, tf.e, tf.f],
                          "width": ds.width, "height": ds.height,
                          "block_width": ds.block_shapes[0][1],
                          "block_height": ds.block_shapes[0][0],
                          "bbox": list(poly.bounds),
                          "footprint_wkb": shapely_wkb.dumps(poly)})
    pd.DataFrame(lrows).to_parquet(D2 / "layouts.parquet", index=False)
    summary = {"scenes": len(scenes), "assets": len(all_assets),
               "bytes": int(sum(a.file_size for a in all_assets)),
               "years": sorted({a.year for a in all_assets}), "vars": list(VARS)}
    write_json(D2 / "summary.json", summary)
    return summary


# --------------------------------------------------------------------------- #
# mapping + E7 access
# --------------------------------------------------------------------------- #
def _aoi_for_region(region: str) -> Polygon | None:
    """Central 50% (linear) of the 2020 scene footprint for one pathrow."""
    df = pd.read_csv(_root() / "manifests/v12/real_assets.csv")
    sub = df[df["scene"].str.contains(f"_{region}_") & df["scene"].str.contains("2020")]
    if sub.empty:
        return None
    scene = sorted(sub["scene"].unique())[0]
    p = D2 / "cog" / f"{scene}_NDVI.tif"
    with rasterio.open(p) as ds:
        minx, miny, maxx, maxy = ds.bounds
        cx, cy = (minx + maxx) / 2, (miny + maxy) / 2
        w, h = (maxx - minx) * 0.5, (maxy - miny) * 0.5
        tr = Transformer.from_crs(ds.crs, "EPSG:4326", always_xy=True)
        pts = [tr.transform(x, y) for x, y in ((cx - w / 2, cy - h / 2), (cx + w / 2, cy - h / 2),
                                               (cx + w / 2, cy + h / 2), (cx - w / 2, cy + h / 2))]
    return Polygon(pts)


def build_real_mapping(regions=("119031", "119032"), res: int = 8) -> dict[str, Any]:
    assets = load_assets_csv(D2 / "assets.csv")
    layouts = pd.read_parquet(D2 / "layouts.parquet")
    lmap = {r.layout_id: r for r in layouts.itertuples(index=False)}
    out_rows = []
    cells_by_region = {}
    aoi_dir = ensure_dir(D2 / "aoi")
    for region in regions:
        aoi = _aoi_for_region(region)
        if aoi is None:
            continue
        write_json(aoi_dir / f"{region}.geojson",
                   {"type": "Feature", "properties": {"region": region},
                    "geometry": aoi.__geo_interface__})
        cells = sorted(h3.polygon_to_cells(h3.geo_to_h3shape(aoi.__geo_interface__), res))
        cells_by_region[region] = cells
        for lid, row in lmap.items():
            # only scenes that cover the AOI
            if not shapely.intersects(shapely.from_wkb(row.footprint_wkb), aoi):
                continue
            tr = Transformer.from_crs("EPSG:4326", row.crs, always_xy=True)
            for cell in cells:
                ring = h3.cell_to_boundary(cell)
                xs, ys = tr.transform([p[1] for p in ring], [p[0] for p in ring])
                poly = Polygon(zip(xs, ys))
                shim = type("A", (), {"transform": tuple(float(v) for v in row.affine),
                                      "width": int(row.width), "height": int(row.height)})( )
                w = polygon_window(poly, shim)
                if w is None:
                    continue
                out_rows.append({"cell_id": cell, "layout_id": lid, "region_id": region,
                                 "r0": w[0], "c0": w[1], "r1": w[2], "c1": w[3]})
        print(f"  real mapping {region}: {len(cells)} cells", flush=True)
    pd.DataFrame(out_rows).to_parquet(D2 / f"cell_layout_r{res}.parquet", index=False)
    write_json(D2 / f"cells_r{res}.json", cells_by_region)
    return {"rows": len(out_rows), "cells": {k: len(v) for k, v in cells_by_region.items()}}


# --------------------------------------------------------------------------- #
# E7 access runner
# --------------------------------------------------------------------------- #
def _real_dataset() -> dict[str, Any]:
    assets = load_assets_csv(D2 / "assets.csv")
    by_id = {a.asset_id: a for a in assets}
    by_key = {(a.scene, a.year, a.variable): a.asset_id for a in assets}
    rows = pd.read_parquet(D2 / "cell_layout_r8.parquet")
    windows, cell_layouts = {}, {}
    for r in rows.itertuples(index=False):
        windows[(r.cell_id, r.layout_id)] = (int(r.r0), int(r.c0), int(r.r1), int(r.c1))
        cell_layouts.setdefault(r.cell_id, []).append(r.layout_id)
    cells = json.loads((D2 / "cells_r8.json").read_text(encoding="utf-8"))
    return {"dataset": "D2", "assets": assets, "by_id": by_id, "by_key": by_key,
            "windows": windows, "cell_layouts": cell_layouts, "cells": cells,
            "regions": sorted(cells), "dir": D2}


def run_e7(reps: int = 2, cells_per_aoi: int = 100) -> Path:
    from ..methods import output_hash, run_method
    from . import access as acc
    from shapely.strtree import STRtree
    from shapely.geometry import shape

    root = _root()
    ds = _real_dataset()
    out_dir = ensure_dir(root / "results/v14")
    # calibration on a small real manifest
    model = acc.calibrate(ds, {"seed": 20261202, "execution": {"gdal_cache_mib": 32,
                                                               "threads": 1,
                                                               "memory_budget_mib": 256}},
                          out_dir, drop_cache=False)
    layouts = pd.read_parquet(D2 / "layouts.parquet")
    lay_geom = {r.layout_id: shapely.from_wkb(r.footprint_wkb) for r in layouts.itertuples(index=False)}
    lay_ids = sorted(lay_geom)
    tree = STRtree([lay_geom[x] for x in lay_ids])

    rng = random.Random(20261202)
    aois = []
    for reg in ds["regions"]:
        pool = ds["cells"][reg]
        for k in range(2):
            # two disjoint contiguous clusters per region
            r = random.Random(rng.randrange(1 << 30))
            aois.append((f"{reg}_a{k}", acc.select_cells(pool, cells_per_aoi, "continuous", r)))
    rows = []
    for qid, (aoi_id, cells) in enumerate(aois):
        for exp, variables in (("R1", ["NDVI"]), ("R2", ["NDVI", "TGSI", "Albedo"])):
            years = [2018, 2019, 2020, 2021]
            reqs, meta = acc.build_requests(ds, [cells], years, variables)
            if not reqs:
                continue
            uris = sorted({ds["by_id"][r.asset_id].uri for r in reqs})
            aoi_geom = shapely.union_all([Polygon(
                [(lng, lat) for lat, lng in h3.cell_to_boundary(c)]) for c in cells])
            # retrieval: I2 (STRtree assets) vs Ours (cell->layout)
            def retr_i2():
                cand = tree.query(aoi_geom)
                lids = {lay_ids[int(i)] for i in cand}
                hit = {ds["by_key"][(lid, y, v)] for lid in lids for y in years for v in variables
                       if (lid, y, v) in ds["by_key"]}
                return hit
            def retr_ours():
                lids = set()
                for c in cells:
                    lids.update(ds["cell_layouts"].get(c, ()))
                hit = {ds["by_key"][(lid, y, v)] for lid in lids for y in years for v in variables
                       if (lid, y, v) in ds["by_key"]}
                return hit
            for name, fn in (("I2_STRtree", retr_i2), ("Ours_cell", retr_ours)):
                t0 = time.perf_counter()
                hit = fn()
                ms = (time.perf_counter() - t0) * 1e3
                rows.append({"experiment_id": "E7", "case": exp, "aoi": aoi_id,
                             "method": name, "stage": "retrieval", "total_ms": ms,
                             "matched_assets": len(hit), "status": "ok"})
            oracle = run_method("B3", reqs, ds["by_id"], model,
                                {"execution": {"gdal_cache_mib": 32, "threads": 1,
                                               "memory_budget_mib": 256}})
            oh = output_hash(oracle.arrays, {})
            for method in ("B3", "B5", "B6", "OursV2"):
                for rep in range(reps):
                    t0 = time.perf_counter()
                    out = run_method(method, reqs, ds["by_id"], model,
                                     {"execution": {"gdal_cache_mib": 32, "threads": 1,
                                                    "memory_budget_mib": 256}})
                    ms = (time.perf_counter() - t0) * 1e3
                    rows.append({"experiment_id": "E7", "case": exp, "aoi": aoi_id,
                                 "method": method, "stage": "access", "rep": rep,
                                 "total_ms": ms, "plan_ms": out.stats.plan_ms,
                                 "read_ms": out.stats.read_ms,
                                 "logical_read_calls": out.stats.read_calls,
                                 "required_unique_blocks": out.extra["required_unique_blocks"],
                                 "planned_blocks": out.extra["planned_blocks"],
                                 "asset_windows": meta["asset_window_requests"],
                                 "logical_requests": meta["logical_requests"],
                                 "correctness_pass": output_hash(out.arrays, {}) == oh,
                                 "status": "ok"})
    df = pd.DataFrame(rows)
    df.to_csv(out_dir / "real_e7.csv", index=False)
    write_json(out_dir / "real_e7_meta.json",
               {"carbon": False, "assets": len(ds["assets"]), "cells": len(ds["cells"]),
                "years": [2018, 2021], "vars": ["NDVI", "TGSI", "Albedo"],
                "desertification_overlap": False,
                "note": "desertification product covers 73.5-107E, Naiman AOI ~120E"})
    return out_dir / "real_e7.csv"
