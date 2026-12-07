"""Run native COG benchmark methods from a coordinator-supplied JSON job."""

import hashlib
import json
import math
import multiprocessing
import os
from pathlib import Path
import resource
import socket
import sys
import time
import traceback

import numpy as np
import rasterio
from rasterio.windows import Window
import shapely

from sandcube.errors import CubeError
from sandcube.geo import build_weights, cell_polygon, conservative_window, project_geometry


def geometry_plan(src, cell, oracle):
    crs, transform = str(src.crs), tuple(src.transform)[:6]
    polygon = cell_polygon(cell)
    window = conservative_window(polygon, crs, transform, src.width, src.height)
    geom = project_geometry(polygon, "EPSG:4326", crs)
    r0, c0, r1, c1 = window
    shape = (r1 - r0, c1 - c0)
    if oracle:
        rows, cols = np.indices(shape)
        a, _, c, _, e, f = transform
        x, y = c + a * (cols + c0), f + e * (rows + r0)
        boxes = shapely.box(np.minimum(x, x + a), np.minimum(y, y + e),
                            np.maximum(x, x + a), np.maximum(y, y + e))
        weights = shapely.area(shapely.intersection(boxes, geom)) / abs(a * e)
    else:
        sparse = build_weights(geom, transform, window)
        weights = sparse.center.astype("float64")
        weights[sparse.boundary_rows, sparse.boundary_cols] = sparse.boundary_weights
    return window, weights


