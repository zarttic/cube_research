"""Run the frozen single-node comparison and record every timed trial."""
from __future__ import annotations

import argparse
import csv
import itertools
import json
import os
import platform
import random
import time
from importlib.metadata import version
from pathlib import Path

import numpy as np
import rasterio
from dggs_aa.blocks import window_blocks
from dggs_aa.core import sha256_file, win_union
from dggs_aa.methods import output_hash
from dggs_aa.reader import Reader

from executors import execute, exact_rectangles
from workloads import controlled_workloads, h3_workloads, load_asset, make_synthetic, oracle

SENTINEL_SHA256 = "2be31d13967c737d0f7cf71d7f47fd9b0f570926d9c3448b17d0739c24abb832"
METHODS = ("B3", "B4", "B11", "B6", "EXACT")
REPEATS = 5
ORDER_SEED = 47039
CACHE_ORDER = (32, 1)
SENTINEL_NAME = "S2A_52TER_20240615_0_L2A_B04.tif"
SENTINEL_URL = ("https://sentinel-cogs.s3.us-west-2.amazonaws.com/"
                "sentinel-s2-l2a-cogs/52/T/ER/2024/6/S2A_52TER_20240615_0_L2A/B04.tif")
FIELDS = (
    "asset", "block_width", "block_height", "scenario", "resolution", "query_id",
    "draw", "windows", "unique_blocks", "block_touches", "bounding_blocks",
    "exact_rectangles", "cache_mib", "round", "order", "method", "total_ns",
    "read_ns", "planning_ns", "reconstruct_ns", "read_calls", "opened_assets",
    "api_pixels", "itemsize", "output_sha256", "status", "error",
)


def warm_file(path: Path) -> None:
    # Separate OS-page warmup from each trial's new GDAL handle and block cache.
    buffer = bytearray(1 << 20)
    with path.open("rb", buffering=0) as fh:
        while fh.readinto(buffer):
            pass


def describe(asset, requests):
    unique = set()
    touches = 0
    box = requests[0].window
    for req in requests:
        cells = window_blocks(req.window, asset.block_width, asset.block_height)
        touches += len(cells)
        unique.update(cells)
        box = win_union(box, req.window)
    return {
        "asset": asset.asset_id, "block_width": asset.block_width,
        "block_height": asset.block_height, "itemsize": asset.itemsize,
        "windows": len(requests), "unique_blocks": len(unique), "block_touches": touches,
        "bounding_blocks": len(window_blocks(box, asset.block_width, asset.block_height)),
        "exact_rectangles": len(exact_rectangles(unique)),
    }


