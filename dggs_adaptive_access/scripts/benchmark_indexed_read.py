"""N10 native-cell reads from the indexed catalog, with an independent reference."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from dataclasses import replace
from itertools import groupby
from pathlib import Path
from time import perf_counter_ns

import numpy as np
import pandas as pd
import rasterio
from rasterio.windows import Window
import yaml

from dggs_aa.core import Request, load_assets_csv, peak_rss_bytes
from dggs_aa.grid import cell_mask
from dggs_aa.index_v15.adapters import make_adapter
from dggs_aa.index_v15.native_plan import NativeWindowIndex
from dggs_aa.methods import run_method
from dggs_aa.v14.access import load_model


def freeze_queries(dataset, output, seed, sizes):
    windows = pd.read_parquet(dataset / "cell_layout_r8.parquet", columns=["region_id", "cell_id"])
    assets = pd.read_csv(dataset / "assets.csv", usecols=["year", "variable"])
    years = sorted(assets.year.unique().tolist())
    variables = sorted(assets.variable.unique().tolist())
    by_region = {name: sorted(reg.cell_id.unique()) for name, reg in windows.groupby("region_id")}
    regions = sorted(by_region)
    rng = np.random.default_rng(seed)
    queries = []
    for i, size in enumerate(sizes):
        for batch in range(2):
            kind = "one_region" if batch == 0 else "multi_region"
            selected = [regions[i % len(regions)]] if batch == 0 else regions[::max(1, len(regions) // 3)][:3]
            cells = []
            for name in selected:
                pool = by_region[name]
                n = min(len(pool), max(1, size // len(selected)))
                origin = int(rng.integers(len(pool) - n + 1))
                if kind == "one_region":
                    cells.extend(pool[origin:origin + n])
                else:
                    cells.extend(sorted(rng.choice(pool, n, replace=False).tolist()))
            predicates = years if i > 0 else years[::max(1, len(years) // 4)][:4]
            queries.append({"id": f"n10-{i}-{batch}", "kind": kind, "cells": [*cells, cells[0]],
                            "years": predicates, "variables": variables, "regions": selected})
    with output.open("x") as stream:
        json.dump({"dataset": str(dataset), "seed": seed, "queries": queries}, stream, indent=2)


def reference_rows(dataset, adapter, query):
    source_assets = load_assets_csv(dataset / "assets.csv")
    table = pd.read_parquet(dataset / "cell_layout_r8.parquet")
    affines = pd.read_parquet(dataset / "layouts.parquet").set_index("layout_id")["affine"]
    cells = adapter.expand_to_level(query["cells"], 8)
    table = table.loc[table.cell_id.isin(cells)].drop_duplicates(["layout_id", "cell_id"])
    windows = {(r.layout_id, r.cell_id): (r.r0, r.c0, r.r1, r.c1)
               for r in table.itertuples(index=False)}
    expected = {}
    for asset in sorted(source_assets, key=lambda a: a.asset_id):
        if asset.year not in query["years"] or asset.variable not in query["variables"]:
            continue
        rows = [(pos, cell, windows[asset.scene, cell]) for pos, cell in enumerate(cells)
                if (asset.scene, cell) in windows]
        if rows:
            expected[asset.asset_id] = (replace(asset, transform=tuple(affines[asset.scene])), rows)
    return expected


def requests_for(asset, rows):
    return [Request(pos, "n10", cell, asset, 1, window) for pos, cell, window in rows]


def outcomes(index, pairs, positions, query, mode):
    if mode == "factorized_stream":
        groups = list(index.factorize(pairs, positions, query["years"], query["variables"]))
        joined = sorted((asset, i) for i, group in enumerate(groups) for asset in group.assets)
        return ((asset, requests_for(asset, groups[i].windows)) for asset, i in joined)
    flat = index.flat(pairs, positions, query["years"], query["variables"])
    batches = ((asset, requests_for(asset, ((pos, cell, window) for _, pos, cell, window in rows)))
               for asset, rows in groupby(flat, key=lambda row: row[0]))
    return iter(list(batches)) if mode == "flat_batch" else batches


def measure(dataset, encoded_query, mode, method):
    adapter = make_adapter("h3")
    setup_start = perf_counter_ns()
    model = load_model(Path("results/v14/D0_M"))
    cfg = yaml.safe_load(Path("configs/v14/access.yaml").read_text())
    index = None if mode == "reference" else NativeWindowIndex(dataset, adapter, 8)
    setup_ms = (perf_counter_ns() - setup_start) / 1e6
    setup_rss = peak_rss_bytes()
    t0 = perf_counter_ns()
    query = json.loads(encoded_query)
    decode_ms = (perf_counter_ns() - t0) / 1e6
    tick = perf_counter_ns()
    if index is None:
        expected = reference_rows(dataset, adapter, query)
        assets = {aid: asset for aid, (asset, _) in expected.items()}
    else:
        pairs, positions = index.query(query["cells"], query["years"], query["variables"])
        assets = index.assets
    retrieval_ms = (perf_counter_ns() - tick) / 1e6
    tick = perf_counter_ns()
    if index is None:
        batches = ((aid, requests_for(aid, rows)) for aid, (_, rows) in expected.items())
    else:
        batches = outcomes(index, pairs, positions, query, mode)
    plan_ms = (perf_counter_ns() - tick) / 1e6
    counts = {"requests": 0, "assets": 0, "reads": 0, "reader_bytes": 0, "unique_blocks": 0,
              "mask_reads": 0, "output_bytes": 0}
    times = dict(decode_ms=decode_ms, retrieval_ms=retrieval_ms, plan_ms=plan_ms, block_plan_ms=0.,
                 open_ms=0., read_ms=0., reconstruct_ms=0., materialize_requests_ms=0.,
                 mask_ms=0., sink_ms=0.)
    output = hashlib.sha256()
    while True:
        tick = perf_counter_ns()
        batch = next(batches, None)
        times["materialize_requests_ms"] += (perf_counter_ns() - tick) / 1e6
        if batch is None:
            break
        aid, requests = batch
        asset = assets[aid]
        counts["requests"] += len(requests)
        counts["assets"] += 1
        with rasterio.open(asset.uri) as source:
            if index is not None:
                result = run_method(method, requests, {aid: asset}, model, cfg)
                for name in ("read_ms", "open_ms", "reconstruct_ms"):
                    times[name] += getattr(result.stats, name)
                times["block_plan_ms"] += result.stats.plan_ms
                counts["reads"] += result.stats.read_calls
                counts["reader_bytes"] += result.stats.bytes_read
                counts["unique_blocks"] += result.extra["required_unique_blocks"]
            for req in requests:
                r0, c0, r1, c1 = req.window
                window = Window(c0, r0, c1 - c0, r1 - r0)
                if index is None:
                    tick = perf_counter_ns()
                    array = source.read(1, window=window)
                    times["read_ms"] += (perf_counter_ns() - tick) / 1e6
                    counts["reads"] += 1
                    counts["reader_bytes"] += array.nbytes
                else:
                    array = result.arrays[req.req_id]
                tick = perf_counter_ns()
                valid = (source.read_masks(1, window=window) != 0)
                counts["mask_reads"] += 1
                mask = cell_mask(req.cell_id, asset, req.window) & valid & np.isfinite(array)
                times["mask_ms"] += (perf_counter_ns() - tick) / 1e6
                tick = perf_counter_ns()
                output.update(json.dumps([aid, req.req_id, req.cell_id, req.window, str(array.dtype)]).encode())
                output.update(array.tobytes())
                output.update(mask.tobytes())
                counts["output_bytes"] += array.nbytes + mask.nbytes
                times["sink_ms"] += (perf_counter_ns() - tick) / 1e6
    return {"dataset": str(dataset), "query": query["id"], "mode": mode, "method": method,
            "wall_ms": (perf_counter_ns() - t0) / 1e6, "setup_ms": setup_ms, "setup_peak_rss_bytes": setup_rss,
            "peak_rss_bytes": peak_rss_bytes(), "output_sha256": output.hexdigest(),
            "cache_mode": "as_is", "threads": cfg["execution"]["threads"],
            "pid": os.getpid(), **counts, **times}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dataset", type=Path)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--freeze", action="store_true")
    parser.add_argument("--seed", type=int, default=20261204)
    parser.add_argument("--sizes", nargs="+", type=int, default=[16, 48, 96])
    parser.add_argument("--query")
    parser.add_argument("--mode", choices=["reference", "flat_batch", "flat_stream", "factorized_stream"])
    parser.add_argument("--method", choices=["B3", "B6", "OursV2"], default="B6")
    args = parser.parse_args()
    if args.freeze:
        if min(args.sizes) <= 0:
            parser.error("query sizes must be positive")
        freeze_queries(args.dataset, args.manifest, args.seed, args.sizes)
        return
    if not args.query or not args.mode:
        parser.error("pass a query and mode or use --freeze")
    content = args.manifest.read_bytes()
    manifest = json.loads(content)
    if str(args.dataset) != manifest["dataset"]:
        parser.error("dataset does not match frozen manifest")
    query = next(query for query in manifest["queries"] if query["id"] == args.query)
    outcome = measure(args.dataset, json.dumps(query), args.mode, args.method)
    outcome["query_manifest_sha256"] = hashlib.sha256(content).hexdigest()
    print(json.dumps(outcome))


if __name__ == "__main__":
    main()
