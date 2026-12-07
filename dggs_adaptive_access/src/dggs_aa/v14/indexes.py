"""Fair catalog indexes for V1.4 E1.2/E1.3.

Implemented methods
-------------------
I0  linear scan (Python loop) with time/variable filter + exact intersects
I1  vectorised bbox filter + exact intersects
I2  shapely STRtree over *asset* footprints + time/variable filter
I3  rectangular-grid inverted index on layouts (0.01 deg ~ H3 r8 area)
I5  STRtree over layouts + precomputed (cell, layout) native windows
Ours-I  H3 coarse (r5) inverted layout index + precomputed r8 windows

The layout normalisation is identical where the design allows it (I3/I5/Ours),
so the comparison isolates the spatial index rather than precomputation.
All methods return exactly the same asset set (verified by an independent
oracle) and, for T_plan, the same (cell, asset, window) structure.
"""
from __future__ import annotations

import hashlib
import math
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable

import numpy as np
import pandas as pd
import shapely
from shapely.geometry import Polygon

from ..core import WindowT, ensure_dir
from ..grid import polygon_window
from . import catalog as cat
from .oracle import independent_window

GRID_DEG = 0.01                      # ~0.81 km2 at 43N, close to H3 r8 (0.737)
H3_COARSE_RES = 5                    # ~252 km2 candidate cells


def _layout_dicts(layouts: pd.DataFrame) -> list[dict[str, Any]]:
    out = []
    for row in layouts.itertuples(index=False):
        out.append({
            "layout_id": row.layout_id,
            "region_id": row.region_id,
            "crs": row.crs,
            "affine": tuple(float(v) for v in row.affine),
            "width": int(row.width),
            "height": int(row.height),
            "block_width": int(row.block_width),
            "block_height": int(row.block_height),
            "bbox": tuple(float(v) for v in row.bbox),
            "wkb": row.footprint_wkb,
        })
    return out


def _bbox_intersects(bbox: np.ndarray, geom) -> np.ndarray:
    """bbox: (N,4) minx,miny,maxx,maxy; geom: shapely with .bounds."""
    minx, miny, maxx, maxy = geom.bounds
    return ~((bbox[:, 2] < minx) | (bbox[:, 0] > maxx)
             | (bbox[:, 3] < miny) | (bbox[:, 1] > maxy))


def _prod_window(cell: str, layout: dict[str, Any], tr) -> WindowT | None:
    """Production window: identical maths to ``grid.cell_polygon_projected`` +
    ``grid.polygon_window`` (same transformer, same code path)."""
    import h3

    ring = h3.cell_to_boundary(cell)
    xs, ys = tr.transform([p[1] for p in ring], [p[0] for p in ring])
    poly = Polygon(zip(xs, ys))
    shim = type("A", (), {"transform": layout["affine"],
                          "height": layout["height"],
                          "width": layout["width"],
                          "asset_id": layout["layout_id"]})()
    return polygon_window(poly, shim)


@dataclass
class IndexBuild:
    method: str
    build_ms: float
    payload_bytes: int
    detail: dict[str, Any] = field(default_factory=dict)


