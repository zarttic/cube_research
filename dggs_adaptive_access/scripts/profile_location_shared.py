"""Compare equivalent asset/window location paths without opening raster files."""

import argparse
from collections import Counter, defaultdict
from hashlib import sha256
import json
from pathlib import Path
import random
from statistics import median, quantiles
from time import perf_counter
from types import SimpleNamespace

import shapely
from pyproj import Transformer
from shapely.geometry import box

from dggs_aa.grid import polygon_window
from dggs_aa.index_v15.adapters import make_adapter
from dggs_aa.index_v15.layout import load_dataset
from dggs_aa.index_v15.temporal import normalize_assets


ARMS = ("asset_scan", "asset_tree", "layout_scan", "layout_tree")
GRIDS = {"h3": 8, "s2": 14, "rhealpix": 9}


class Directory:
    def __init__(self, dataset):
        frame, layouts = load_dataset(dataset)
        frame = normalize_assets(frame)
        key_to_id = {}
        self.layouts = []
        aliases = {}
        for layout in layouts:
            identity = (layout.crs, layout.affine, layout.width, layout.height)
            lid = key_to_id.setdefault(identity, len(self.layouts))
            aliases[layout.layout_id] = lid
            if lid == len(self.layouts):
                self.layouts.append(layout)
        self.assets = [(int(row.year), row.variable, aliases[row.layout_id], row.asset_id)
                       for row in frame.itertuples(index=False)]
        self.by_layout = defaultdict(list)
        self.by_time_variable = defaultdict(set)
        for year, variable, lid, _ in self.assets:
            self.by_time_variable[year, variable].add(lid)
        for index, asset in enumerate(self.assets):
            self.by_layout[asset[2]].append(index)
        self.footprints = [layout.footprint for layout in self.layouts]
        self.transforms = {crs: Transformer.from_crs("EPSG:4326", crs, always_xy=True).transform
                           for crs in {layout.crs for layout in self.layouts}}
        self.grids = [SimpleNamespace(transform=layout.affine, width=layout.width,
                                      height=layout.height, asset_id=layout.layout_id)
                      for layout in self.layouts]
        started = perf_counter()
        self.asset_tree = shapely.STRtree([self.footprints[asset[2]] for asset in self.assets])
        self.asset_build_ms = (perf_counter() - started) * 1000
        started = perf_counter()
        self.layout_tree = shapely.STRtree(self.footprints)
        self.layout_build_ms = (perf_counter() - started) * 1000

    def native_window(self, lid, geometry):
        layout = self.layouts[lid]
        native = shapely.transform(geometry, self.transforms[layout.crs], interleaved=False)
        return polygon_window(native, self.grids[lid])

    def locate(self, geometries, years, variables, arm):
        started = perf_counter()
        allowed = [(year, variable) for year in years for variable in variables]
        result = []
        windows = 0
        for position, geom in enumerate(geometries):
            if arm.startswith("asset"):
                candidates = (range(len(self.assets)) if arm == "asset_scan"
                              else self.asset_tree.query(geom, predicate="intersects"))
                for index in candidates:
                    year, variable, lid, _ = self.assets[index]
                    if (year, variable) not in allowed:
                        continue
                    if arm == "asset_scan" and not self.footprints[lid].intersects(geom):
                        continue
                    windows += 1
                    if (window := self.native_window(lid, geom)) is not None:
                        result.append((position, int(index), window))
            else:
                eligible = set().union(*(self.by_time_variable[key] for key in allowed))
                lids = ([lid for lid in eligible if self.footprints[lid].intersects(geom)]
                        if arm == "layout_scan"
                        else [int(lid) for lid in self.layout_tree.query(geom, predicate="intersects")
                              if lid in eligible])
                for lid in lids:
                    windows += 1
                    if (window := self.native_window(lid, geom)) is None:
                        continue
                    result.extend((position, index, window) for index in self.by_layout[lid]
                                  if self.assets[index][:2] in allowed)
        return sorted(result), windows, (perf_counter() - started) * 1000


