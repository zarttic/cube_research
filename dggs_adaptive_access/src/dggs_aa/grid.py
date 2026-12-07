"""DGGS (H3) cover, cell -> native pixel window mapping and exact cell masks.

The logic organisation is deliberately *virtual*: we never resample the COG.
A cell maps to one conservative native window per asset, plus a boolean mask
built by rasterising the projected cell polygon with the pixel-centre rule.
"""
from __future__ import annotations

import csv
import math
from pathlib import Path
from typing import Any, Iterable

import h3
import numpy as np
from pyproj import Transformer
from rasterio.features import rasterize
from rasterio.transform import Affine
from shapely.geometry import Polygon, box, shape

from .core import Asset, WindowT, clamp_window, ensure_dir, read_json


# --------------------------------------------------------------------------- #
# H3 helpers
# --------------------------------------------------------------------------- #
def aoi_cells(aoi: dict[str, Any], res: int) -> set[str]:
    geom = aoi.get("geometry", aoi)
    h3shape = h3.geo_to_h3shape({"type": geom["type"], "coordinates": geom["coordinates"]})
    return set(h3.polygon_to_cells(h3shape, res))


def cell_polygon_lonlat(cell_id: str) -> Polygon:
    ring = h3.cell_to_boundary(cell_id)  # (lat, lng)
    return Polygon([(lng, lat) for lat, lng in ring])


def cell_polygon_projected(cell_id: str, asset: Asset) -> Polygon:
    ring = h3.cell_to_boundary(cell_id)
    tr = Transformer.from_crs("EPSG:4326", asset.crs, always_xy=True)
    xs, ys = tr.transform([p[1] for p in ring], [p[0] for p in ring])
    return Polygon(zip(xs, ys))


def asset_footprint_4326(asset: Asset) -> dict[str, Any]:
    left, bottom, right, top = asset.bounds
    tr = Transformer.from_crs(asset.crs, "EPSG:4326", always_xy=True)
    ring = [(left, bottom), (right, bottom), (right, top), (left, top), (left, bottom)]
    coords = [list(tr.transform(x, y)) for x, y in ring]
    return {"type": "Polygon", "coordinates": [coords]}


def asset_cells(asset: Asset, res: int) -> set[str]:
    fp = asset_footprint_4326(asset)
    h3shape = h3.geo_to_h3shape(fp)
    return set(h3.polygon_to_cells(h3shape, res))


# --------------------------------------------------------------------------- #
# window mapping
# --------------------------------------------------------------------------- #
def polygon_window(poly: Polygon, asset: Asset) -> WindowT | None:
    """Conservative integer window covering a projected polygon."""
    minx, miny, maxx, maxy = poly.bounds
    a, b, c, d, e, f = asset.transform
    det = a * e - b * d
    if abs(det) < 1e-12:
        raise ValueError(f"non-invertible transform for {asset.asset_id}")
    # inverse affine for the four bbox corners
    cols, rows = [], []
    for x, y in ((minx, miny), (maxx, miny), (maxx, maxy), (minx, maxy)):
        dx, dy = x - c, y - f
        col = (e * dx - b * dy) / det
        row = (-d * dx + a * dy) / det
        cols.append(col)
        rows.append(row)
    r0 = int(math.floor(min(rows)))
    c0 = int(math.floor(min(cols)))
    r1 = int(math.ceil(max(rows)))
    c1 = int(math.ceil(max(cols)))
    w = clamp_window((r0, c0, r1, c1), asset.height, asset.width)
    if w[2] <= w[0] or w[3] <= w[1]:
        return None
    return w


def cell_mask(cell_id: str, asset: Asset, window: WindowT) -> np.ndarray:
    """Boolean mask of pixel centres inside the cell polygon (all_touched=False)."""
    poly = cell_polygon_projected(cell_id, asset)
    return polygon_mask(poly, asset, window)