def write_json(path: Path, payload: dict) -> None:
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def run(data: Path, outdir: Path, mock: list[Path], mock_sha256: list[str]) -> None:
    start = time.monotonic()
    outdir.mkdir(parents=True, exist_ok=False)
    if mock:
        if [sha256_file(p) for p in mock] != mock_sha256:
            raise ValueError("unexpected worker input SHA-256")
        assets = [load_asset(p, f"mock_{i}") for i, p in enumerate(mock, start=1)]
    else:
        if sha256_file(data / SENTINEL_NAME) != SENTINEL_SHA256:
            raise ValueError("unexpected Sentinel input SHA-256")
        assets = [*make_synthetic(data), load_asset(data / SENTINEL_NAME, "sentinel")]
    source_files = list(Path(__file__).parent.glob("*.py"))
    source_files += list((Path(__file__).parents[2] / "src" / "dggs_aa").glob("*.py"))
    source_files = [f for f in source_files if f.stem not in {"summarize", "report"}]
    hostinfo = Path("/proc/cpuinfo").read_text(encoding="utf-8")
    metadata = {
        "status": "running", "platform": platform.platform(), "python": platform.python_version(),
        "cpu": next(line.split(":", 1)[1].strip() for line in hostinfo.splitlines()
                    if line.startswith("model name")),
        "affinity": sorted(os.sched_getaffinity(0)),
        "packages": {p: version(p) for p in ("numpy", "rasterio", "h3", "pyproj", "shapely")},
        "gdal": rasterio.__gdal_version__, "sentinel_url": SENTINEL_URL,
        "methods": METHODS, "repeats": REPEATS, "order_seed": ORDER_SEED,
        "protocol": "mock-worker" if mock else "main",
        "cache_mib_controlled": CACHE_ORDER, "cache_mib_h3": CACHE_ORDER[:1], "gdal_threads": 1,
        "cache_protocol": "file read before asset batch; new GDAL handle each trial; no OS eviction",
        "runtime_source_sha256": {str(f.relative_to(Path(__file__).parents[2])): sha256_file(f)
                                  for f in sorted(source_files)},
        "assets": [{**asset.to_row(), "uri": Path(asset.uri).name,
                    "sha256": sha256_file(Path(asset.uri))} for asset in assets],
    }
    write_json(outdir / "manifest.json", metadata)
    count = failures = cases = 0
    rng = random.Random(ORDER_SEED)
    with (outdir / "trials.csv").open("x", newline="", encoding="utf-8") as raw:
        writer = csv.DictWriter(raw, fieldnames=FIELDS)
        writer.writeheader()
        for asset in assets:
            warm_file(Path(asset.uri))
            workloads = (h3_workloads(asset, scenarios=("compact", "scattered"),
                                      sizes=(8, 32), resolutions=(8,))
                         if mock else h3_workloads(asset))
            if asset.asset_id.startswith("synthetic_"):
                workloads = itertools.chain(controlled_workloads(asset), workloads)
            for scenario, res, qid, draw, requests in workloads:
                cases += 1
                expected = oracle(asset, requests)
                masks = {r.req_id: r.mask for r in requests if r.mask is not None}
                digest = output_hash(expected, masks)
                context = {**describe(asset, requests), "scenario": scenario, "resolution": res,
                           "query_id": qid, "draw": draw}
                for cache in CACHE_ORDER if res == 0 else CACHE_ORDER[:1]:
                    for repeat in range(REPEATS):
                        methods = list(METHODS)
                        rng.shuffle(methods)
                        for order, method in enumerate(methods):
                            row = {**context, "cache_mib": cache, "round": repeat,
                                   "order": order, "method": method}
                            actual = None
                            try:
                                t0 = time.perf_counter_ns()
                                with Reader({asset.asset_id: asset}, cache_mib=cache, threads=1) as rd:
                                    actual, plan_ns, reconstruct_ns = execute(method, asset, requests, rd)
                                elapsed = time.perf_counter_ns() - t0
                                stats = rd.stats
                                row.update(total_ns=elapsed, read_ns=round(stats.read_ms * 1_000_000),
                                           planning_ns=plan_ns, reconstruct_ns=reconstruct_ns,
                                           read_calls=stats.read_calls, opened_assets=stats.open_calls,
                                           api_pixels=stats.pixels_read)
                                if actual.keys() != expected.keys() or any(
                                    actual[k].dtype != v.dtype or not np.array_equal(actual[k], v, equal_nan=True)
                                    for k, v in expected.items()
                                ):
                                    raise ValueError("different native output")
                                actual_digest = output_hash(actual, masks)
                                if actual_digest != digest:
                                    raise ValueError("different byte-level output or mask")
                                row.update(output_sha256=actual_digest, status="ok")
                            except Exception as exc:
                                row.update(status="error", error=f"{type(exc).__name__}: {exc}")
                                failures += 1
                            finally:
                                del actual  # Release outputs outside both this trial and the next.
                            writer.writerow(row)
                            count += 1
                raw.flush()
            print(f"{asset.asset_id}: {cases} cases, {count} trials, {failures} errors (cumulative)", flush=True)
    metadata.update(status="failed" if failures else "complete", trials=count, cases=cases,
                    failures=failures, elapsed_s=round(time.monotonic() - start, 3))
    write_json(outdir / "manifest.json", metadata)
    if failures:
        raise SystemExit(f"{failures} failed trials; see {outdir / 'trials.csv'}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    inputs = parser.add_mutually_exclusive_group(required=True)
    inputs.add_argument("--data", type=Path)
    inputs.add_argument("--mock", type=Path, nargs="+")
    parser.add_argument("--mock-sha256", nargs="+", default=[])
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    if args.mock and len(args.mock) != len(args.mock_sha256):
        parser.error("--mock and --mock-sha256 must have matching lengths")
    run(args.data, args.out, args.mock, args.mock_sha256)


if __name__ == "__main__":
    main()
