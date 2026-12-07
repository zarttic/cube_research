"""Metadata catalogs M1..M5 for index/retrieval experiments (V1.4 E1.2/E1.3).

Design
------
* Two independent expansion modes, each with nested tiers M1..M5
  (1k/10k/100k/500k/1M rows):
    - ``fixed``   background assets are added outside one target AOI, so the
      hit set for that AOI is constant while catalog size grows.
    - ``density`` the same four regions receive more observations
      (sensors x acquisitions), so hits grow with catalog size.
* Assets are grouped into *layouts* (scene geometry: CRS/affine/size/block).
  Asset footprint == layout footprint.  This mirrors the real Landsat case,
  where 26 years x 4 variables share one spatial layout, and is also what makes
  layout-normalised indexes possible.
* 10% of layouts are deliberately perturbed (origin, size, pixel size, UTM
  zone) so the catalog contains irregular geometry, not a regular tiling.
* Catalog rows carry no dummy URI usable for IO (``uri`` is a placeholder and
  ``is_mock`` is true); E1 only measures catalog/index/plan cost.
"""
from __future__ import annotations

import json
import math
import random
import zlib
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Iterable

import numpy as np
from pyproj import Transformer
from shapely.geometry import Polygon, mapping
from shapely import wkb as shapely_wkb

from ..core import ensure_dir, project_root, sha256_json, write_json

TIER_SIZES = (1_000, 10_000, 100_000, 500_000, 1_000_000)
VARIABLES = ("NDVI", "TGSI", "Albedo", "Desertification")
SENSORS = ("Landsat-8/9", "Sentinel-2A/2B")
YEARS = tuple(range(2000, 2026))


