"""Stable integration layer for the DGGS cube.

This module is the contract for downstream systems.  It deliberately hides the
experiment code and exposes three operations:

    service = CubeService.from_dataset("data/cog_v14/D0_M")
    assets = service.retrieve(cells=[...], years=[2020], variables=["NDVI"])
    plan   = service.plan(cells=[...], years=[2020], variables=["NDVI"])
    result = service.execute(plan, method="OursV2")

All outputs are JSON-serialisable.  The production retrieval path is the
layout-normalised R-tree + precomputed cell windows (I5), which was the fastest
and smallest index in the V1.4 experiments.  Access execution uses the same
Reader/planner as the experiments, so numbers are comparable.

A minimal HTTP service is available via ``python -m dggs_aa.cli serve``.
"""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Iterable

import numpy as np
import pandas as pd
import shapely
from shapely.geometry import shape
from shapely.strtree import STRtree

from .core import Asset, Request, load_assets_csv, read_json
from .methods import run_method
from .planner import ClassModels, CostModel, fit_class_models


@dataclass
class QuerySpec:
    cells: list[str] = field(default_factory=list)
    years: list[int] = field(default_factory=list)
    variables: list[str] = field(default_factory=list)
    aoi: dict[str, Any] | None = None          # GeoJSON geometry, optional
    acq_limit: int = 1

    @classmethod
    def from_dict(cls, obj: dict[str, Any]) -> "QuerySpec":
        return cls(cells=list(obj.get("cells", [])),
                   years=[int(y) for y in obj.get("years", [])],
                   variables=list(obj.get("variables", [])),
                   aoi=obj.get("aoi"), acq_limit=int(obj.get("acq_limit", 1)))


