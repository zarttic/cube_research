"""V1.4 correctness verification: independent geometry, window and pixel oracles."""
from __future__ import annotations

import json
import random
import time
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import shapely

from ..core import ensure_dir, write_json
from ..grid import polygon_mask
from shapely.geometry import shape
from . import catalog as cat
from . import workloads as wl
from . import oracle
from .indexes import CatalogIndex, _prod_window


def _root() -> Path:
    return Path(__file__).resolve().parents[3]


def verify_windows(mode: str = "fixed", tier: int = 1, n_layouts: int = 9,
                   per_layout: int = 40) -> dict[str, Any]:
    idx = CatalogIndex(mode, tier)
    target = [l for l in idx.layouts if l["layout_id"] in idx._target_layout_ids]
    from pyproj import Transformer
    import h3

    stats = {"samples": 0, "window_equal": 0, "independent_covers_prod": 0,
             "mask_equal": 0, "mask_pixels": 0, "mask_mismatch_pixels": 0,
             "max_window_diff": 0.0}
    for l in target[:n_layouts]:
        tr = Transformer.from_crs("EPSG:4326", l["crs"], always_xy=True)
        poly = shapely.from_wkb(l["wkb"]).buffer(0.01)
        cells = sorted(h3.polygon_to_cells(h3.geo_to_h3shape(poly.__geo_interface__), 8))[:per_layout]
        for c in cells:
            wp = _prod_window(c, l, tr)
            wi = oracle.independent_window(c, l, tr)
            if wp is None or wi is None:
                continue
            stats["samples"] += 1
            stats["window_equal"] += int(wp == wi)
            stats["independent_covers_prod"] += int(oracle.window_covers(wi, wp))
            stats["max_window_diff"] = max(stats["max_window_diff"],
                                           max(abs(a - b) for a, b in zip(wp, wi)))
            ppoly = shapely.Polygon([tr.transform(lng, lat) for lat, lng in h3.cell_to_boundary(c)])
            shim = type("A", (), {"transform": l["affine"], "width": l["width"],
                                  "height": l["height"]})()
            m1 = polygon_mask(ppoly, shim, wp)
            m2 = oracle.independent_mask(c, l, wp)
            stats["mask_pixels"] += int(m1.size)
            diff = int((m1 != m2).sum())
            stats["mask_mismatch_pixels"] += diff
            stats["mask_equal"] += int(diff == 0)
    stats["mask_mismatch_ratio"] = (stats["mask_mismatch_pixels"] / stats["mask_pixels"]
                                    if stats["mask_pixels"] else 0.0)
    return stats


def verify_assets(mode: str = "fixed", tier: int = 1, nq: int = 3) -> dict[str, Any]:
    idx = CatalogIndex(mode, tier)
    idx.build(("I1", "I2", "I3", "I5", "Ours-I"))
    queries = wl.load_index_queries()
    # pick E1.2 fixed queries and Q1/Q4
    chosen = [q for q in queries if q["query_id"].startswith("E1.2_fixed")][:nq]
    chosen += [q for q in queries if q["query_id"] in ("E1.3_Q1", "E1.3_Q4")]
    rows = []
    for q in chosen:
        years = q["years"]
        variables = q["variables"]
        for iface in ("S1", "S2"):
            prepared = []
            for a in q["aois"]:
                g = shape(a["geom"])
                cells = a["cells_s1"] if iface == "S1" else wl.cells_for_geom(g, q["resolution"])
                gq = shapely.union_all([oracle.cell_polygon_ll(c) for c in cells]) if iface == "S1" else g
                prepared.append((gq, cells))
            geom = shapely.union_all([p[0] for p in prepared])
            cells_all = [c for _, cs in prepared for c in cs]
            # independent full scan over layouts, then assets by layout/year/var
            mask = (np.isin(idx.years, years) & np.isin(idx.vars, variables))
            hit_l = shapely.intersects(idx.layout_geoms, geom)
            hit_l = np.flatnonzero(hit_l)
            parts = [idx._asset_by_layout[int(li)] for li in hit_l.tolist()]
            cand = np.concatenate(parts) if parts else np.empty(0, dtype=np.int64)
            ref = cand[mask[cand]]
            ref_set = set(idx.asset_ids[ref].tolist())
            for m in ("I0", "I1", "I2", "I3", "I5", "Ours-I"):
                got = idx.assets(m, geom, years, variables, cells_all)
                got_set = set(idx.asset_ids[got].tolist())
                rows.append({"query_id": q["query_id"], "interface": iface, "method": m,
                             "ref": len(ref_set), "got": len(got_set),
                             "equal": got_set == ref_set,
                             "missing": len(ref_set - got_set),
                             "extra": len(got_set - ref_set)})
    df = pd.DataFrame(rows)
    return {"rows": rows, "all_equal": bool(df["equal"].all()),
            "max_missing": int(df["missing"].max()), "max_extra": int(df["extra"].max())}


def run_verification() -> Path:
    root = _root()
    out = ensure_dir(root / "results/v14/correctness")
    result = {"utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    for mode in ("fixed", "density"):
        result[f"windows_{mode}"] = verify_windows(mode, 1)
    for tier in (1, 3, 5):
        result[f"assets_fixed_M{tier}"] = {
            k: v for k, v in verify_assets("fixed", tier, nq=2).items() if k != "rows"}
    write_json(out / "index_oracle.json", result)
    if "assets_fixed_M5" in result:
        (out / "index_oracle_asset_rows.json").write_text(
            json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8")
    return out / "index_oracle.json"