# --------------------------------------------------------------------------- #
# geometry helpers
# --------------------------------------------------------------------------- #
def _utm_epsg(lon: float, lat: float) -> int:
    zone = int((lon + 180.0) // 6.0) + 1
    return (32600 if lat >= 0 else 32700) + zone


def _ll_to_xy(epsg: int, lon: float, lat: float) -> tuple[float, float]:
    tr = Transformer.from_crs("EPSG:4326", f"EPSG:{epsg}", always_xy=True)
    return tr.transform(lon, lat)


def _xy_to_ll(epsg: int, x: float, y: float) -> tuple[float, float]:
    tr = Transformer.from_crs(f"EPSG:{epsg}", "EPSG:4326", always_xy=True)
    return tr.transform(x, y)


@dataclass
class Layout:
    layout_id: str
    region_id: str
    crs: str
    epsg: int
    affine: tuple[float, float, float, float, float, float]
    width: int
    height: int
    block_width: int
    block_height: int
    bbox: tuple[float, float, float, float]          # lon/lat
    footprint_wkb: bytes
    footprint_geojson: dict[str, Any]
    target: bool

    def to_row(self) -> dict[str, Any]:
        d = asdict(self)
        d.pop("epsg")
        d.pop("footprint_geojson")
        d["affine"] = list(self.affine)
        d["bbox"] = list(self.bbox)
        return d


def _layout_from_origin(region_id: str, layout_id: str, epsg: int,
                        x0: float, y0: float, width: int, height: int,
                        pixel: float, block: int, target: bool) -> Layout:
    """x0,y0 is the top-left corner in projected coordinates."""
    corners_xy = [
        (x0, y0),
        (x0 + width * pixel, y0),
        (x0 + width * pixel, y0 - height * pixel),
        (x0, y0 - height * pixel),
    ]
    corners = [_xy_to_ll(epsg, x, y) for x, y in corners_xy]
    poly = Polygon(corners)
    if not poly.is_valid:
        poly = poly.buffer(0)
    b = poly.bounds
    return Layout(
        layout_id=layout_id,
        region_id=region_id,
        crs=f"EPSG:{epsg}",
        epsg=epsg,
        affine=(pixel, 0.0, x0, 0.0, -pixel, y0),
        width=int(width),
        height=int(height),
        block_width=int(block),
        block_height=int(block),
        bbox=(float(b[0]), float(b[1]), float(b[2]), float(b[3])),
        footprint_wkb=shapely_wkb.dumps(poly),
        footprint_geojson=mapping(poly),
        target=target,
    )


def _region_centers(mode: str, n_background: int, seed: int) -> list[dict[str, Any]]:
    rng = random.Random(seed + (11 if mode == "fixed" else 23))
    targets = [(119.6, 43.2), (120.7, 43.9), (121.6, 42.9), (122.4, 44.2)]
    regions: list[dict[str, Any]] = []
    for i, (lon, lat) in enumerate(targets):
        regions.append({"region_id": f"{mode[0]}_t{i:02d}", "lon": lon, "lat": lat,
                        "target": True})
    # background centres: a wide but realistic China / East-Asia window, kept
    # away from the target AOI so fixed-hit sets really are fixed.
    tries = 0
    while len(regions) < len(targets) + n_background and tries < n_background * 40:
        tries += 1
        lon = rng.uniform(98.0, 132.0)
        lat = rng.uniform(30.0, 50.0)
        if mode == "fixed":
            if any(abs(lon - t[0]) < 4.0 and abs(lat - t[1]) < 4.0 for t in targets):
                continue
        else:
            # density mode stays inside the four target regions' neighbourhood
            continue
        regions.append({"region_id": f"{mode[0]}_b{len(regions):03d}",
                        "lon": lon, "lat": lat, "target": False})
    return regions


def _build_layouts(mode: str, regions: list[dict[str, Any]], seed: int,
                   scenes=(3, 3), width=2048, height=2048, pixel=30.0,
                   overlap=256) -> list[Layout]:
    rng = random.Random(seed)
    layouts: list[Layout] = []
    cols, rows = scenes
    base_span_x = (cols * width - (cols - 1) * overlap) * pixel
    base_span_y = (rows * height - (rows - 1) * overlap) * pixel
    for reg in regions:
        epsg = _utm_epsg(reg["lon"], reg["lat"])
        cx, cy = _ll_to_xy(epsg, reg["lon"], reg["lat"])
        ox, oy = cx - base_span_x / 2.0, cy + base_span_y / 2.0
        for r in range(rows):
            for c in range(cols):
                lid = f"{reg['region_id']}_s{r}{c}"
                x0 = ox + c * (width - overlap) * pixel
                y0 = oy - r * (height - overlap) * pixel
                w, h, px, eps = width, height, pixel, epsg
                # 10% perturbation: different size, resolution, origin or UTM.
                if rng.random() < 0.10:
                    k = rng.random()
                    if k < 0.35:
                        w = int(width * rng.uniform(0.8, 1.2))
                        h = int(height * rng.uniform(0.8, 1.2))
                    elif k < 0.60:
                        px = float(rng.choice([10.0, 20.0, 60.0]))
                    elif k < 0.85:
                        x0 += rng.uniform(-0.25, 0.25) * width * pixel
                        y0 += rng.uniform(-0.25, 0.25) * height * pixel
                    else:
                        # same physical place, adjacent UTM zone
                        eps = epsg + (1 if epsg < 32660 else -1)
                        x2, y2 = _ll_to_xy(eps, reg["lon"], reg["lat"])
                        x0 = x2 - base_span_x / 2.0 + c * (width - overlap) * pixel
                        y0 = y2 + base_span_y / 2.0 - r * (height - overlap) * pixel
                layout = _layout_from_origin(
                    reg["region_id"], lid, eps, x0, y0, w, h, px, 512, reg["target"])
                layouts.append(layout)
    return layouts


# --------------------------------------------------------------------------- #
# asset generation
# --------------------------------------------------------------------------- #
ASSET_COLUMNS = [
    "asset_id", "layout_id", "region_id", "acquired_at", "year", "variable",
    "sensor", "footprint_wkb", "bbox", "crs_wkt", "affine", "width", "height",
    "band", "block_width", "block_height", "nodata", "dtype", "uri", "is_mock",
    "rank", "tier", "mode",
]

DTYPE = {"NDVI": "float32", "TGSI": "float32", "Albedo": "float32",
         "Desertification": "int16"}
NODATA = {"NDVI": -9999.0, "TGSI": -9999.0, "Albedo": -9999.0,
          "Desertification": -1.0}


def _tier_of(rank: int) -> int:
    for i, s in enumerate(TIER_SIZES, start=1):
        if rank < s:
            return i
    return len(TIER_SIZES)


def _asset_row(layout: Layout, mode: str, year: int, var: str, sensor: str,
               acq: int, rank: int) -> dict[str, Any]:
    day = 10 + (acq * 7) % 18
    aid = f"{layout.layout_id}_{year}_{var}_{sensor.split('-')[0]}_{acq:03d}"
    return {
        "asset_id": aid,
        "layout_id": layout.layout_id,
        "region_id": layout.region_id,
        "acquired_at": f"{year:04d}-07-{day:02d}",
        "year": int(year),
        "variable": var,
        "sensor": sensor,
        "footprint_wkb": layout.footprint_wkb,
        "bbox": list(layout.bbox),
        "crs_wkt": layout.crs,
        "affine": list(layout.affine),
        "width": int(layout.width),
        "height": int(layout.height),
        "band": 1,
        "block_width": int(layout.block_width),
        "block_height": int(layout.block_height),
        "nodata": NODATA[var],
        "dtype": DTYPE[var],
        "uri": f"mock://v14/{mode}/{layout.layout_id}/{year}/{var}/{sensor}/{acq}",
        "is_mock": True,
        "rank": int(rank),
        "tier": _tier_of(rank),
        "mode": mode,
    }


def _iter_fixed(layouts: list[Layout], seed: int) -> Iterable[dict[str, Any]]:
    """Target hits first (constant across tiers), then background assets."""
    target = [l for l in layouts if l.target]
    background = [l for l in layouts if not l.target]
    rank = 0
    for layout in target:
        for year in (2010, 2011, 2012):
            for var in ("NDVI", "TGSI"):
                for acq in (0, 1):
                    yield _asset_row(layout, "fixed", year, var, SENSORS[0], acq, rank)
                    rank += 1
    # background: one product per (layout, year, variable, sensor).  Landsat
    # 2000..2025 gives ~468k rows; a second sensor on half the layouts takes the
    # stream past 1M.
    for layout in background:
        for year in YEARS:
            for var in VARIABLES:
                yield _asset_row(layout, "fixed", year, var, SENSORS[0], 0, rank)
                rank += 1
                if rank >= TIER_SIZES[-1]:
                    return
    for layout in background:
        if zlib.crc32(layout.layout_id.encode()) % 2:
            continue
        for year in YEARS[::2]:
            for var in VARIABLES:
                yield _asset_row(layout, "fixed", year, var, SENSORS[1], 0, rank)
                rank += 1
                if rank >= TIER_SIZES[-1]:
                    return
    # top up to exactly 1M with a second acquisition stream
    for layout in background:
        for year in reversed(YEARS):
            for var in VARIABLES:
                yield _asset_row(layout, "fixed", year, var, SENSORS[1], 1, rank)
                rank += 1
                if rank >= TIER_SIZES[-1]:
                    return


def _iter_density(layouts: list[Layout], seed: int,
                  acquisitions: int = 140) -> Iterable[dict[str, Any]]:
    """Round-major: each round adds one acquisition per (layout, year, var,
    sensor).  Tiers therefore grow hit counts smoothly with catalog size."""
    target = [l for l in layouts if l.target]
    rank = 0
    for acq in range(acquisitions):
        for layout in target:
            for sensor in SENSORS:
                for year in YEARS:
                    for var in VARIABLES:
                        yield _asset_row(layout, "density", year, var, sensor, acq, rank)
                        rank += 1
                        if rank >= TIER_SIZES[-1]:
                            return


# --------------------------------------------------------------------------- #
# public API
# --------------------------------------------------------------------------- #
def catalog_dir(cfg: dict[str, Any] | None = None) -> Path:
    root = project_root()
    return root / "manifests/v14"


def build_catalogs(seed: int = 20261202, force: bool = False) -> dict[str, Any]:
    import pandas as pd

    out = ensure_dir(catalog_dir())
    meta_path = out / "catalog_meta.json"
    if meta_path.exists() and not force:
        return json.loads(meta_path.read_text(encoding="utf-8"))

    summary: dict[str, Any] = {"seed": int(seed), "tier_sizes": list(TIER_SIZES),
                               "modes": {}}
    specs = {
        "fixed": {"background": 520, "acquisitions": None},
        "density": {"background": 0, "acquisitions": 140},
    }
    for mode, spec in specs.items():
        regions = _region_centers(mode, spec["background"], seed)
        layouts = _build_layouts(mode, regions, seed + 7)
        layout_df = pd.DataFrame([l.to_row() for l in layouts])
        layout_df.to_parquet(out / f"layouts_{mode}.parquet", index=False)

        rows: list[dict[str, Any]] = []
        it = (_iter_fixed(layouts, seed) if mode == "fixed"
              else _iter_density(layouts, seed, spec["acquisitions"]))
        for row in it:
            rows.append(row)
        df = pd.DataFrame(rows, columns=ASSET_COLUMNS)
        df["year"] = df["year"].astype("int16")
        df["tier"] = df["tier"].astype("int8")
        path = out / f"assets_{mode}.parquet"
        df.to_parquet(path, index=False)

        # AOIs: central scene footprint of each target layout.
        aoi_dir = ensure_dir(out / "aoi")
        for reg in regions:
            if not reg["target"]:
                continue
            central = next(l for l in layouts
                           if l.region_id == reg["region_id"] and l.layout_id.endswith("s11"))
            geojson = {"type": "Feature",
                       "properties": {"region_id": reg["region_id"],
                                      "lon": reg["lon"], "lat": reg["lat"]},
                       "geometry": central.footprint_geojson}
            write_json(aoi_dir / f"{reg['region_id']}.geojson", geojson)

        summary["modes"][mode] = {
            "assets": int(len(df)),
            "layouts": int(len(layout_df)),
            "regions": len(regions),
            "target_regions": [r["region_id"] for r in regions if r["target"]],
            "assets_path": str(path),
            "layouts_path": str(out / f"layouts_{mode}.parquet"),
            "asset_bytes": int(path.stat().st_size),
            "layout_bytes": int((out / f"layouts_{mode}.parquet").stat().st_size),
            "tier_counts": {f"M{i}": int((df["rank"] < s).sum())
                            for i, s in enumerate(TIER_SIZES, start=1)},
            "hit_counts_region0_1y1v": _hit_counts(df, layouts, mode),
        }
    write_json(meta_path, summary)
    return summary


def _hit_counts(df, layouts: list[Layout], mode: str) -> dict[str, int]:
    """Assets in region 0 for 2010/NDVI, by tier (T_asset hit proxy)."""
    target_ids = {l.layout_id for l in layouts
                  if l.target and l.region_id.endswith("_t00")}
    mask = df["layout_id"].isin(target_ids) & (df["year"] == 2010) & (df["variable"] == "NDVI")
    sub = df[mask]
    return {f"M{i}": int((sub["rank"] < s).sum())
            for i, s in enumerate(TIER_SIZES, start=1)}


def load_catalog(mode: str, tier: int | None = None):
    import pandas as pd

    out = catalog_dir()
    df = pd.read_parquet(out / f"assets_{mode}.parquet")
    if tier is not None:
        df = df[df["rank"] < TIER_SIZES[tier - 1]].reset_index(drop=True)
    layouts = pd.read_parquet(out / f"layouts_{mode}.parquet")
    return df, layouts


def load_layouts(mode: str):
    import pandas as pd

    return pd.read_parquet(catalog_dir() / f"layouts_{mode}.parquet")


def load_aoi(mode: str, region_id: str | None = None) -> dict[str, Any]:
    d = catalog_dir() / "aoi"
    if region_id is None:
        files = sorted(d.glob("*.geojson"))
        if not files:
            raise FileNotFoundError(d)
        path = files[0]
    else:
        path = d / f"{region_id}.geojson"
    return json.loads(path.read_text(encoding="utf-8"))