def freeze(directory, seed):
    rng = random.Random(seed)
    centers = [layout.footprint.representative_point() for layout in directory.layouts]
    all_years = sorted({asset[0] for asset in directory.assets})
    all_vars = sorted({asset[1] for asset in directory.assets})
    queries = []
    for scheme, level in GRIDS.items():
        adapter = make_adapter(scheme)
        for i in range(8):
            center = centers[rng.randrange(len(centers))]
            point = adapter.cell_for_point(center.x, center.y, level)
            parent = adapter.parent(point, level - 1)
            if i % 4 == 0:
                cells = [point]
            elif i % 4 == 1:
                cells = [parent, *adapter.children(parent)]
            elif i % 4 == 2:
                cells = [adapter.cell_for_point(p.x, p.y, level)
                         for p in rng.sample(centers, min(6, len(centers)))]
            else:
                cells = [point, adapter.cell_for_point(0, 0, level)]
            queries.append({"id": f"{scheme}-{i}", "grid": scheme,
                            "cells": list(dict.fromkeys(cells)),
                            "years": all_years if i % 2 else all_years[-1:],
                            "variables": all_vars if i % 2 else all_vars[:1]})
    for i, center in enumerate(rng.sample(centers, 6)):
        margin = .04 if i % 2 == 0 else .19
        queries.append({"id": f"aoi-{i}", "grid": "aoi",
                        "bounds": [center.x-margin, center.y-margin, center.x+margin, center.y+margin],
                        "years": all_years if i % 2 else all_years[-1:],
                        "variables": all_vars if i % 2 else all_vars[:1]})
    return queries


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--datasets", nargs="+", default=["D2", "D0_M", "D0_L"])
    parser.add_argument("--seed", type=int, default=20261205)
    parser.add_argument("--repeats", type=int, default=3)
    args = parser.parse_args()
    if args.repeats < 1:
        parser.error("--repeats must be positive")
    args.out.mkdir()
    summaries = []
    adapters = {grid: make_adapter(grid) for grid in GRIDS}
    for dataset in args.datasets:
        directory = Directory(dataset)
        queries = freeze(directory, args.seed)
        fixture = {"queries": queries, "assets": len(directory.assets),
                   "layouts": len(directory.layouts), "asset_build_ms": directory.asset_build_ms,
                   "layout_build_ms": directory.layout_build_ms,
                   "catalog_identity_sha256": sha256(repr(directory.assets).encode()).hexdigest()}
        with (args.out / f"{dataset}.inputs.json").open("x") as out:
            json.dump(fixture, out, indent=2)
        groups = defaultdict(list)
        with (args.out / f"{dataset}.raw.jsonl").open("x") as raw:
            for i, query in enumerate(queries):
                grid = query["grid"]
                hashes = set()
                for rep in range(args.repeats):
                    offset = (i + rep) % len(ARMS)
                    for arm in ARMS[offset:] + ARMS[:offset]:
                        start = perf_counter()
                        geometries = ([box(*query["bounds"])] if grid == "aoi" else
                                      [adapters[grid].cell_polygon(cell) for cell in query["cells"]])
                        decode_ms = (perf_counter() - start) * 1000
                        plan, windows, elapsed = directory.locate(
                            geometries, query["years"], query["variables"], arm)
                        key = sha256(repr(plan).encode()).hexdigest()
                        hashes.add(key)
                        result = {"query": query["id"], "grid": grid, "rep": rep, "arm": arm,
                                  "records": len(plan), "window_calls": windows,
                                  "location_ms": elapsed + decode_ms, "geometry_ms": decode_ms,
                                  "sha256": key}
                        print(json.dumps(result), file=raw, flush=True)
                        groups[grid, arm].append(result)
                if len(hashes) != 1:
                    raise ValueError(f"{dataset}/{query['id']}: different located windows")
        for (grid, arm), rows in sorted(groups.items()):
            times = [r["location_ms"] for r in rows]
            summaries.append({"dataset": dataset, "grid": grid, "arm": arm,
                              "samples": len(rows), "p50_ms": median(times),
                              "p95_ms": quantiles(times, n=20, method="inclusive")[-1],
                              "window_calls": sum(r["window_calls"] for r in rows),
                              "returned": sum(r["records"] for r in rows)})
        print(dataset, len(queries), len(directory.assets), len(directory.layouts), flush=True)
    with (args.out / "summary.json").open("x") as summary:
        json.dump({"source_sha256": sha256(Path(__file__).read_bytes()).hexdigest(),
                   "summary": summaries}, summary, indent=2)


if __name__ == "__main__":
    main()
