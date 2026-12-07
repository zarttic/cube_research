"""Deterministic V1.4 query manifests (E1.2, E1.3, E2.x).

Every query is a pure description: AOI geometry, cell list, year set and
variable set.  All methods and all interfaces consume the same frozen manifest.
"""
from __future__ import annotations

import json
import math
import random
from pathlib import Path
from typing import Any

import h3
import numpy as np
import shapely
from pyproj import Transformer
from shapely.geometry import Polygon, box, mapping, shape

from ..core import ensure_dir, write_json
from . import catalog as cat

VARS = list(cat.VARIABLES)
YEARS26 = list(range(2000, 2026))


# --------------------------------------------------------------------------- #
# geometry helpers
# --------------------------------------------------------------------------- #
def _layout_xy_bounds(layout: dict[str, Any]):
    a, b, c, d, e, f = layout["affine"]
    x0, y0 = c, f
    x1, y1 = c + a * layout["width"], f + e * layout["height"]
    return min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1)


def _box_4326(layout: dict[str, Any], x0, y0, x1, y1) -> Polygon:
    tr = Transformer.from_crs(layout["crs"], "EPSG:4326", always_xy=True)
    pts = [tr.transform(x, y) for x, y in ((x0, y0), (x1, y0), (x1, y1), (x0, y1))]
    return Polygon(pts)


def sub_aois(layout: dict[str, Any], k: int = 5) -> list[dict[str, Any]]:
    minx, miny, maxx, maxy = _layout_xy_bounds(layout)
    dx, dy = (maxx - minx) / k, (maxy - miny) / k
    out = []
    for i in range(k):
        for j in range(k):
            poly = _box_4326(layout, minx + j * dx, miny + i * dy,
                             minx + (j + 1) * dx, miny + (i + 1) * dy)
            out.append({"aoi_id": f"{layout['layout_id']}_a{i}{j}",
                        "region_id": layout["region_id"],
                        "geom": poly, "layout": layout})
    return out


def irregular_aois(layout: dict[str, Any]) -> list[dict[str, Any]]:
    minx, miny, maxx, maxy = _layout_xy_bounds(layout)
    w, h = maxx - minx, maxy - miny
    out = []
    # 1. polygon with a hole
    outer = _box_4326(layout, minx + 0.1 * w, miny + 0.1 * h,
                      minx + 0.6 * w, miny + 0.6 * h)
    inner = _box_4326(layout, minx + 0.25 * w, miny + 0.25 * h,
                      minx + 0.45 * w, miny + 0.45 * h)
    out.append({"aoi_id": f"{layout['layout_id']}_hole", "kind": "hole",
                "geom": outer.difference(inner)})
    # 2. thin strip
    out.append({"aoi_id": f"{layout['layout_id']}_thin", "kind": "thin",
                "geom": _box_4326(layout, minx + 0.1 * w, miny + 0.45 * h,
                                  minx + 0.9 * w, miny + 0.48 * h)})
    # 3. multi-polygon (two disjoint blocks)
    p1 = _box_4326(layout, minx + 0.05 * w, miny + 0.05 * h,
                   minx + 0.30 * w, miny + 0.30 * h)
    p2 = _box_4326(layout, minx + 0.55 * w, miny + 0.55 * h,
                   minx + 0.85 * w, miny + 0.85 * h)
    out.append({"aoi_id": f"{layout['layout_id']}_multi", "kind": "multi",
                "geom": shapely.union(p1, p2)})
    # 4. rotated / diagonal band crossing the scene
    tr = Transformer.from_crs(layout["crs"], "EPSG:4326", always_xy=True)
    band = Polygon([tr.transform(*pt) for pt in [
        (minx + 0.1 * w, miny + 0.1 * h),
        (minx + 0.9 * w, miny + 0.7 * h),
        (minx + 0.9 * w, miny + 0.8 * h),
        (minx + 0.1 * w, miny + 0.2 * h),
    ]])
    out.append({"aoi_id": f"{layout['layout_id']}_diag", "kind": "diagonal",
                "geom": band})
    return out


def cells_for_geom(geom, res: int = 8, n: int | None = None, seed: int = 0,
                   buffer_deg: float = 0.0) -> list[str]:
    g = geom.buffer(buffer_deg) if buffer_deg else geom
    try:
        hshape = h3.geo_to_h3shape(g.__geo_interface__)
        cells = sorted(h3.polygon_to_cells(hshape, res))
    except Exception:
        cells = []
    if n is not None and len(cells) > n:
        rng = random.Random(seed)
        cells = sorted(rng.sample(cells, n))
    return cells


def _target_layouts():
    layouts = cat.load_layouts("fixed")
    aoi_dir = cat.catalog_dir() / "aoi"
    regions = {p.stem for p in aoi_dir.glob("*.geojson")}
    ld = [{**l, "affine": tuple(float(v) for v in l["affine"]),
           "bbox": tuple(float(v) for v in l["bbox"])}
          for l in layouts.to_dict("records")]
    central = [l for l in ld if l["layout_id"].endswith("s11") and l["region_id"] in regions]
    return sorted(central, key=lambda x: x["layout_id"])


