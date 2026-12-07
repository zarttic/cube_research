"""Paired layout retrieval and factorized plan benchmark."""

from __future__ import annotations

import argparse
import hashlib
import json
import platform
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from statistics import median
from time import perf_counter_ns
from types import SimpleNamespace

import numpy as np
import shapely
from pyproj import Transformer
from pyroaring import BitMap
from shapely.geometry import GeometryCollection, mapping, shape

from dggs_aa.grid import polygon_window
from dggs_aa.index_v15.adapters import make_adapter
from dggs_aa.index_v15.flat import FlatIndex
from dggs_aa.index_v15.g0 import make_aois
from dggs_aa.index_v15.hierarchy import HierarchicalIndex
from dggs_aa.index_v15.layout import load_catalog, load_dataset
from dggs_aa.index_v15.layout_query import (
    CellRanges, LayoutFootprints, LayoutRangeIndex, conservative_cover, group_plan,
)
from dggs_aa.index_v15.temporal import AssetIndex

METHODS = ("I5", "I7", "compact", "layout_ranges")


def make_queries(assets, layouts, adapter, level, seed, count, frozen):
    rng = np.random.default_rng(seed)
    full_years = sorted(int(y) for y in assets.year.unique())
    full_vars = sorted(assets.variable.unique().tolist())
    queries = []
    if frozen is not None:
        for query in json.loads(frozen.read_text())["queries"]:
            queries.append({**query, "source": frozen.name})
    n = len(layouts)
    aois = make_aois(layouts, count, seed)
    for index in range(count):
        layout = layouts[int(rng.integers(n))]
        anchor = layout.footprint.representative_point()
        cell = adapter.cell_for_point(anchor.x, anchor.y, level)
        parent = adapter.parent(cell, level - 1)
        grandparent = adapter.parent(cell, level - 2)
        family = adapter.descendants(grandparent, level)
        group = index % 4
        years = full_years if index % 2 else [full_years[index % len(full_years)]]
        variables = full_vars if (index // 4) % 2 else [full_vars[(index // 4) % len(full_vars)]]
        common = {"query_id": f"independent-{index:03}", "source": "independent",
                  "years": years, "variables": variables}
        if group == 0:
            queries.append({**common, "kind": "aoi", "geometry": mapping(aois[index])})
        elif group == 1:
            queries.append({**common, "kind": "mixed", "cells": [grandparent, parent, cell, cell]})
        elif group == 2:
            queries.append({**common, "kind": "continuous", "cells": family})
        else:
            points = [layouts[i].footprint.representative_point()
                      for i in rng.choice(n, size=min(n, 48), replace=False)]
            cells = [adapter.cell_for_point(p.x, p.y, level) for p in points]
            queries.append({**common, "kind": "scattered", "cells": cells})
    return queries


class Experiment:
    def __init__(self, assets, layouts, adapter, level):
        self.adapter, self.level, self.layouts = adapter, level, layouts
        self.assets = AssetIndex(assets, [layout.layout_id for layout in layouts])
        self.geometries = np.asarray([layout.footprint for layout in layouts], dtype=object)
        self.tree = LayoutFootprints(self.geometries)
        self.transforms = {
            crs: Transformer.from_crs("EPSG:4326", crs, always_xy=True).transform
            for crs in {layout.crs for layout in layouts}
        }
        self.grids = [SimpleNamespace(transform=layout.affine, width=layout.width,
                                      height=layout.height, asset_id=layout.layout_id)
                      for layout in layouts]
        start = perf_counter_ns()
        covers = {layout.idx: adapter.normalize(conservative_cover(adapter, layout.footprint, level), level)
                  for layout in layouts}
        self.cover_ms = (perf_counter_ns() - start) / 1e6
        print(f"Built shared covers for {len(layouts)} layouts in {self.cover_ms:.1f} ms", flush=True)
        self.flat = FlatIndex(adapter, level, len(layouts))
        flat = self.flat.build_from_covers(covers)
        self.compact = HierarchicalIndex(adapter, level, len(layouts))
        compact = self.compact.build_from_covers(covers)
        start = perf_counter_ns()
        self.ranges = LayoutRangeIndex(CellRanges(adapter, level), covers, len(layouts))
        range_ms = (perf_counter_ns() - start) / 1e6
        self.index_info = {
            "I5": {"serialized_index_bytes": None, "layout_footprint_wkb_bytes":
                   sum(len(geom.wkb) for geom in self.geometries)},
            "I7": {"serialized_index_bytes": self.flat.index_bytes() + 8 * flat.leaves, "build_ms": flat.build_ms},
            "compact": {"serialized_index_bytes": self.compact.index_bytes() + 8 * compact.cover_roots,
                        "build_ms": compact.build_ms},
            "layout_ranges": {"serialized_index_bytes": self.ranges.index_bytes(), "build_ms": range_ms},
        }

    def _exact(self, scope, layout_ids):
        ids = np.fromiter(layout_ids, dtype=np.intp, count=len(layout_ids))
        hits = shapely.intersects(self.geometries[ids], scope)
        return BitMap(ids[hits].tolist())

    def _candidate_pairs(self, method, cells, eligible):
        if method == "I7":
            return self.flat.query_pairs(cells, eligible)
        if method == "compact":
            return self.compact.query_pairs(cells, eligible)[0]
        return self.ranges.query_pairs(cells, eligible)

    def run(self, method, query, output):
        years, variables = query["years"], query["variables"]
        eligible = self.assets.layout_bitmap(years, variables)
        if query["kind"] == "aoi":
            scope = shape(query["geometry"])
            if method in ("I5", "layout_ranges"):
                hits = self.tree.query(scope, eligible)
            else:
                cover = conservative_cover(self.adapter, scope, self.level)
                if method == "I7":
                    candidates = self.flat.query_union(cover, eligible)
                else:
                    candidates = self.compact.query_union(cover, eligible, use_summary=False)[0]
                hits = self._exact(scope, candidates)
            if output == "assets":
                return self.assets.expand(hits, years, variables)
            if output == "pairs":
                return {"aoi": hits} if hits else {}
            return self._windows({"aoi": hits}, {"aoi": scope}, years, variables)

        cells = query["cells"]
        if output == "assets":
            if method == "I7":
                candidates = self.flat.query_union(cells, eligible)
            elif method == "compact":
                candidates = self.compact.query_union(cells, eligible, use_summary=False)[0]
            elif method == "layout_ranges":
                candidates = self.ranges.query_union(cells, eligible)
            else:
                candidates = None
            if candidates is not None and not candidates:
                return np.empty(0, dtype=np.int64)
            leaves = set(self.adapter.expand_to_level(cells, self.level))
            scope = GeometryCollection([self.adapter.cell_polygon(cell) for cell in sorted(leaves)])
            hits = (self.tree.query(scope, eligible) if method == "I5" else self._exact(scope, candidates))
            return self.assets.expand(hits, years, variables)

        if method == "I5":
            leaves = set(self.adapter.expand_to_level(cells, self.level))
            geometries = {leaf: self.adapter.cell_polygon(leaf) for leaf in leaves}
            pairs = {leaf: self.tree.query(geom, eligible) for leaf, geom in geometries.items()}
        else:
            candidates = self._candidate_pairs(method, cells, eligible)
            geometries = {leaf: self.adapter.cell_polygon(leaf) for leaf in candidates}
            pairs = {leaf: self._exact(geometries[leaf], lids) for leaf, lids in candidates.items()}
        pairs = {leaf: lids for leaf, lids in pairs.items() if lids}
        return pairs if output == "pairs" else self._windows(pairs, geometries, years, variables)

    def _windows(self, pairs, geometries, years, variables):
        plan = {}
        for group in group_plan(pairs, self.assets, years, variables):
            lid = group.layout
            project = self.transforms[self.layouts[lid].crs]
            spatial = []
            for cell in group.cells:
                native = shapely.transform(geometries[cell], project, interleaved=False)
                window = polygon_window(native, self.grids[lid])
                if window is not None:
                    spatial.append((cell, window))
            if spatial:
                plan[lid] = (tuple(spatial), group.asset_rows)
        return plan

    def oracle(self, query):
        years, variables = query["years"], query["variables"]
        eligible_assets = np.isin(self.assets.years, years) & np.isin(self.assets.vars, variables)
        eligible_layouts = np.unique(self.assets.layout_idx[eligible_assets])
        if query["kind"] == "aoi":
            geometries = {"aoi": shape(query["geometry"])}
        else:
            leaves = set(self.adapter.expand_to_level(query["cells"], self.level))
            geometries = {leaf: self.adapter.cell_polygon(leaf) for leaf in leaves}
        pairs = {}
        for key, geom in geometries.items():
            hits = shapely.intersects(self.geometries[eligible_layouts], geom)
            if hits.any():
                pairs[key] = BitMap(eligible_layouts[hits].tolist())
        hit_layouts = set(lid for bitmap in pairs.values() for lid in bitmap)
        rows = np.flatnonzero(eligible_assets & np.isin(self.assets.layout_idx, list(hit_layouts)))
        # Check the plan by expanding each physical asset directly from the
        # independently selected cell/layout relation in the full catalog.
        by_layout = defaultdict(list)
        for row in rows.tolist():
            by_layout[int(self.assets.layout_idx[row])].append(row)
        plan = {}
        for key, bitmap in sorted(pairs.items()):
            for lid in bitmap:
                layout = self.layouts[lid]
                geometry = shapely.transform(geometries[key], self.transforms[layout.crs], interleaved=False)
                window = polygon_window(geometry, self.grids[lid])
                if window is not None:
                    plan.setdefault(lid, []).append((key, window))
        plan = {lid: (tuple(spatial), tuple(by_layout[lid])) for lid, spatial in plan.items()}
        return {"assets": rows, "pairs": pairs, "plan": plan}


def summarize(rows):
    groups = defaultdict(list)
    for row in rows:
        groups[(row["method"], row["output"], row["kind"], row["source"])].append(row)
    return [
        {"method": method, "output": output, "kind": kind, "source": source, "queries": len(group),
         "correct": sum(row["correct"] for row in group),
         "p50_ms": median(row["median_ms"] for row in group),
         "p95_ms": float(np.percentile([row["median_ms"] for row in group], 95))}
        for (method, output, kind, source), group in sorted(groups.items())
    ]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", required=True)
    parser.add_argument("--grid", choices=["s2", "h3"], required=True)
    parser.add_argument("--level", type=int, required=True)
    parser.add_argument("--frozen", type=Path)
    parser.add_argument("--query-manifest", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--seed", type=int, default=20261204)
    parser.add_argument("--queries", type=int, default=16)
    parser.add_argument("--repeats", type=int, default=3)
    args = parser.parse_args()
    if args.repeats <= 0 or args.queries < 0 or args.level < 2:
        parser.error("Use >=1 repeats, >=0 independent queries and level >=2")
    if args.dataset.startswith("fixed_M"):
        assets, layouts = load_catalog(int(args.dataset.removeprefix("fixed_M")), "fixed")
    else:
        assets, layouts = load_dataset(args.dataset)
    adapter = make_adapter(args.grid)
    if args.query_manifest.exists():
        manifest = json.loads(args.query_manifest.read_text())
        if (manifest["dataset"], manifest["grid"], manifest["level"]) != (args.dataset, args.grid, args.level):
            parser.error("Query manifest must match dataset and grid")
    else:
        queries = make_queries(assets, layouts, adapter, args.level, args.seed, args.queries, args.frozen)
        manifest = {"dataset": args.dataset, "grid": args.grid, "level": args.level,
                    "seed": args.seed, "queries": queries}
        with args.query_manifest.open("x") as stream:
            json.dump(manifest, stream, indent=2)
    experiment = Experiment(assets, layouts, adapter, args.level)
    rows = []
    for i, query in enumerate(manifest["queries"]):
        expected = experiment.oracle(query)
        for output in ("assets", "pairs", "plan"):
            measurements = {method: [] for method in METHODS}
            observed = {}
            for rep in range(args.repeats):
                offset = (i + rep) % len(METHODS)
                for method in METHODS[offset:] + METHODS[:offset]:
                    start = perf_counter_ns()
                    got = experiment.run(method, query, output)
                    measurements[method].append((perf_counter_ns() - start) / 1e6)
                    observed[method] = got
            for method, got in observed.items():
                reference = expected[output]
                correct = (np.array_equal(reference, got) if output == "assets" else (reference == got))
                rows.append({"query_id": query["query_id"], "kind": query["kind"], "source": query["source"],
                             "method": method, "output": output, "correct": correct, "expected": len(reference),
                             "actual": len(got), "median_ms": median(measurements[method]),
                             "repeats_ms": measurements[method]})
        print(f"{query['query_id']} {query['kind']} failures={sum(not r['correct'] for r in rows[-12:])}", flush=True)
    report = {"created": datetime.now(timezone.utc).isoformat(), "host": platform.node(),
              "dataset": args.dataset, "assets": len(assets), "layouts": len(layouts),
              "grid": args.grid, "level": args.level, "common_cover_ms": experiment.cover_ms,
              "query_manifest_sha256": hashlib.sha256(args.query_manifest.read_bytes()).hexdigest(),
              "index": experiment.index_info, "summary": summarize(rows), "rows": rows}
    with args.out.open("x") as stream:
        json.dump(report, stream, indent=2)
    return int(not all(row["correct"] for row in rows))


if __name__ == "__main__":
    raise SystemExit(main())