def tiles(window, shape):
    r0, c0, r1, c1 = window
    bh, bw = shape
    return [(r, c) for r in range(r0 // bh, (r1 - 1) // bh + 1)
            for c in range(c0 // bw, (c1 - 1) // bw + 1)]


def raster_window(window):
    r0, c0, r1, c1 = window
    return Window(c0, r0, c1 - c0, r1 - r0)


def subset(values, outer, inner):
    r0, c0, r1, c1 = inner
    return values[r0 - outer[0]:r1 - outer[0], c0 - outer[1]:c1 - outer[1]]


def reduce(values, valid, weights):
    selected = valid & (weights > 1e-12)
    coverage = weights[selected]
    return [int(selected.sum()), float(coverage.sum()), float(np.sum(coverage * values[selected]))]


def execute(job, assets, case, arm, cached_facts):
    start = time.perf_counter()
    metrics = dict(opens=0, read_calls=0, mask_calls=0, returned_pixels=0,
                   logical_bytes=0, tile_touches=0, unique_asset_tiles=0,
                   geometry_builds=0, fact_hits=0, geometry_ms=0., read_ms=0., reduce_ms=0.)
    facts, strategies, geometry_cache = {}, {}, {}

    def open_raster(path):
        metrics["opens"] += 1
        return rasterio.open(path)

    def read(src, win):
        started = time.perf_counter()
        window = raster_window(win)
        values = src.read(1, window=window)
        mask = src.read_masks(1, window=window)
        valid = (mask != 0) & np.isfinite(values)
        metrics["read_ms"] += (time.perf_counter() - started) * 1000
        metrics["read_calls"] += 1
        metrics["mask_calls"] += 1
        metrics["returned_pixels"] += values.size
        metrics["logical_bytes"] += values.nbytes + mask.nbytes
        touched = tiles(win, src.block_shapes[0])
        metrics["tile_touches"] += len(touched)
        asset_tiles.update(touched)
        return values, valid

    def accumulate(cell, window, values, valid, weights, extent):
        started = time.perf_counter()
        fact = reduce(subset(values, extent, window), subset(valid, extent, window), weights)
        metrics["reduce_ms"] += (time.perf_counter() - started) * 1000
        return fact

    with rasterio.Env(GDAL_CACHEMAX=64 * 2**20, GDAL_NUM_THREADS="1"):
        for asset in assets:
            asset_id = asset["id"]
            if asset["period"] not in case["periods"]:
                continue
            fingerprint = asset["sha256"]
            cells = case["cells"]
            pending = []
            for cell in cells:
                key = f"{asset_id}|{fingerprint}|{cell}"
                if key in cached_facts:
                    facts[key] = cached_facts[key]
                    metrics["fact_hits"] += 1
                else:
                    pending.append((cell, key))
            if not pending:
                continue

            asset_tiles = set()
            with open_raster(asset["path"]) as src:
                layout = str(src.crs), tuple(src.transform), src.shape
                requests = {}
                for cell, key in pending:
                    geometry_key = layout, cell
                    if geometry_key not in geometry_cache:
                        started = time.perf_counter()
                        try:
                            geometry = geometry_plan(src, cell, arm == "oracle")
                        except CubeError as error:
                            if error.code not in ("CUBE_OUTSIDE_ASSET", "CUBE_EMPTY_GEOMETRY"):
                                raise
                            geometry = None
                        metrics["geometry_ms"] += (time.perf_counter() - started) * 1000
                        metrics["geometry_builds"] += 1
                        geometry_cache[geometry_key] = geometry
                    geometry = geometry_cache[geometry_key]
                    if geometry is None:
                        facts[key] = [0, 0., 0.]
                    else:
                        requests[key] = geometry
                if not requests:
                    continue
                coords = [window for window, _ in requests.values()]
                method = arm
                if method in ("planned", "incremental"):
                    occurrences = sum(len(tiles(window, src.block_shapes[0])) for window in coords)
                    unique = set(tile for window in coords for tile in tiles(window, src.block_shapes[0]))
                    tiled_pixels = len(unique) * math.prod(src.block_shapes[0])
                    window_pixels = sum((r1 - r0) * (c1 - c0) for r0, c0, r1, c1 in coords)
                    method = ("block_stream" if occurrences >= 2 * len(unique)
                              and tiled_pixels <= 24 * window_pixels else "window_shared")
                strategies[asset_id] = method

                if method in ("whole", "bbox"):
                    extent = (0, 0, src.height, src.width)
                    if method == "bbox":
                        extent = (min(w[0] for w in coords), min(w[1] for w in coords),
                                  max(w[2] for w in coords), max(w[3] for w in coords))
                    values, valid = read(src, extent)
                    for key, (window, weights) in requests.items():
                        facts[key] = accumulate(key, window, values, valid, weights, extent)
                    del values, valid
                elif method == "block_stream":
                    block_map = {}
                    bh, bw = src.block_shapes[0]
                    for key, (window, weights) in requests.items():
                        facts[key] = [0, 0., 0.]
                        for row, col in tiles(window, (bh, bw)):
                            extent = (row * bh, col * bw, min((row + 1) * bh, src.height),
                                      min((col + 1) * bw, src.width))
                            inside = (max(window[0], extent[0]), max(window[1], extent[1]),
                                      min(window[2], extent[2]), min(window[3], extent[3]))
                            clipped = subset(weights, window, inside)
                            if np.any(clipped > 1e-12):
                                block_map.setdefault(extent, []).append((key, inside, clipped))
                    for extent, entries in sorted(block_map.items()):
                        values, valid = read(src, extent)
                        for key, window, weights in entries:
                            partial = accumulate(key, window, values, valid, weights, extent)
                            facts[key] = [a + b for a, b in zip(facts[key], partial)]
                else:
                    for key, (window, weights) in requests.items():
                        if method == "window_reopen":
                            with open_raster(asset["path"]) as separate:
                                values, valid = read(separate, window)
                        else:
                            values, valid = read(src, window)
                        facts[key] = accumulate(key, window, values, valid, weights, window)
            metrics["unique_asset_tiles"] += len(asset_tiles)

    return {"facts": facts, "strategies": strategies, **metrics,
            "worker_ms": (time.perf_counter() - start) * 1000,
            "peak_rss_bytes": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024}


def child(connection, *args):
    try:
        connection.send(execute(*args))
    except Exception:
        connection.send({"error": traceback.format_exc()})
    finally:
        connection.close()


def trial(ctx, *args):
    output, sender = ctx.Pipe(duplex=False)
    process = ctx.Process(target=child, args=(sender, *args))
    process.start()
    sender.close()
    with output:
        result = output.recv()
    process.join()
    return result


def main():
    job = json.load(sys.stdin)
    assets = job["assets"]
    for asset in assets:
        path = Path(asset["path"])
        with path.open("rb") as file:
            asset["sha256"] = hashlib.file_digest(file, "sha256").hexdigest()
        asset["bytes"] = path.stat().st_size
        del asset["path"]
        asset["path"] = str(path)
    print(json.dumps({"type": "worker", "host": socket.gethostname(), "pid": os.getpid(),
                      "assets": assets, "gdal": rasterio.__gdal_version__,
                      "rasterio": rasterio.__version__}), flush=True)
    ctx = multiprocessing.get_context("fork")
    previous = {}
    for case in job["cases"]:
        oracle = trial(ctx, job, assets, case, "oracle", {})
        print(json.dumps({"type": "reference", "case": case["name"], **oracle}), flush=True)
        if "error" in oracle:
            return 1
        for repeat in range(job["repeats"]):
            arms = case["arms"]
            offset = repeat % len(arms)
            for arm in arms[offset:] + arms[:offset]:
                start = time.perf_counter()
                inputs = previous if arm == "incremental" else {}
                result = trial(ctx, job, assets, case, arm, inputs)
                print(json.dumps({"type": "trial", "case": case["name"], "arm": arm, "repeat": repeat,
                                  "worker_round_ms": (time.perf_counter() - start) * 1000,
                                  **result}), flush=True)
                if arm == "planned" and case["name"] == "dense":
                    previous = result.get("facts", {})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