# --------------------------------------------------------------------------- #
# E1.2 / E1.3
# --------------------------------------------------------------------------- #
def build_index_queries() -> list[dict[str, Any]]:
    layouts = _target_layouts()
    subs: dict[str, list[dict[str, Any]]] = {}
    for l in layouts:
        subs[l["region_id"]] = sub_aois(l, k=5)
    all_subs = [a for v in subs.values() for a in v]
    by_region = {r: v for r, v in subs.items()}
    regions = sorted(by_region)
    central = {r: by_region[r][12] for r in regions}   # middle sub-AOI

    queries: list[dict[str, Any]] = []

    # ---- E1.2: fixed 100 cells / 1 year / 1 variable, both interfaces ----
    base = central[regions[0]]
    base_cells = cells_for_geom(base["geom"], 8, n=100, seed=11)
    for b in range(10):
        year = 2010 + (b % 10)
        var = VARS[b % 4]
        queries.append({
            "query_id": f"E1.2_fixed_b{b:02d}",
            "suite": "E1.2", "mode": "fixed", "Q": "E1.2",
            "aois": [{"aoi_id": base["aoi_id"], "geom": mapping(base["geom"]),
                      "cells_s1": base_cells,
                      "cells_s2": cells_for_geom(base["geom"], 8, seed=b)}],
            "years": [year], "variables": [var], "resolution": 8,
            "acq_limit": 1,
        })
    # 10 / 1000 cell variants on the full central scene footprint
    full = layouts[0]
    full_aoi = shapely.from_wkb(full["footprint_wkb"])
    for ncell in (10, 1000):
        cells = cells_for_geom(full_aoi, 8, n=ncell, seed=100 + ncell)
        for b in range(5):
            queries.append({
                "query_id": f"E1.2_n{ncell}_b{b:02d}",
                "suite": "E1.2", "mode": "fixed", "Q": f"E1.2_n{ncell}",
                "aois": [{"aoi_id": full["layout_id"], "geom": mapping(full_aoi),
                          "cells_s1": cells,
                          "cells_s2": cells_for_geom(full_aoi, 8, seed=b)}],
                "years": [2012 + b % 3], "variables": [VARS[b % 4]],
                "resolution": 8, "acq_limit": 1,
            })

    # ---- E1.3 Q1..Q7 ----
    q1 = central[regions[0]]
    q1_cells = cells_for_geom(q1["geom"], 8, n=100, seed=21)
    queries.append({"query_id": "E1.3_Q1", "suite": "E1.3", "mode": "fixed",
                    "Q": "Q1", "aois": [{"aoi_id": q1["aoi_id"],
                                         "geom": mapping(q1["geom"]),
                                         "cells_s1": q1_cells,
                                         "cells_s2": cells_for_geom(q1["geom"], 8)}],
                    "years": [2010], "variables": [VARS[0]], "resolution": 8,
                    "acq_limit": 1})
    queries.append({"query_id": "E1.3_Q2", "suite": "E1.3", "mode": "fixed",
                    "Q": "Q2", "aois": [{"aoi_id": q1["aoi_id"],
                                         "geom": mapping(q1["geom"]),
                                         "cells_s1": q1_cells,
                                         "cells_s2": cells_for_geom(q1["geom"], 8)}],
                    "years": YEARS26, "variables": [VARS[0]], "resolution": 8,
                    "acq_limit": 1})

    pick10 = [central[r] for r in regions] + all_subs[:6]
    pick10 = pick10[:10]
    queries.append(_multi_query("E1.3_Q3", "Q3", pick10, YEARS26, [VARS[0]],
                                100, 30))
    queries.append(_multi_query("E1.3_Q4", "Q4", pick10, YEARS26, VARS,
                                100, 40))
    queries.append(_multi_query("E1.3_Q5", "Q5", all_subs[:100], YEARS26, VARS,
                                50, 50))

    # Q6: fixed geographic area, three resolutions
    q6_aois = [central[r] for r in regions]
    q6 = [r for r in regions]
    for res in (6, 7, 8):
        queries.append(_multi_query(f"E1.3_Q6_r{res}", f"Q6_r{res}", q6_aois,
                                    list(range(2010, 2023)), VARS, None, 60,
                                    resolution=res, all_cover=True))
    # Q7: irregular AOIs
    irregular = []
    for r in regions:
        irregular.extend(irregular_aois(central[r]["layout"])[:1])
    queries.append(_multi_query("E1.3_Q7", "Q7", irregular,
                                list(range(2010, 2023)), VARS, None, 70,
                                all_cover=True))
    return queries


def _multi_query(qid, q, aois, years, variables, cells_per_aoi, seed,
                 resolution=8, all_cover=False) -> dict[str, Any]:
    out = []
    for i, a in enumerate(aois):
        geom = a.get("geom")
        if not isinstance(geom, Polygon) and not hasattr(geom, "geoms"):
            geom = shape(geom)
        if all_cover:
            s1 = cells_for_geom(geom, resolution)
            s2 = s1
        else:
            s1 = cells_for_geom(geom, resolution, n=cells_per_aoi, seed=seed + i)
            s2 = cells_for_geom(geom, resolution)
        out.append({"aoi_id": a["aoi_id"], "geom": mapping(geom),
                    "cells_s1": s1, "cells_s2": s2})
    return {"query_id": qid, "suite": "E1.3", "mode": "fixed", "Q": q,
            "aois": out, "years": years, "variables": variables,
            "resolution": resolution, "acq_limit": 1}


def save_index_queries() -> Path:
    qs = build_index_queries()
    path = ensure_dir(cat.catalog_dir() / "queries") / "index_queries.json"
    write_json(path, {"queries": qs, "count": len(qs)})
    return path


def load_index_queries() -> list[dict[str, Any]]:
    path = cat.catalog_dir() / "queries" / "index_queries.json"
    return json.loads(path.read_text(encoding="utf-8"))["queries"]