class CatalogIndex:
    def __init__(self, mode: str, tier: int):
        t0 = time.perf_counter()
        self.mode = mode
        self.tier = tier
        self.df, layout_df = cat.load_catalog(mode, tier)
        self.layouts = _layout_dicts(layout_df)
        self.layout_df = layout_df
        self.load_ms = (time.perf_counter() - t0) * 1e3

        self.layout_id_to_idx = {l["layout_id"]: i for i, l in enumerate(self.layouts)}
        self.lid_idx = np.asarray(
            [self.layout_id_to_idx[x] for x in self.df["layout_id"].to_numpy()],
            dtype=np.int32)
        self.years = self.df["year"].to_numpy(dtype=np.int16)
        self.vars = self.df["variable"].to_numpy()
        self.asset_ids = self.df["asset_id"].to_numpy()
        self.rank = self.df["rank"].to_numpy(dtype=np.int32)
        self.layout_bbox = np.asarray([l["bbox"] for l in self.layouts], dtype=np.float64)
        self.asset_bbox = self.layout_bbox[self.lid_idx]
        self.layout_geoms = shapely.from_wkb(
            np.asarray([l["wkb"] for l in self.layouts], dtype=object))
        self._asset_geom = None
        self._tree_assets = None
        self._tree_layouts = None
        self._grid_post = None
        self._coarse_post = None
        self._cell_layout: dict[int, dict[str, list[tuple[int, WindowT]]]] = {8: {}, 7: {}, 6: {}}
        self._window_map: dict[int, dict[tuple[str, int], WindowT]] = {8: {}, 7: {}, 6: {}}
        self._target_layout_ids = self._find_target_layouts()
        self._target_layout_idxs = np.asarray(
            sorted(self.layout_id_to_idx[x] for x in self._target_layout_ids
                   if x in self.layout_id_to_idx), dtype=np.int32)
        self._lookup: dict[tuple[int, int, str], list[str]] = {}
        self._idx_lookup: dict[tuple[int, int, str], np.ndarray] = {}
        self._asset_by_layout: list[np.ndarray] = []
        self._yvidx: dict[tuple[int, str], np.ndarray] = {}
        self._exact_cells: np.ndarray | None = None
        self._exact_layouts: np.ndarray | None = None
        self._csr_keys: np.ndarray | None = None
        self._csr_ptr: np.ndarray | None = None
        self._csr_vals: np.ndarray | None = None
        self._cell_mask: dict[int, dict[str, int]] = {}
        self._mask_layouts: np.ndarray | None = None
        self._mask_keys: dict[int, np.ndarray] = {}
        self._mask_vals: dict[int, np.ndarray] = {}
        self._onfly_cache: dict[tuple[str, int], WindowT | None] = {}
        self._tr: dict[int, Any] = {}
        self.builds: dict[str, IndexBuild] = {}

    # ------------------------------------------------------------------ #
    def _find_target_layouts(self) -> set[str]:
        # Target layouts are those whose region is one of the catalog AOIs.
        aoi_dir = cat.catalog_dir() / "aoi"
        target_regions = {p.stem for p in aoi_dir.glob("*.geojson")}
        return set(self.layout_df.loc[
            self.layout_df["region_id"].isin(target_regions), "layout_id"])

    def asset_geoms(self):
        if self._asset_geom is None:
            self._asset_geom = [self.layout_geoms[i] for i in self.lid_idx]
        return self._asset_geom

    # ------------------------------------------------------------------ #
    def build(self, methods: Iterable[str] = ("I1", "I2", "I3", "I5", "Ours-I")):
        methods = set(methods)
        out_dir = ensure_dir(cat.catalog_dir().parent.parent / "results/v14/index"
                             / f"{self.mode}_M{self.tier}")
        if self.rank.size < 2_000_000:
            pass
        if "I1" in methods:
            self.builds["I1"] = IndexBuild("I1", 0.0, 0, {"note": "scans catalog"})
        if "I2" in methods:
            t0 = time.perf_counter()
            self._tree_assets = shapely.STRtree(self.asset_geoms())
            self.builds["I2"] = IndexBuild(
                "I2", (time.perf_counter() - t0) * 1e3,
                int(self.rank.size * 40),
                {"structure": "STRtree(assets)", "entries": int(self.rank.size)})
        if "I5" in methods:
            t0 = time.perf_counter()
            self._tree_layouts = shapely.STRtree(self.layout_geoms)
            payload = self._save_layout_payload(out_dir / "layout_payload.parquet")
            self.builds["I5"] = IndexBuild(
                "I5", (time.perf_counter() - t0) * 1e3, payload,
                {"structure": "STRtree(layouts)", "entries": len(self.layouts)})
        if "I3" in methods:
            t0 = time.perf_counter()
            self._grid_post = self._build_grid()
            payload = self._save_postings(out_dir / "grid_postings.npz", self._grid_post)
            self.builds["I3"] = IndexBuild(
                "I3", (time.perf_counter() - t0) * 1e3, payload,
                {"grid_deg": GRID_DEG, "postings": int(sum(len(v) for v in self._grid_post.values()))})
        if "Ours-I" in methods:
            t0 = time.perf_counter()
            self._build_coarse()
            self._build_cell_windows()
            payload = (self._save_postings(out_dir / "h3_postings.npz", self._coarse_post)
                       + self._save_cell_windows(out_dir / "cell_layout.parquet"))
            self.builds["Ours-I"] = IndexBuild(
                "Ours-I", (time.perf_counter() - t0) * 1e3, payload,
                {"coarse_res": H3_COARSE_RES,
                 "coarse_postings": int(sum(len(v) for v in self._coarse_post.values())),
                 "cell_layout_rows": sum(len(m) for m in self._window_map.values())})
        if "Ours-I2" in methods:
            t0 = time.perf_counter()
            self._build_exact_postings(out_dir)
            if not self._window_map[8]:
                self._build_cell_windows()
            payload = (out_dir.parent / self.mode / "exact_r8.npz").stat().st_size
            self.builds["Ours-I2"] = IndexBuild(
                "Ours-I2", (time.perf_counter() - t0) * 1e3, payload,
                {"structure": "exact r8 cell->layout postings",
                 "postings": int(self._exact_cells.size) if self._exact_cells is not None else 0,
                 "cell_layout_rows": sum(len(m) for m in self._window_map.values())})
        self._build_asset_lookup()
        return self.builds

    # ------------------------------------------------------------------ #
    def _save_layout_payload(self, path: Path) -> int:
        import pyarrow as pa
        import pyarrow.parquet as pq

        cols = {"layout_id": [l["layout_id"] for l in self.layouts],
                "bbox": [l["bbox"] for l in self.layouts]}
        pq.write_table(pa.table(cols), path)
        return path.stat().st_size

    def _save_postings(self, path: Path, post: dict[int, list[int]]) -> int:
        keys = np.fromiter(post.keys(), dtype=np.int64, count=len(post))
        vals = np.fromiter((x for v in post.values() for x in v), dtype=np.int64)
        ptr = np.cumsum([0] + [len(v) for v in post.values()])
        np.savez_compressed(path, keys=keys, vals=vals, ptr=ptr)
        return path.with_suffix(".npz").stat().st_size

    def _save_cell_windows(self, path: Path) -> int:
        import pyarrow as pa
        import pyarrow.parquet as pq

        cells, lids, res_l, ws = [], [], [], []
        for res, m in self._window_map.items():
            for (cell, lid), w in m.items():
                cells.append(cell)
                lids.append(lid)
                res_l.append(res)
                ws.append(w)
        pq.write_table(pa.table({"cell_id": cells, "layout_idx": lids, "res": res_l,
                                 "r0": [w[0] for w in ws], "c0": [w[1] for w in ws],
                                 "r1": [w[2] for w in ws], "c1": [w[3] for w in ws]}), path)
        return path.stat().st_size

    def _build_grid(self) -> dict[int, list[int]]:
        post: dict[int, list[int]] = {}
        for li, l in enumerate(self.layouts):
            minx, miny, maxx, maxy = l["bbox"]
            gx0 = int(math.floor((minx + 180.0) / GRID_DEG))
            gx1 = int(math.floor((maxx + 180.0) / GRID_DEG))
            gy0 = int(math.floor((miny + 90.0) / GRID_DEG))
            gy1 = int(math.floor((maxy + 90.0) / GRID_DEG))
            for gy in range(gy0, gy1 + 1):
                base = gy * 1_000_000
                for gx in range(gx0, gx1 + 1):
                    post.setdefault(base + gx, []).append(li)
        return post

    def _build_coarse(self):
        import h3

        post: dict[int, list[int]] = {}
        for li, l in enumerate(self.layouts):
            import shapely.geometry as sg

            poly = shapely.from_wkb(l["wkb"]).buffer(0.25)
            shape = h3.geo_to_h3shape(poly.__geo_interface__)
            for c in h3.polygon_to_cells(shape, H3_COARSE_RES):
                post.setdefault(int(c, 16), []).append(li)
        self._coarse_post = post

    def _build_exact_postings(self, out_dir: Path):
        """Exact r8 cell->layout postings, built once per catalog mode.

        For every layout, cover its footprint at r8 with a small buffer, then
        keep only cells that truly intersect the footprint (vectorised shapely).
        A query cell therefore maps directly to the layouts covering it, with no
        R-tree and no per-query geometry filter for S1.
        """
        import h3

        cache = out_dir.parent / self.mode / "exact_r8.npz"
        cache.parent.mkdir(parents=True, exist_ok=True)
        if cache.exists():
            z = np.load(cache)
            self._exact_cells = z["cells"]
            self._exact_layouts = z["layouts"]
            return
        cells_all: list[np.ndarray] = []
        lays_all: list[np.ndarray] = []
        for li, l in enumerate(self.layouts):
            poly = shapely.from_wkb(l["wkb"])
            shape = h3.geo_to_h3shape(poly.buffer(0.01).__geo_interface__)
            cells = list(h3.polygon_to_cells(shape, 8))
            if not cells:
                continue
            cell_polys = [Polygon([(lng, lat) for lat, lng in h3.cell_to_boundary(c)])
                          for c in cells]
            hit = shapely.intersects(poly, cell_polys)
            keep = [c for c, ok in zip(cells, hit) if ok]
            if not keep:
                continue
            cells_all.append(np.asarray([int(c, 16) for c in keep], dtype=np.int64))
            lays_all.append(np.full(len(keep), li, dtype=np.int32))
        if not cells_all:
            self._exact_cells = np.empty(0, dtype=np.int64)
            self._exact_layouts = np.empty(0, dtype=np.int32)
        else:
            cells = np.concatenate(cells_all)
            lays = np.concatenate(lays_all)
            order = np.argsort(cells, kind="stable")
            self._exact_cells = cells[order]
            self._exact_layouts = lays[order]
        np.savez_compressed(cache, cells=self._exact_cells, layouts=self._exact_layouts)

    def _exact_layouts_for_cells(self, cells: list[str], res: int = 8) -> np.ndarray:
        if not cells:
            return np.empty(0, dtype=np.int64)
        lids: list[int] = []
        d = self._cell_mask.get(res, {})
        masks = list(map(d.get, cells))
        m = 0
        for b in masks:
            if b:
                m |= b
        if m and self._mask_layouts is not None:
            ml = self._mask_layouts.tolist()
            while m:
                lsb = m & -m
                lids.append(int(ml[lsb.bit_length() - 1]))
                m ^= lsb
        missing = [c for c, b in zip(cells, masks) if b is None]
        if missing:
            # rare fallback: exact geometry for cells outside the precomputed target AOIs
            for c in missing:
                from .oracle import cell_polygon_ll

                poly = cell_polygon_ll(c)
                hit = shapely.intersects(self.layout_geoms, poly)
                lids.extend(np.flatnonzero(hit).tolist())
        if not lids:
            return np.empty(0, dtype=np.int64)
        return np.unique(np.asarray(lids, dtype=np.int64))

    def _build_cell_windows(self):
        import h3
        from pyproj import Transformer

        for li in self._target_layout_idxs:
            l = self.layouts[int(li)]
            tr = Transformer.from_crs("EPSG:4326", l["crs"], always_xy=True)
            poly = shapely.from_wkb(l["wkb"])
            a, b, c, d, e, f = l["affine"]
            x0, y0 = c, f
            x1, y1 = c + a * l["width"], f + e * l["height"]
            from shapely.geometry import box as _box

            layout_box = _box(min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1))
            for res in (6, 7, 8):
                shape = h3.geo_to_h3shape(poly.buffer(0.01).__geo_interface__)
                for cell in h3.polygon_to_cells(shape, res):
                    w = _prod_window(cell, l, tr)
                    if w is None:
                        continue
                    ring = h3.cell_to_boundary(cell)
                    xs, ys = tr.transform([p[1] for p in ring], [p[0] for p in ring])
                    if not layout_box.intersects(Polygon(zip(xs, ys))):
                        continue
                    self._window_map[res][(cell, int(li))] = w
                    self._cell_layout[res].setdefault(cell, []).append((int(li), w))
        # compact CSR for exact cell -> layout lookup
        items = sorted(self._cell_layout[8].items())
        self._csr_keys = np.asarray([int(c, 16) for c, _ in items], dtype=np.int64)
        ptr = np.zeros(len(items) + 1, dtype=np.int64)
        vals: list[int] = []
        for i, (_, lst) in enumerate(items):
            vals.extend(li for li, _ in lst)
            ptr[i + 1] = len(vals)
        self._csr_ptr = ptr
        self._csr_vals = np.asarray(vals, dtype=np.int64)
        # cell -> bitmask over target layouts, per resolution
        self._mask_layouts = self._target_layout_idxs.copy()
        pos = {int(li): i for i, li in enumerate(self._mask_layouts.tolist())}
        for res, mapping in self._cell_layout.items():
            masks: dict[str, int] = {}
            for cell, lst in mapping.items():
                m = 0
                for li, _ in lst:
                    b = pos.get(int(li))
                    if b is not None:
                        m |= (1 << b)
                if m:
                    masks[cell] = m
            self._cell_mask[res] = masks
            items = sorted(masks.items())
            self._mask_keys[res] = np.asarray([int(c, 16) for c, _ in items], dtype=np.int64)
            self._mask_vals[res] = np.asarray([m for _, m in items], dtype=np.uint64)

    def _build_asset_lookup(self):
        order = np.argsort(self.lid_idx, kind="stable")
        counts = np.bincount(self.lid_idx, minlength=len(self.layouts))
        self._asset_by_layout = []
        start = 0
        for li, c in enumerate(counts.tolist()):
            self._asset_by_layout.append(order[start:start + c])
            start += c
        # exact time/variable posting lists (B-tree equivalent)
        for (year, var), idx in self.df.groupby(["year", "variable"]).indices.items():
            self._yvidx[(int(year), str(var))] = np.asarray(idx, dtype=np.int64)
        if not self._target_layout_idxs.size:
            return
        keep = np.isin(self.lid_idx, self._target_layout_idxs)
        sub = self.df.loc[keep, ["layout_id", "year", "variable", "asset_id"]]
        sub = sub.sort_values(["layout_id", "year", "variable", "asset_id"])
        for pos, lid, year, var, aid in zip(sub.index, sub["layout_id"], sub["year"],
                                             sub["variable"], sub["asset_id"]):
            li = self.layout_id_to_idx[lid]
            key = (li, int(year), str(var))
            self._lookup.setdefault(key, []).append(aid)
            self._idx_lookup.setdefault(key, []).append(int(pos))
        self._idx_lookup = {k: np.asarray(v, dtype=np.int64)
                            for k, v in self._idx_lookup.items()}

    # ------------------------------------------------------------------ #
    def _mask(self, years, variables) -> np.ndarray:
        return (np.isin(self.years, list(years)) & np.isin(self.vars, list(variables)))

    def _exact_assets(self, geom, years, variables) -> np.ndarray:
        """Exact but index-free reference used for cross-checking (I0 path)."""
        mask = self._mask(years, variables)
        cand = np.flatnonzero(mask)
        if cand.size == 0:
            return cand
        bbox_ok = _bbox_intersects(self.asset_bbox[cand], geom)
        cand = cand[bbox_ok]
        if cand.size == 0:
            return cand
        uniq_l, inv = np.unique(self.lid_idx[cand], return_inverse=True)
        hit = shapely.intersects(self.layout_geoms[uniq_l], geom)
        return cand[hit[inv]]

    def _timevar_assets(self, years, variables) -> np.ndarray:
        parts = [self._yvidx[(int(y), str(v))]
                 for y in years for v in variables if (int(y), str(v)) in self._yvidx]
        if not parts:
            return np.empty(0, dtype=np.int64)
        if len(parts) == 1:
            return parts[0]
        return np.unique(np.concatenate(parts))

    def _match(self, idx: np.ndarray, years, variables) -> np.ndarray:
        if idx.size == 0:
            return idx
        return (np.isin(self.years[idx], list(years))
                & np.isin(self.vars[idx], list(variables)))

    def assets(self, method: str, geom, years, variables,
               cells: list[str] | None = None, res: int = 8,
               aoi_mode: bool = False) -> np.ndarray:
        self.last_candidates = 0
        if method == "I0":
            # deliberate Python-level scan; bbox first, shapely only on candidates
            hits = []
            for i in self._timevar_assets(years, variables).tolist():
                b = self.layout_bbox[self.lid_idx[i]]
                minx, miny, maxx, maxy = geom.bounds
                if b[2] < minx or b[0] > maxx or b[3] < miny or b[1] > maxy:
                    continue
                self.last_candidates += 1
                if geom.intersects(self.layout_geoms[self.lid_idx[i]]):
                    hits.append(i)
            return np.asarray(hits, dtype=np.int64)
        if method == "I1":
            base = self._timevar_assets(years, variables)
            cand = base[_bbox_intersects(self.asset_bbox[base], geom)] if base.size else base
            self.last_candidates = int(cand.size)
            if cand.size == 0:
                return cand
            uniq_l, inv = np.unique(self.lid_idx[cand], return_inverse=True)
            hit = shapely.intersects(self.layout_geoms[uniq_l], geom)
            return cand[hit[inv]]
        if method == "I2":
            if self._tree_assets is None:
                raise RuntimeError("I2 not built")
            cand = self._tree_assets.query(geom).astype(np.int64)
            self.last_candidates = int(cand.size)
            if cand.size == 0:
                return cand
            cand = cand[self._match(cand, years, variables)]
            if cand.size == 0:
                return cand
            uniq_l, inv = np.unique(self.lid_idx[cand], return_inverse=True)
            hit = shapely.intersects(self.layout_geoms[uniq_l], geom)
            return cand[hit[inv]].astype(np.int64)
        if method in ("I3", "I5", "Ours-I", "Ours-I1", "Ours-I2"):
            if method == "Ours-I2":
                lids = self._exact_layouts_for_cells(cells, res) if cells else np.empty(0, dtype=np.int64)
            else:
                lids = self._candidate_layouts(method, geom, years, variables, cells, res)
            self.last_candidates = int(lids.size)
            if lids.size == 0:
                return np.empty(0, dtype=np.int64)
            if lids.size and not (method == "Ours-I2" and not aoi_mode):
                lids = lids[shapely.intersects(self.layout_geoms[lids], geom)]
            if lids.size == 0:
                return np.empty(0, dtype=np.int64)
            ys = sorted({int(y) for y in years})
            vs = sorted({str(v) for v in variables})
            target_set = set(self._target_layout_idxs.tolist())
            if all(int(li) in target_set for li in lids.tolist()):
                parts = [self._idx_lookup[(int(li), y, v)]
                         for li in lids.tolist() for y in ys for v in vs
                         if (int(li), y, v) in self._idx_lookup]
                cand = np.concatenate(parts) if parts else np.empty(0, dtype=np.int64)
            else:
                parts = [self._asset_by_layout[int(li)] for li in lids.tolist()]
                cand = np.concatenate(parts) if parts else np.empty(0, dtype=np.int64)
                cand = cand[self._match(cand, years, variables)]
            return cand
        raise ValueError(method)

    def _candidate_layouts(self, method: str, geom, years, variables,
                           cells: list[str] | None = None, res: int = 8) -> np.ndarray:
        if method == "I0":
            minx, miny, maxx, maxy = geom.bounds
            hits = []
            for li, b in enumerate(self.layout_bbox):
                if b[2] < minx or b[0] > maxx or b[3] < miny or b[1] > maxy:
                    continue
                if geom.intersects(self.layout_geoms[li]):
                    hits.append(li)
            return np.asarray(hits, dtype=np.int64)
        if method == "I1":
            cand = np.flatnonzero(_bbox_intersects(self.layout_bbox, geom))
            hit = shapely.intersects(self.layout_geoms[cand], geom) if cand.size else cand
            return cand[hit]
        if method == "I2":
            ids = self._tree_assets.query(geom)
            return np.unique(self.lid_idx[ids]).astype(np.int64)
        if method == "I5":
            return self._tree_layouts.query(geom).astype(np.int64)
        if method == "I3":
            minx, miny, maxx, maxy = geom.bounds
            gx0 = int(math.floor((minx + 180.0) / GRID_DEG))
            gx1 = int(math.floor((maxx + 180.0) / GRID_DEG))
            gy0 = int(math.floor((miny + 90.0) / GRID_DEG))
            gy1 = int(math.floor((maxy + 90.0) / GRID_DEG))
            s: set[int] = set()
            for gy in range(gy0, gy1 + 1):
                base = gy * 1_000_000
                for gx in range(gx0, gx1 + 1):
                    s.update(self._grid_post.get(base + gx, ()))
            return np.fromiter(s, dtype=np.int64)
        if method == "Ours-I":
            import h3

            cells = (set(h3.cell_to_parent(c, H3_COARSE_RES) for c in cells)
                     if cells else self._coarse_cells_for_geom(geom))
            s: set[int] = set()
            for c in cells:
                s.update(self._coarse_post.get(int(c, 16), ()))
            return np.fromiter(s, dtype=np.int64)
        if method == "Ours-I1":
            # direct cell -> layout postings (r6/r7/r8); fall back to coarse
            # candidate cells only for cells outside the precomputed layouts.
            s: set[int] = set()
            missing = False
            m = self._cell_layout.get(res, {})
            for c in (cells or []):
                lst = m.get(c)
                if lst:
                    s.update(li for li, _ in lst)
                else:
                    missing = True
            if missing or not cells:
                import h3

                for c in (cells or self._coarse_cells_for_geom(geom)):
                    s.update(self._coarse_post.get(int(h3.cell_to_parent(c, H3_COARSE_RES), 16), ()))
            return np.fromiter(s, dtype=np.int64)
        raise ValueError(method)

    def _coarse_cells_for_geom(self, geom) -> set[str]:
        import h3

        poly = geom.buffer(0.02)
        shape = h3.geo_to_h3shape(poly.__geo_interface__)
        return set(h3.polygon_to_cells(shape, H3_COARSE_RES))

    # ------------------------------------------------------------------ #
    def window(self, method: str, cell: str, layout_idx: int, precomputed: bool,
               res: int = 8) -> WindowT | None:
        key = (res, cell, int(layout_idx))
        if precomputed:
            w = self._window_map[res].get((cell, int(layout_idx)))
            if w is not None:
                return w
        if key in self._onfly_cache:
            return self._onfly_cache[key]
        from pyproj import Transformer

        tr = self._tr.get(int(layout_idx))
        if tr is None:
            tr = Transformer.from_crs("EPSG:4326", self.layouts[int(layout_idx)]["crs"],
                                      always_xy=True)
            self._tr[int(layout_idx)] = tr
        w = _prod_window(cell, self.layouts[int(layout_idx)], tr)
        self._onfly_cache[key] = w
        return w

    def plan(self, method: str, cells: list[str], years, variables, geom,
             acq_limit: int = 1, collect: bool = False, resolution: int = 8,
             aoi_mode: bool = False):
        """Return (records_count, digest, unique_assets, structure, sample).

        ``structure`` is the ordered list of (cell, layout_idx, window, n_assets)
        used for correctness checks; asset ids are resolved lazily so the
        per-record cost stays dominated by the index, not by string copying.
        """
        precomputed = method in ("I3", "I5", "Ours-I", "Ours-I1", "Ours-I2")
        if method == "Ours-I2":
            lids = self._exact_layouts_for_cells(sorted(set(cells)), resolution)
        else:
            lids = self._candidate_layouts(method, geom, years, variables,
                                           sorted(set(cells)), resolution)
        if lids.size and not (method == "Ours-I2" and not aoi_mode):
            lids = lids[shapely.intersects(self.layout_geoms[lids], geom)]
        lids = np.sort(lids)
        self.last_candidates = int(lids.size)
        year_set = sorted(set(int(y) for y in years))
        var_set = sorted(set(str(v) for v in variables))
        structure: list[tuple] = []
        count = 0
        asset_ids: set[str] = set()
        seen_cells = sorted(set(cells))
        sample: list = []
        for cell in seen_cells:
            for li in lids.tolist():
                w = self.window(method, cell, li, precomputed, resolution)
                if w is None:
                    continue
                n = 0
                for y in year_set:
                    for v in var_set:
                        ids = self._lookup.get((li, y, v))
                        if not ids:
                            continue
                        take = ids[:acq_limit] if acq_limit else ids
                        n += len(take)
                        if collect:
                            asset_ids.update(take)
                        if len(sample) < 256:
                            sample.append((cell, y, v, li, w, len(take)))
                if n:
                    structure.append((cell, li, w, n))
                    count += n
        h = hashlib.blake2b(digest_size=16)
        for rec in structure:
            h.update(repr(rec).encode())
        return count, h.hexdigest(), len(asset_ids), structure, sample

    # ------------------------------------------------------------------ #
    def asset_set_hash(self, idx: np.ndarray) -> tuple[int, str]:
        ids = sorted(self.asset_ids[idx].tolist())
        h = hashlib.blake2b(digest_size=16)
        for s in ids:
            h.update(s.encode())
        return len(ids), h.hexdigest()
