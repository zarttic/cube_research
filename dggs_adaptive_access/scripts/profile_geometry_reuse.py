"""Pair native COG reads with and without query-local geometry mask reuse."""

import argparse
import json
import os
from collections import Counter
from contextlib import contextmanager
from functools import lru_cache
from hashlib import sha256
from pathlib import Path
import subprocess
import sys
from time import perf_counter_ns
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import rasterio

import benchmark_indexed_read as driver
from dggs_aa import grid


ARMS = ("current", "geometry_reuse")


def measure(manifest, query_id, arm):
    source = manifest.read_bytes()
    payload = json.loads(source)
    query = next(q for q in payload["queries"] if q["id"] == query_id)
    counts = Counter()
    nanos = Counter()
    peak_cache_bytes = 0

    @lru_cache(maxsize=256)
    def geometric_mask(crs, transform, cell_id, window):
        nonlocal peak_cache_bytes
        # The affine and window already fix the rasterization grid.
        template = SimpleNamespace(crs=crs, transform=transform)
        mask = grid.cell_mask(cell_id, template, window)
        counts["computed_geometry"] += 1
        peak_cache_bytes = max(peak_cache_bytes, min(256, geometric_mask.cache_info().currsize + 1)
                               * max(mask.nbytes, counts["largest_mask_bytes"]))
        return mask

    def compute(cell_id, asset, window):
        started = perf_counter_ns()
        if arm == "geometry_reuse":
            result = geometric_mask(asset.crs, tuple(asset.transform), cell_id, tuple(window))
        else:
            result = grid.cell_mask(cell_id, asset, window)
            counts["computed_geometry"] += 1
        nanos["geometry"] += perf_counter_ns() - started
        counts["largest_mask_bytes"] = max(counts["largest_mask_bytes"], result.nbytes)
        return result

    @contextmanager
    def observe_masks(uri):
        with rasterio.open(uri) as dataset:
            def read_masks(*args, **kwargs):
                started = perf_counter_ns()
                try:
                    return dataset.read_masks(*args, **kwargs)
                finally:
                    nanos["raster_mask"] += perf_counter_ns() - started

            yield SimpleNamespace(read_masks=read_masks)

    with patch.object(driver, "cell_mask", compute), patch.object(
        driver, "rasterio", SimpleNamespace(open=observe_masks)
    ):
        row = driver.measure(Path(payload["dataset"]), json.dumps(query), "factorized_stream", "OursV2")
    return {
        **row, "arm": arm, "manifest_sha256": sha256(source).hexdigest(),
        "geometry_ms": nanos["geometry"] / 1e6, "raster_mask_ms": nanos["raster_mask"] / 1e6,
        "computed_geometry": counts["computed_geometry"], "geometry_hits": geometric_mask.cache_info().hits,
        "cache_retained_bytes_upper_bound": peak_cache_bytes,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifests", nargs="+", required=True, type=Path)
    parser.add_argument("--query", default="n10-1-0")
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--reference-run", default="20261204T064312Z")
    parser.add_argument("--out", type=Path)
    parser.add_argument("--arm", choices=ARMS)
    args = parser.parse_args()
    if args.arm:
        print(json.dumps(measure(args.manifests[0], args.query, args.arm)))
        return
    if not args.out or args.repeats < 1:
        parser.error("Provide --out and positive --repeats")
    env = {**os.environ, "OMP_NUM_THREADS": "1", "OPENBLAS_NUM_THREADS": "1"}
    with args.out.open("x", encoding="utf-8") as output:
        for manifest in args.manifests:
            dataset = manifest.stem.removeprefix("indexed_read_")
            ref_path = Path(f"results/v15/raw/indexed_read_{dataset}_{args.reference_run}.jsonl")
            with ref_path.open() as inputs:
                ref = next(row for row in map(json.loads, inputs)
                           if row["query"] == args.query and row["mode"] == "reference")
            for repeat in range(args.repeats):
                order = ARMS if repeat % 2 == 0 else ARMS[::-1]
                for arm in order:
                    command = [sys.executable, __file__, "--manifests", str(manifest),
                               "--query", args.query, "--arm", arm]
                    result = subprocess.run(command, env=env, text=True, capture_output=True)
                    if result.returncode:
                        print(json.dumps({"dataset": dataset, "arm": arm, "repeat": repeat,
                                          "error": result.stderr}), file=output, flush=True)
                        raise RuntimeError(f"{dataset} {arm} failed")
                    row = json.loads(result.stdout)
                    row["dataset_key"] = dataset
                    row["repeat"] = repeat
                    row["correct"] = (row["manifest_sha256"] == ref["query_manifest_sha256"]
                                      and all(row[k] == ref[k] for k in ("requests", "output_bytes", "output_sha256")))
                    print(json.dumps(row), file=output, flush=True)
                    print(dataset, arm, repeat, row["correct"], round(row["wall_ms"]), flush=True)
                    if not row["correct"]:
                        raise ValueError(f"{dataset} {arm} output differs from the direct-read reference")


if __name__ == "__main__":
    main()