def polygon_mask(poly: Polygon, asset: Asset, window: WindowT) -> np.ndarray:
    a, b, c, d, e, f = asset.transform
    win_tf = Affine(a, b, c + a * window[1] + b * window[0],
                    d, e, f + d * window[1] + e * window[0])
    h = window[2] - window[0]
    w = window[3] - window[1]
    if h <= 0 or w <= 0:
        return np.zeros((0, 0), dtype=bool)
    arr = rasterize(
        [(poly, 1)],
        out_shape=(h, w),
        transform=win_tf,
        fill=0,
        all_touched=False,
        dtype="uint8",
    )
    return arr.astype(bool)


def valid_mask(mask: np.ndarray, arr: np.ndarray, nodata: float | None) -> np.ndarray:
    if nodata is None:
        return mask
    return mask & (arr != nodata)


# --------------------------------------------------------------------------- #
# mapping table
# --------------------------------------------------------------------------- #
MAPPING_COLUMNS = ["cell_id", "asset_id", "r0", "c0", "r1", "c1", "cover_fraction"]


def build_mapping(
    cfg: dict[str, Any],
    assets: list[Asset],
    aoi: dict[str, Any] | None = None,
    res: int | None = None,
) -> list[dict[str, Any]]:
    root = Path(cfg["_root"])
    res = int(res if res is not None else cfg["grid"]["resolution"])
    aoi = aoi or read_json(root / cfg["data"]["aoi_file"])
    acells = aoi_cells(aoi, res)
    rows: list[dict[str, Any]] = []
    # Assets sharing a spatial layout (same scene / CRS / transform / shape /
    # block grid) reuse one cell->window template; with 26 years x 4 variables
    # this cuts projection/rasterisation work by ~2 orders of magnitude.
    groups: dict[tuple, list[Asset]] = {}
    for a in assets:
        key = (a.crs, tuple(round(v, 9) for v in a.transform), a.width, a.height,
               a.block_width, a.block_height)
        groups.setdefault(key, []).append(a)
    for key, group in groups.items():
        rep = group[0]
        cells = sorted(acells & asset_cells(rep, res))
        if not cells:
            continue
        tr = Transformer.from_crs("EPSG:4326", rep.crs, always_xy=True)
        rings = [h3.cell_to_boundary(cid) for cid in cells]
        windows: list[tuple[str, WindowT]] = []
        for cid, ring in zip(cells, rings):
            # H3 rings have 6 or 5 vertices (pentagons), so transform per cell
            # instead of building a ragged 2-D array.
            xs, ys = tr.transform([p[1] for p in ring], [p[0] for p in ring])
            poly = Polygon(zip(xs, ys))
            w = polygon_window(poly, rep)
            if w is not None:
                windows.append((cid, w))
        for asset in group:
            for cid, w in windows:
                rows.append(
                    {
                        "cell_id": cid,
                        "asset_id": asset.asset_id,
                        "r0": w[0],
                        "c0": w[1],
                        "r1": w[2],
                        "c1": w[3],
                        "cover_fraction": 0.0,
                    }
                )
    return rows


def mapping_path(cfg: dict[str, Any], res: int | None = None) -> Path:
    res = int(res if res is not None else cfg["grid"]["resolution"])
    return Path(cfg["_root"]) / cfg["data"]["grid_dir"] / f"mapping_r{res}.csv"


def save_mapping(path: str | Path, rows: list[dict[str, Any]]) -> None:
    p = Path(path)
    ensure_dir(p.parent)
    with open(p, "w", newline="", encoding="utf-8") as fh:
        wr = csv.DictWriter(fh, fieldnames=MAPPING_COLUMNS)
        wr.writeheader()
        wr.writerows(rows)


def load_mapping(path: str | Path) -> list[dict[str, Any]]:
    with open(path, "r", encoding="utf-8") as fh:
        return [
            {
                "cell_id": r["cell_id"],
                "asset_id": r["asset_id"],
                "window": (int(r["r0"]), int(r["c0"]), int(r["r1"]), int(r["c1"])),
                "cover_fraction": float(r["cover_fraction"]),
            }
            for r in csv.DictReader(fh)
        ]


def mapping_index(rows: Iterable[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    out: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        out.setdefault(r["cell_id"], []).append(r)
    return out
