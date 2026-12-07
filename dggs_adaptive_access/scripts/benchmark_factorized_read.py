"""Compare three planning paths using the same native reader and output consumer."""

from __future__ import annotations

import argparse
import hashlib
import itertools
import json
from collections import defaultdict
from dataclasses import replace
from pathlib import Path
from time import perf_counter

import numpy as np
import pandas as pd
import yaml

from dggs_aa.core import Request, load_assets_csv, peak_rss_bytes
from dggs_aa.grid import cell_mask
from dggs_aa.methods import run_method
from dggs_aa.v14.access import load_model


def make_requests(asset_id, spatial):
    return [
        Request(position, "factorized_read", cell, asset_id, 1, window)
        for position, cell, window in spatial
    ]


def benchmark(dataset: Path, mode: str, method: str, cell_count: int, years: list[int] | None) -> dict:
    cfg = yaml.safe_load(Path("configs/v14/access.yaml").read_text())
    model = load_model(Path("results/v14/D0_M"))
    assets = load_assets_csv(dataset / "assets.csv")
    layouts = pd.read_parquet(dataset / "layouts.parquet", columns=["layout_id", "affine"])
    affines = {row.layout_id: tuple(float(x) for x in row.affine) for row in layouts.itertuples(index=False)}
    assets = {
        a.asset_id: replace(a, transform=affines[a.scene])
        for a in assets if a.count == 1 and (years is None or a.year in years)
    }
    if not assets:
        raise ValueError(f"No single-band assets match {dataset} and {years}")

    windows = pd.read_parquet(dataset / "cell_layout_r8.parquet")
    region = min(windows.region_id)
    windows = windows.loc[windows.region_id == region].drop(columns=["region_id"])
    eligible = {asset.scene for asset in assets.values()}
    windows = windows.loc[windows.layout_id.isin(eligible)]
    cells = sorted(windows.cell_id.unique())
    count = min(cell_count, len(cells))
    if not count:
        raise ValueError(f"No cells match the selected region and assets in {dataset}")
    query = [cells[index * len(cells) // count] for index in range(count)]
    query.append(query[0])
    positions = defaultdict(list)
    for position, cell in enumerate(query):
        positions[cell].append(position)
    windows = windows.loc[windows.cell_id.isin(positions)]
    hit_layouts = set(windows.layout_id)
    assets = {aid: asset for aid, asset in sorted(assets.items()) if asset.scene in hit_layouts}
    before_rss = peak_rss_bytes()

    start = perf_counter()
    spatial = defaultdict(list)
    for row in windows.itertuples(index=False):
        window = (row.r0, row.c0, row.r1, row.c1)
        spatial[row.layout_id].extend((pos, row.cell_id, window) for pos in positions[row.cell_id])
    for group in spatial.values():
        group.sort()
    spatial_rows = sum(map(len, spatial.values()))

    if mode == "flat_batch":
        batches = [(aid, make_requests(aid, spatial[asset.scene])) for aid, asset in assets.items()]
    elif mode == "flat_stream":
        batches = ((aid, make_requests(aid, spatial[asset.scene])) for aid, asset in assets.items())
    else:
        group_assets = defaultdict(list)
        for aid, asset in assets.items():
            group_assets[asset.scene].append(aid)
        descriptors = sorted((aid, layout) for layout, ids in group_assets.items() for aid in ids)
        batches = ((aid, make_requests(aid, spatial[layout])) for aid, layout in descriptors)
    init_plan_ms = (perf_counter() - start) * 1e3

    result_hash = hashlib.sha256()
    read_ms = block_plan_ms = consumer_ms = materialize_ms = 0.0
    logical_bytes = reads = requests = 0
    materialized = []
    iterator = iter(batches)
    while True:
        tick = perf_counter()
        batch = next(iterator, None)
        materialize_ms += (perf_counter() - tick) * 1e3
        if batch is None:
            break
        aid, reqs = batch
        out = run_method(method, reqs, {aid: assets[aid]}, model, cfg)
        reads += out.stats.read_calls
        read_ms += out.stats.read_ms
        block_plan_ms += out.stats.plan_ms
        logical_bytes += out.stats.bytes_read
        requests += len(reqs)
        tick = perf_counter()
        for req in reqs:
            array = np.ascontiguousarray(out.arrays[req.req_id])
            mask = cell_mask(req.cell_id, assets[aid], req.window) & np.isfinite(array)
            if assets[aid].nodata is not None:
                mask &= array != assets[aid].nodata
            header = json.dumps([aid, req.req_id, req.cell_id, req.window, str(array.dtype)]).encode()
            if mode == "flat_batch":
                materialized.append((header, array, mask))
            else:
                result_hash.update(header)
                result_hash.update(array.tobytes())
                result_hash.update(mask.tobytes())
        consumer_ms += (perf_counter() - tick) * 1e3

    tick = perf_counter()
    for header, array, mask in materialized:
        result_hash.update(header)
        result_hash.update(array.tobytes())
        result_hash.update(mask.tobytes())
    consumer_ms += (perf_counter() - tick) * 1e3
    return {
        "dataset": str(dataset), "region": str(region), "query": query, "years": years,
        "mode": mode, "method": method, "assets": len(assets), "spatial_rows": spatial_rows,
        "requests": requests, "wall_ms": (perf_counter() - start) * 1e3,
        "initial_plan_ms": init_plan_ms, "materialize_requests_ms": materialize_ms,
        "block_plan_ms": block_plan_ms, "read_ms": read_ms, "consumer_ms": consumer_ms,
        "read_calls": reads, "reader_delivered_bytes": logical_bytes,
        "peak_rss_bytes": peak_rss_bytes(), "setup_peak_rss_bytes": before_rss,
        "output_sha256": result_hash.hexdigest(),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dataset", type=Path)
    parser.add_argument("--mode", choices=["flat_batch", "flat_stream", "factorized_stream"], required=True)
    parser.add_argument("--method", choices=["B3", "B6", "OursV2"], default="B6")
    parser.add_argument("--cells", type=int, default=24)
    parser.add_argument("--years", nargs="+", type=int)
    args = parser.parse_args()
    if args.cells <= 0:
        parser.error("--cells must be positive")
    print(json.dumps(benchmark(args.dataset, args.mode, args.method, args.cells, args.years)))


if __name__ == "__main__":
    main()