@dataclass
class AccessRecord:
    cell_id: str
    asset_id: str
    band: int
    r0: int
    c0: int
    r1: int
    c1: int
    uri: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class CubeService:
    """Read-only cube service over an ``assets.csv`` + ``layouts.parquet`` +
    ``cell_layout_r8.parquet`` dataset (the layout produced by ``v14-cog`` /
    ``v14-map`` or an equivalent real-data manifest)."""

    def __init__(self, dataset_dir: str | Path, cache_mib: int = 32,
                 threads: int = 1) -> None:
        self.dir = Path(dataset_dir)
        self.assets = load_assets_csv(self.dir / "assets.csv")
        self.by_id = {a.asset_id: a for a in self.assets}
        self.layouts = pd.read_parquet(self.dir / "layouts.parquet")
        self.layouts["affine"] = self.layouts["affine"].apply(lambda v: tuple(float(x) for x in v))
        self.lay_geom = {r.layout_id: shapely.from_wkb(r.footprint_wkb)
                         for r in self.layouts.itertuples(index=False)}
        self.lay_ids = sorted(self.lay_geom)
        self.tree = STRtree([self.lay_geom[x] for x in self.lay_ids])
        self.cache_mib = cache_mib
        self.threads = threads
        self.model = CostModel()
        self._lookup: dict[tuple[str, int, str], str] = {}
        for a in self.assets:
            self._lookup[(a.scene, a.year, a.variable)] = a.asset_id
        self._load_windows()

    # ------------------------------------------------------------------ #
    def _load_windows(self) -> None:
        path = self.dir / "cell_layout_r8.parquet"
        if not path.exists():
            self.windows: dict[tuple[str, str], tuple[int, int, int, int]] = {}
            self.cell_layouts: dict[str, list[str]] = {}
            return
        df = pd.read_parquet(path)
        self.windows = {}
        self.cell_layouts = {}
        for r in df.itertuples(index=False):
            w = (int(r.r0), int(r.c0), int(r.r1), int(r.c1))
            self.windows[(r.cell_id, r.layout_id)] = w
            self.cell_layouts.setdefault(r.cell_id, []).append(r.layout_id)

    @classmethod
    def from_dataset(cls, dataset_dir: str | Path, **kwargs: Any) -> "CubeService":
        return cls(dataset_dir, **kwargs)

    # ------------------------------------------------------------------ #
    def _assets_for_layouts(self, layout_ids: Iterable[str], years: Iterable[int],
                            variables: Iterable[str]) -> list[str]:
        ys = {int(y) for y in years}
        vs = {str(v) for v in variables}
        # asset index: (layout, year, variable) -> asset_id
        if not hasattr(self, "_lookup"):
            self._lookup: dict[tuple[str, int, str], str] = {}
            for a in self.assets:
                self._lookup[(a.scene, a.year, a.variable)] = a.asset_id
        out = []
        for lid in layout_ids:
            for y in ys:
                for v in vs:
                    aid = self._lookup.get((lid, y, v))
                    if aid:
                        out.append(aid)
        return sorted(set(out))

    def retrieve(self, spec: QuerySpec) -> list[dict[str, Any]]:
        """Asset retrieval (T_asset).

        * ``cells`` -> exact precomputed cell->layout mapping (cell windows);
          if the cells are not in the map, fall back to an R-tree query.
        * ``aoi``  -> layout R-tree + exact geometry intersection.
        """
        if spec.cells:
            lids: set[str] = set()
            unknown = []
            for c in spec.cells:
                ls = self.cell_layouts.get(c)
                if ls:
                    lids.update(ls)
                else:
                    unknown.append(c)
            if unknown:
                # conservative: cover each unknown cell by a tiny AoI
                for c in unknown:
                    from .v14.oracle import cell_polygon_ll

                    poly = cell_polygon_ll(c)
                    idx = self.tree.query(poly)
                    lids.update(self.lay_ids[int(i)] for i in idx)
            aids = self._assets_for_layouts(lids, spec.years, spec.variables)
        elif spec.aoi is not None:
            geom = shape(spec.aoi)
            idx = self.tree.query(geom)
            lids = [self.lay_ids[int(i)] for i in idx
                    if self.lay_geom[self.lay_ids[int(i)]].intersects(geom)]
            aids = self._assets_for_layouts(lids, spec.years, spec.variables)
        else:
            raise ValueError("QuerySpec needs cells or aoi")
        return [{"asset_id": aid, "year": self.by_id[aid].year,
                 "variable": self.by_id[aid].variable,
                 "uri": self.by_id[aid].uri,
                 "crs": self.by_id[aid].crs,
                 "bbox": list(self.by_id[aid].bounds)} for aid in aids]

    def plan(self, spec: QuerySpec) -> list[AccessRecord]:
        cells = list(spec.cells)
        if not cells and spec.aoi is not None:
            import h3

            geom = shape(spec.aoi)
            cells = sorted(h3.polygon_to_cells(h3.geo_to_h3shape(geom.__geo_interface__), 8))
        years = sorted({int(y) for y in spec.years})
        variables = sorted({str(v) for v in spec.variables})
        records: list[AccessRecord] = []
        for cell in cells:
            for lid in sorted(self.cell_layouts.get(cell, ())):
                w = self.windows.get((cell, lid))
                if w is None:
                    continue
                for y in years:
                    for v in variables:
                        aid = self._lookup.get((lid, y, v))
                        if aid is None:
                            continue
                        a = self.by_id[aid]
                        records.append(AccessRecord(cell, aid, 1, w[0], w[1], w[2], w[3], a.uri))
        return records

    def execute(self, records: list[AccessRecord], method: str = "OursV2",
                verify: bool = False) -> dict[str, Any]:
        reqs = [Request(req_id=i, query_id="api", cell_id=r.cell_id,
                        asset_id=r.asset_id, band=r.band,
                        window=(r.r0, r.c0, r.r1, r.c1)) for i, r in enumerate(records)]
        cfg = {"execution": {"gdal_cache_mib": self.cache_mib, "threads": self.threads,
                             "memory_budget_mib": 256}}
        out = run_method(method, reqs, self.by_id, self.model, cfg)
        return {"method": method, "requests": len(reqs),
                "total_ms": out.total_ms, "plan_ms": out.stats.plan_ms,
                "read_ms": out.stats.read_ms,
                "read_calls": out.stats.read_calls,
                "required_blocks": out.extra["required_unique_blocks"],
                "planned_blocks": out.extra["planned_blocks"],
                "output_pixels": sum((r.window[2] - r.window[0]) * (r.window[3] - r.window[1])
                                     for r in reqs),
                "chosen": out.extra["chosen"]}

    def health(self) -> dict[str, Any]:
        return {"ok": True, "assets": len(self.assets), "layouts": len(self.layouts),
                "windows": len(self.windows), "cells": len(self.cell_layouts)}


def serve_http(dataset_dir: str | Path, host: str = "0.0.0.0", port: int = 8080) -> None:
    """Minimal JSON HTTP wrapper for system integration."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    svc = CubeService.from_dataset(dataset_dir)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            return

        def _send(self, code: int, obj: Any) -> None:
            body = json.dumps(obj, ensure_ascii=False).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path.rstrip("/") in ("/health", "/"):
                self._send(200, svc.health())
            else:
                self._send(404, {"error": "not found"})

        def do_POST(self):
            try:
                n = int(self.headers.get("Content-Length", "0"))
                obj = json.loads(self.rfile.read(n) or b"{}")
                spec = QuerySpec.from_dict(obj)
                path = self.path.rstrip("/")
                if path == "/retrieve":
                    self._send(200, {"assets": svc.retrieve(spec)})
                elif path == "/plan":
                    recs = svc.plan(spec)
                    self._send(200, {"records": [r.to_dict() for r in recs],
                                     "count": len(recs)})
                elif path == "/execute":
                    recs = svc.plan(spec)
                    self._send(200, svc.execute(recs, method=str(obj.get("method", "OursV2"))))
                else:
                    self._send(404, {"error": "not found"})
            except Exception as exc:
                self._send(400, {"error": f"{type(exc).__name__}: {exc}"})

    httpd = ThreadingHTTPServer((host, port), Handler)
    print(f"DGGS cube service on http://{host}:{port} dataset={dataset_dir}", flush=True)
    httpd.serve_forever()

