"""E32: matched-boundary retest of project fractional statistics vs exactextract.

This is a small, separate follow-up to E27.  It reuses the existing real NDVI
COGs on workers .13/.14 and the staged exactextract 0.3.0 site.  Both arms start
from the same already-projected H3 geometry and the same open COG.  Each timed
call performs its own implementation-specific preparation, coverage, raster
read and reduction, and returns the four checked fields:

* integer valid touched-pixel count
* sum of coverage fractions over those pixels
* coverage-weighted value sum
* coverage-weighted mean

The project arm derives a conservative native rectangle directly from the
projected polygon bounds (pad 2 pixels), calls ``sandcube.geo.build_weights``
and the shipping ``SparseWeights.accumulate`` kernel.  The library arm builds a
JSON feature from the same projected geometry and calls the public
``exact_extract`` API.  Neither arm caches per-polygon coverage.  A common
conservative warm read plus one untimed call per arm is done before the eight
balanced alternating timed rounds.  Correctness checks (including an
independent per-pixel Shapely oracle on a subset) are always performed after
both timers stop.

The frozen E32 manifest records the geographic groups, asset SHA-256 values,
worker library versions, thresholds and timing protocol.  Raw JSONL, worker
stderr and the generated summary live in a new, isolated results directory.

    python dggs_adaptive_access/scripts/profile_exactextract_matched.py run \
        --manifest dggs_adaptive_access/manifests/v15/exactextract_matched_e32_*.json \
        --out dggs_adaptive_access/results/v15/raw/exactextract_matched_e32_YYYYMMDDTHHMMSSZ/measurements
"""

from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import posixpath
import shlex
import socket
import statistics
import subprocess
import sys
import time
import traceback


EXACTEXTRACT_VERSION = "0.3.0"
EXACTEXTRACT_WHEEL = (
    "exactextract-0.3.0-cp312-cp312-manylinux_2_27_x86_64."
    "manylinux_2_28_x86_64.whl"
)
EXACTEXTRACT_WHEEL_SHA256 = (
    "7edb8c3654fabe25a5bebde0769e80a0bdba604e93e3a7ba9ea8054ff0571cef"
)
DEFAULT_SITE = "/tmp/e27_exactextract/site"
SANDBOX_SRC = "/home/liyajun/projects/sandcube_worker/packages/sandcube/src"
POSTGRES_PYTHON = "/home/liyajun/projects/sandcube_worker/run/postgresql-python"
SSH_OPTIONS = [
    "-T",
    "-o", "BatchMode=yes",
    "-o", "StrictHostKeyChecking=yes",
    "-o", "ConnectTimeout=8",
]
TOLERANCE = {"rel": 1e-6, "abs": 1e-6}
COVERAGE_EPS = 1e-12
WINDOW_PAD = 2
ROUNDS = 8


# --------------------------------------------------------------------------- #
# shared helpers (coordinator and worker)
# --------------------------------------------------------------------------- #
def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def finite(value):
    if value is None:
        return None
    value = float(value)
    return value if math.isfinite(value) else None


def close(a, b, *, rel=TOLERANCE["rel"], abs_=TOLERANCE["abs"]) -> bool:
    if a is None or b is None:
        return a is None and b is None
    return math.isclose(float(a), float(b), rel_tol=rel, abs_tol=abs_)


def median(values):
    valid = [float(v) for v in values if v is not None and math.isfinite(float(v))]
    return statistics.median(valid) if valid else None


def range_pair(values):
    valid = [float(v) for v in values if v is not None and math.isfinite(float(v))]
    return [min(valid), max(valid)] if valid else [None, None]


def remote_env(site: str) -> list[str]:
    return [
        "env",
        "PYTHONDONTWRITEBYTECODE=1",
        "OPENBLAS_NUM_THREADS=1",
        "OMP_NUM_THREADS=1",
        f"PYTHONPATH={site}:{SANDBOX_SRC}:{POSTGRES_PYTHON}",
    ]


def ssh_host(node: dict, user: str) -> str:
    return f"{user}@{node['host']}"


def parse_rows(lines):
    rows = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError:
            rows.append({"type": "parse_error", "line": line})
    return rows


def native_window(geometry, transform, width, height, *, pad=WINDOW_PAD):
    """Conservative native-pixel rectangle from projected geometry bounds.

    No lon/lat densification or reprojection is involved: both timed arms begin
    from this same projected polygon.  The bounds are mapped through the affine
    transform, then expanded by ``pad`` pixels before clipping to the raster.
    """
    a, b, c, d, e, f = transform
    minx, miny, maxx, maxy = geometry.bounds
    determinant = a * e - b * d
    if abs(determinant) < 1e-12:
        return None
    corners = [(minx, miny), (minx, maxy), (maxx, miny), (maxx, maxy)]
    cols, rows = [], []
    for x, y in corners:
        dx, dy = x - c, y - f
        cols.append((e * dx - b * dy) / determinant)
        rows.append((-d * dx + a * dy) / determinant)
    c0 = max(0, int(math.floor(min(cols))) - pad)
    r0 = max(0, int(math.floor(min(rows))) - pad)
    c1 = min(width, int(math.ceil(max(cols))) + pad)
    r1 = min(height, int(math.ceil(max(rows))) + pad)
    if r1 <= r0 or c1 <= c0:
        return None
    return (r0, c0, r1, c1)


def metrics_from_project(values, valid, weights, window):
    """Expand sparse weights only for the oracle check, never in timing."""
    import numpy as np

    full = np.zeros(weights.shape, dtype=np.float64)
    full[weights.center] = 1.0
    full[weights.boundary_rows, weights.boundary_cols] = weights.boundary_weights
    selected = valid & (full > COVERAGE_EPS)
    count = int(selected.sum())
    coverage_sum = float(full[selected].sum()) if count else 0.0
    weighted_sum = float(np.sum(full[selected] * values[selected])) if count else 0.0
    mean = weighted_sum / coverage_sum if coverage_sum > 0 else None
    return full, {
        "touched": count,
        "coverage_sum": coverage_sum,
        "weighted_sum": weighted_sum,
        "mean": mean,
    }


# --------------------------------------------------------------------------- #
# worker
# --------------------------------------------------------------------------- #
def worker_main(args) -> int:
    """Read one job JSON from stdin and emit JSON lines on stdout."""

    sys.path.insert(0, args.exactextract_site)
    import numpy as np
    import rasterio
    from rasterio.windows import Window
    import shapely
    from shapely.geometry import mapping
    import exactextract
    from exactextract import exact_extract
    from exactextract.feature import JSONFeatureSource
    from exactextract.raster import RasterioRasterSource
    import h3
    from sandcube.geo import (
        SparseWeights, build_weights, cell_polygon, project_geometry,
    )

    if exactextract.__version__ != EXACTEXTRACT_VERSION:
        print(json.dumps({"type": "error",
                          "message": f"exactextract {exactextract.__version__} != "
                                     f"{EXACTEXTRACT_VERSION}"}), flush=True)
        return 2

    class FiniteRasterioRasterSource(RasterioRasterSource):
        """Rasterio source whose valid mask also excludes non-finite values."""

        def read_window(self, x0, y0, nx, ny):
            array = super().read_window(x0, y0, nx, ny)
            data = np.ma.getdata(array)
            mask = np.ma.getmaskarray(array).copy()
            with np.errstate(invalid="ignore"):
                mask |= ~np.isfinite(data)
            return np.ma.masked_array(data, mask)

    def project_measure(ds, transform, geometry):
        started = time.perf_counter()
        window = native_window(geometry, transform, ds.width, ds.height)
        if window is None:
            metrics = {"touched": 0, "coverage_sum": 0.0,
                       "weighted_sum": 0.0, "mean": None}
        else:
            sparse = build_weights(geometry, transform, window)
            r0, c0, r1, c1 = window
            raster_window = Window(c0, r0, c1 - c0, r1 - r0)
            values = ds.read(1, window=raster_window)
            mask = ds.read_masks(1, window=raster_window)
            valid = (mask != 0) & np.isfinite(values)
            weight_sum, value_sum, count = sparse.accumulate(values, valid)
            metrics = {
                "touched": int(count),
                "coverage_sum": float(weight_sum),
                "weighted_sum": float(value_sum),
                "mean": (float(value_sum) / float(weight_sum)
                         if weight_sum > 0 else None),
            }
        return metrics, (time.perf_counter() - started) * 1000, window

    def exact_measure(ds, source, srs_wkt, geometry, strategy):
        started = time.perf_counter()
        feature = JSONFeatureSource(
            {"type": "Feature", "id": "cell", "properties": {},
             "geometry": mapping(geometry)},
            srs_wkt=srs_wkt,
        )
        result = exact_extract(
            source,
            feature,
            ["count", "sum", "mean", "coverage"],
            strategy=strategy,
            output="geojson",
            progress=False,
        )
        properties = result[0]["properties"]
        coverage = np.asarray(properties.get("coverage", []), dtype=np.float64)
        coverage = coverage[np.isfinite(coverage)]
        touched = int(np.count_nonzero(coverage > COVERAGE_EPS))
        mean = float(properties["mean"]) if np.isfinite(properties["mean"]) else None
        metrics = {
            "touched": touched,
            "coverage_sum": float(properties["count"]),
            "weighted_sum": float(properties["sum"]),
            "mean": mean,
        }
        return metrics, (time.perf_counter() - started) * 1000, coverage

    def compare_metrics(project, exact):
        count_ok = int(project["touched"]) == int(exact["touched"])
        coverage_ok = close(project["coverage_sum"], exact["coverage_sum"])
        sum_ok = close(project["weighted_sum"], exact["weighted_sum"])
        mean_ok = close(project["mean"], exact["mean"])
        return {
            "count_equal": count_ok,
            "coverage_sum_equal": coverage_ok,
            "weighted_sum_equal": sum_ok,
            "mean_equal": mean_ok,
            "matched": count_ok and coverage_ok and sum_ok and mean_ok,
            "count_delta": int(exact["touched"]) - int(project["touched"]),
            "coverage_sum_delta": finite(exact["coverage_sum"] - project["coverage_sum"]),
            "weighted_sum_delta": finite(exact["weighted_sum"] - project["weighted_sum"]),
        }

    def oracle_measure(ds, transform, geometry, window):
        if window is None:
            return None
        r0, c0, r1, c1 = window
        shape = (r1 - r0, c1 - c0)
        a, b, c, d, e, f = transform
        rows, cols = np.indices(shape)
        x = c + a * (cols + c0) + b * (rows + r0)
        y = f + d * (cols + c0) + e * (rows + r0)
        boxes = shapely.box(
            np.minimum(x, x + a),
            np.minimum(y, y + e),
            np.maximum(x, x + a),
            np.maximum(y, y + e),
        )
        determinant = abs(a * e - b * d)
        weights = shapely.area(shapely.intersection(boxes, geometry)) / determinant
        weights = np.clip(weights, 0.0, 1.0)
        raster_window = Window(c0, r0, c1 - c0, r1 - r0)
        values = ds.read(1, window=raster_window)
        mask = ds.read_masks(1, window=raster_window)
        valid = (mask != 0) & np.isfinite(values)
        selected = valid & (weights > COVERAGE_EPS)
        count = int(selected.sum())
        coverage_sum = float(weights[selected].sum()) if count else 0.0
        weighted_sum = float(np.sum(weights[selected] * values[selected])) if count else 0.0
        metrics = {
            "touched": count,
            "coverage_sum": coverage_sum,
            "weighted_sum": weighted_sum,
            "mean": weighted_sum / coverage_sum if coverage_sum > 0 else None,
        }
        return {"metrics": metrics, "weights": weights, "values": values,
                "valid": valid, "window": window}

    def exact_pixel_check(ds, source, srs_wkt, geometry, strategy, oracle):
        result = exact_extract(
            source,
            JSONFeatureSource(
                {"type": "Feature", "id": "cell", "properties": {},
                 "geometry": mapping(geometry)},
                srs_wkt=srs_wkt,
            ),
            ["coverage", "values", "center_x", "center_y"],
            strategy=strategy,
            output="geojson",
            progress=False,
        )
        properties = result[0]["properties"]
        coverage = np.atleast_1d(np.asarray(properties.get("coverage", []),
                                             dtype=np.float64))
        values = np.atleast_1d(np.asarray(properties.get("values", [])))
        center_x = np.atleast_1d(np.asarray(properties.get("center_x", []),
                                            dtype=np.float64))
        center_y = np.atleast_1d(np.asarray(properties.get("center_y", []),
                                            dtype=np.float64))
        base = {
            "coverage_count": int(len(coverage)),
            "value_count": int(len(values)),
            "center_count": int(len(center_x)),
            "count_equal": bool(len(coverage) == len(values) == len(center_x)
                                == len(center_y)),
            "center_inside": False,
            "coverage_max_abs_diff": None,
            "value_max_abs_diff": None,
            "value_mismatch_count": None,
            "mapping_matched": False,
        }
        if not base["count_equal"]:
            return base
        if len(coverage) == 0:
            return {**base, "center_inside": True, "coverage_max_abs_diff": 0.0,
                    "value_max_abs_diff": 0.0, "value_mismatch_count": 0,
                    "mapping_matched": True}
        a, b, c, d, e, f = tuple(ds.transform)[:6]
        r0, c0 = oracle["window"][0], oracle["window"][1]
        cols = np.rint((center_x - c - a / 2.0) / a).astype(np.int64) - c0
        rows = np.rint((center_y - f - e / 2.0) / e).astype(np.int64) - r0
        weights = oracle["weights"]
        values_ref = oracle["values"]
        inside = ((rows >= 0) & (rows < weights.shape[0])
                  & (cols >= 0) & (cols < weights.shape[1]))
        if not np.all(inside):
            return {**base, "center_inside": False}
        expected_weights = weights[rows, cols]
        expected_values = values_ref[rows, cols]
        coverage_diff = float(np.max(np.abs(coverage - expected_weights)))
        value_diff = float(np.max(np.abs(
            np.asarray(values, dtype=np.float64) - np.asarray(expected_values, dtype=np.float64)
        )))
        value_mismatch = int(np.count_nonzero(
            ~np.isclose(np.asarray(values, dtype=np.float64),
                        np.asarray(expected_values, dtype=np.float64),
                        rtol=0.0, atol=TOLERANCE["abs"])
        ))
        matched = (coverage_diff <= TOLERANCE["abs"]
                   and value_diff <= TOLERANCE["abs"])
        return {
            **base,
            "center_inside": True,
            "coverage_max_abs_diff": coverage_diff,
            "value_max_abs_diff": value_diff,
            "value_mismatch_count": value_mismatch,
            "mapping_matched": bool(matched),
        }

    def versions():
        geo = sys.modules["sandcube.geo"]
        return {
            "python": sys.version.split()[0],
            "exactextract": exactextract.__version__,
            "rasterio": rasterio.__version__,
            "gdal": rasterio.__gdal_version__,
            "numpy": np.__version__,
            "shapely": shapely.__version__,
            "h3": h3.__version__,
            "sandcube": getattr(sys.modules["sandcube"], "__version__", None),
            "sandcube_geo_sha256": file_sha256(Path(geo.__file__)),
        }

    def verify_versions(expected):
        actual = versions()
        verified = ("python", "exactextract", "rasterio", "gdal", "numpy",
                    "shapely", "h3", "sandcube", "sandcube_geo_sha256")
        mismatched = {
            key: {"expected": expected.get(key), "actual": actual.get(key)}
            for key in verified if actual.get(key) != expected.get(key)
        }
        return actual, mismatched

    def emit(row):
        print(json.dumps(row, allow_nan=False), flush=True)

    job = json.load(sys.stdin)
    groups = job["groups"]
    correctness_groups = job.get("correctness_only", [])
    rounds = int(job["rounds"])
    strategy = job.get("strategy", "feature-sequential")
    oracle_limit = int(job.get("oracle_limit", 1))

    actual_versions, mismatched = verify_versions(job.get("versions", {}))
    emit({
        "type": "meta",
        "host": socket.gethostname(),
        "pid": os.getpid(),
        "source_sha256": job.get("source_sha256"),
        "strategy": strategy,
        "rounds": rounds,
        "versions": actual_versions,
        "version_mismatch": mismatched,
    })
    if mismatched:
        emit({"type": "error", "message": "frozen worker versions do not match",
              "detail": mismatched})
        return 2

    errors = 0
    pairs = 0
    oracle_rows = 0
    correctness_rows = 0
    digest_cache = {}

    def verify_asset(asset):
        path = Path(asset["path"])
        if not path.exists():
            emit({"type": "error", "asset": asset["id"],
                  "message": f"missing raster {path}"})
            return None, 1
        digest = digest_cache.get(str(path))
        if digest is None:
            digest = file_sha256(path)
            digest_cache[str(path)] = digest
        if digest != asset["sha256"]:
            emit({"type": "error", "asset": asset["id"],
                  "message": f"SHA-256 mismatch for {path}: {digest} != "
                             f"{asset['sha256']}"})
            return None, 1
        return path, 0

    for group in groups:
        asset = group["asset"]
        path, failed = verify_asset(asset)
        if failed:
            errors += failed
            continue
        try:
            with rasterio.Env(GDAL_CACHEMAX=64 * 2**20, GDAL_NUM_THREADS="1"):
                with rasterio.open(path) as ds:
                    transform = tuple(ds.transform)[:6]
                    emit({
                        "type": "asset",
                        "group": group["name"],
                        "id": asset["id"],
                        "path": str(path),
                        "sha256": asset["sha256"],
                        "bytes": path.stat().st_size,
                        "crs": str(ds.crs),
                        "transform": list(transform),
                        "shape": [ds.height, ds.width],
                        "block_shapes": [list(shape) for shape in ds.block_shapes],
                    })
                    source = FiniteRasterioRasterSource(ds, 1, name=asset["id"])
                    srs_wkt = ds.crs.wkt
                    prepared = []
                    for cell in group["cells"]:
                        projected = project_geometry(cell_polygon(cell),
                                                     "EPSG:4326", str(ds.crs))
                        if not projected.is_valid:
                            projected = shapely.make_valid(projected)
                        window = native_window(projected, transform,
                                               ds.width, ds.height)
                        prepared.append({"cell": cell, "geometry": projected,
                                         "window": window})
                    windows = [item["window"] for item in prepared
                               if item["window"] is not None]
                    if windows:
                        warm = (min(w[0] for w in windows), min(w[1] for w in windows),
                                max(w[2] for w in windows), max(w[3] for w in windows))
                        raster_window = Window(warm[1], warm[0],
                                               warm[3] - warm[1], warm[2] - warm[0])
                        ds.read(1, window=raster_window)
                        ds.read_masks(1, window=raster_window)
                    else:
                        warm = None
                    emit({"type": "warm", "group": group["name"],
                          "asset": asset["id"], "window": warm,
                          "protocol": "union of native windows, one read of band "
                                      "and GDAL mask after opening the COG; outside "
                                      "all timers"})

                    valid_prepared = []
                    for item in prepared:
                        try:
                            # One untimed call per arm, alternating which arm
                            # goes first per cell, so both see the same warm
                            # blocks and neither gets a per-polygon cache.
                            if len(valid_prepared) % 2 == 0:
                                pmetrics, pms, _ = project_measure(
                                    ds, transform, item["geometry"])
                                emetrics, ems, _ = exact_measure(
                                    ds, source, srs_wkt, item["geometry"], strategy)
                            else:
                                emetrics, ems, _ = exact_measure(
                                    ds, source, srs_wkt, item["geometry"], strategy)
                                pmetrics, pms, _ = project_measure(
                                    ds, transform, item["geometry"])
                            emit({"type": "warm_cell", "group": group["name"],
                                  "asset": asset["id"], "cell": item["cell"],
                                  "project_touched": pmetrics["touched"],
                                  "exact_touched": emetrics["touched"],
                                  "project_ms": pms, "exact_ms": ems})
                            if pmetrics["touched"] <= 0 or emetrics["touched"] <= 0:
                                emit({"type": "error", "group": group["name"],
                                      "asset": asset["id"], "cell": item["cell"],
                                      "message": "frozen performance cell became empty"})
                                errors += 1
                                continue
                            item["first_project"] = pmetrics
                            item["first_exact"] = emetrics
                            valid_prepared.append(item)
                        except Exception:
                            emit({"type": "error", "group": group["name"],
                                  "asset": asset["id"], "cell": item["cell"],
                                  "arm": "warm", "message": traceback.format_exc()})
                            errors += 1
                    if not valid_prepared:
                        continue

                    group_pairs = []
                    for item in valid_prepared:
                        cell = item["cell"]
                        for repeat in range(rounds):
                            order = ("project", "exactextract") if repeat % 2 == 0 \
                                else ("exactextract", "project")
                            records = {}
                            for arm in order:
                                try:
                                    if arm == "project":
                                        metrics, elapsed, _ = project_measure(
                                            ds, transform, item["geometry"])
                                    else:
                                        metrics, elapsed, _ = exact_measure(
                                            ds, source, srs_wkt, item["geometry"], strategy)
                                    records[arm] = {"metrics": metrics,
                                                    "ms": elapsed}
                                except Exception:
                                    emit({"type": "error", "group": group["name"],
                                          "asset": asset["id"], "cell": cell,
                                          "arm": arm, "repeat": repeat,
                                          "message": traceback.format_exc()})
                                    errors += 1
                            if len(records) != 2:
                                continue
                            project = records["project"]["metrics"]
                            exact = records["exactextract"]["metrics"]
                            compare = compare_metrics(project, exact)
                            ratio = (records["project"]["ms"] / records["exactextract"]["ms"]
                                     if records["exactextract"]["ms"] > 0 else None)
                            row = {
                                "type": "pair",
                                "group": group["name"],
                                "trait": group["trait"],
                                "asset": asset["id"],
                                "cell": cell,
                                "round": repeat,
                                "order": list(order),
                                "project": {"metrics": project,
                                            "ms": records["project"]["ms"]},
                                "exactextract": {"metrics": exact,
                                                 "ms": records["exactextract"]["ms"]},
                                "paired_ratio_project_over_exact": ratio,
                                "compare": compare,
                                "correctness_checked_after_timing": True,
                            }
                            emit(row)
                            group_pairs.append(row)
                            pairs += 1
                            if repeat == 0:
                                item["first_project"] = project
                                item["first_exact"] = exact

                    if oracle_limit > 0 and group_pairs:
                        for item in valid_prepared[:oracle_limit]:
                            try:
                                oracle = oracle_measure(
                                    ds, transform, item["geometry"], item["window"])
                                if oracle is None:
                                    continue
                                sparse = build_weights(
                                    item["geometry"], transform, item["window"])
                                values = ds.read(1, window=Window(
                                    item["window"][1], item["window"][0],
                                    item["window"][3] - item["window"][1],
                                    item["window"][2] - item["window"][0]))
                                mask = ds.read_masks(1, window=Window(
                                    item["window"][1], item["window"][0],
                                    item["window"][3] - item["window"][1],
                                    item["window"][2] - item["window"][0]))
                                valid = (mask != 0) & np.isfinite(values)
                                project_weights, _ = metrics_from_project(
                                    values, valid, sparse, item["window"])
                                if np.any(valid):
                                    project_weight_diff = float(np.max(np.abs(
                                        project_weights[valid]
                                        - oracle["weights"][valid])))
                                else:
                                    project_weight_diff = 0.0
                                pixel_mapping = exact_pixel_check(
                                    ds, source, srs_wkt, item["geometry"],
                                    strategy, oracle)
                                project_ok = (
                                    int(item["first_project"]["touched"])
                                    == int(oracle["metrics"]["touched"])
                                    and close(item["first_project"]["coverage_sum"],
                                              oracle["metrics"]["coverage_sum"])
                                    and close(item["first_project"]["weighted_sum"],
                                              oracle["metrics"]["weighted_sum"])
                                    and close(item["first_project"]["mean"],
                                              oracle["metrics"]["mean"])
                                    and project_weight_diff <= TOLERANCE["abs"]
                                )
                                exact_ok = (
                                    int(item["first_exact"]["touched"])
                                    == int(oracle["metrics"]["touched"])
                                    and close(item["first_exact"]["coverage_sum"],
                                              oracle["metrics"]["coverage_sum"])
                                    and close(item["first_exact"]["weighted_sum"],
                                              oracle["metrics"]["weighted_sum"])
                                    and close(item["first_exact"]["mean"],
                                              oracle["metrics"]["mean"])
                                    and pixel_mapping["mapping_matched"]
                                )
                                oracle_rows += 1
                                emit({
                                    "type": "oracle",
                                    "group": group["name"],
                                    "trait": group["trait"],
                                    "asset": asset["id"],
                                    "cell": item["cell"],
                                    "project": item["first_project"],
                                    "exactextract": item["first_exact"],
                                    "oracle": oracle["metrics"],
                                    "project_oracle_weight_max_abs_diff":
                                        project_weight_diff,
                                    "exact_mapping": pixel_mapping,
                                    "project_matched": bool(project_ok),
                                    "exactextract_matched": bool(exact_ok),
                                    "matched": bool(project_ok and exact_ok),
                                })
                            except Exception:
                                emit({"type": "error", "group": group["name"],
                                      "asset": asset["id"], "cell": item["cell"],
                                      "arm": "oracle",
                                      "message": traceback.format_exc()})
                                errors += 1
        except Exception:
            emit({"type": "error", "group": group["name"],
                  "asset": asset["id"], "message": traceback.format_exc()})
            errors += 1

    for entry in correctness_groups:
        asset = entry["asset"]
        path, failed = verify_asset(asset)
        if failed:
            errors += failed
            continue
        try:
            with rasterio.Env(GDAL_CACHEMAX=64 * 2**20, GDAL_NUM_THREADS="1"):
                with rasterio.open(path) as ds:
                    transform = tuple(ds.transform)[:6]
                    source = FiniteRasterioRasterSource(ds, 1, name=asset["id"])
                    srs_wkt = ds.crs.wkt
                    for cell in entry["cells"]:
                        try:
                            projected = project_geometry(cell_polygon(cell),
                                                         "EPSG:4326", str(ds.crs))
                            if not projected.is_valid:
                                projected = shapely.make_valid(projected)
                            pmetrics, pms, _ = project_measure(
                                ds, transform, projected)
                            emetrics, ems, _ = exact_measure(
                                ds, source, srs_wkt, projected, strategy)
                            compare = compare_metrics(pmetrics, emetrics)
                            expected_zero = (
                                pmetrics["touched"] == 0
                                and emetrics["touched"] == 0
                                and close(pmetrics["coverage_sum"], 0.0)
                                and close(emetrics["coverage_sum"], 0.0)
                                and close(pmetrics["weighted_sum"], 0.0)
                                and close(emetrics["weighted_sum"], 0.0)
                                and pmetrics["mean"] is None
                                and emetrics["mean"] is None
                            )
                            matched = bool(compare["matched"] and expected_zero)
                            correctness_rows += 1
                            emit({
                                "type": "correctness",
                                "cohort": entry["cohort"],
                                "class": entry["class"],
                                "asset": asset["id"],
                                "cell": cell,
                                "project": pmetrics,
                                "exactextract": emetrics,
                                "project_ms": pms,
                                "exact_ms": ems,
                                "compare": compare,
                                "expected_zero": bool(expected_zero),
                                "matched": matched,
                                "timed": False,
                            })
                        except Exception:
                            emit({"type": "error", "cohort": entry["cohort"],
                                  "asset": asset["id"], "cell": cell,
                                  "arm": "correctness_only",
                                  "message": traceback.format_exc()})
                            errors += 1
        except Exception:
            emit({"type": "error", "cohort": entry["cohort"],
                  "asset": asset["id"], "message": traceback.format_exc()})
            errors += 1

    emit({"type": "done", "pairs": pairs, "oracle": oracle_rows,
          "correctness": correctness_rows, "errors": errors})
    return 1 if errors else 0


# --------------------------------------------------------------------------- #
# coordinator
# --------------------------------------------------------------------------- #
def summarize_node(node, rows, returncode, expected_pairs):
    pairs = [row for row in rows if row.get("type") == "pair"]
    oracle_rows = [row for row in rows if row.get("type") == "oracle"]
    correctness = [row for row in rows if row.get("type") == "correctness"]
    errors = [row for row in rows if row.get("type") in ("error", "parse_error")]
    meta = next((row for row in rows if row.get("type") == "meta"), {})
    assets = [row for row in rows if row.get("type") == "asset"]
    warm = [row for row in rows if row.get("type") == "warm"]
    matched = sum(bool(row.get("compare", {}).get("matched")) for row in pairs)

    groups = []
    seen = []
    for row in pairs:
        if row["group"] not in seen:
            seen.append(row["group"])
    for name in seen:
        group_rows = [row for row in pairs if row["group"] == name]
        good = [row for row in group_rows if row.get("compare", {}).get("matched")]
        cells = sorted({row["cell"] for row in group_rows})
        cell_summaries = []
        per_cell_ratios = []
        for cell in cells:
            cell_rows = [row for row in good if row["cell"] == cell]
            if not cell_rows:
                cell_summaries.append({"cell": cell, "matched_rounds": 0})
                continue
            project_ms = [row["project"]["ms"] for row in cell_rows]
            exact_ms = [row["exactextract"]["ms"] for row in cell_rows]
            ratios = [row["paired_ratio_project_over_exact"] for row in cell_rows
                      if row["paired_ratio_project_over_exact"] is not None]
            per_cell_ratios.extend(ratios)
            cell_summaries.append({
                "cell": cell,
                "matched_rounds": len(cell_rows),
                "project_ms_median": median(project_ms),
                "project_ms_range": range_pair(project_ms),
                "exact_ms_median": median(exact_ms),
                "exact_ms_range": range_pair(exact_ms),
                "paired_ratio_median": median(ratios),
                "paired_ratio_range": range_pair(ratios),
            })
        group_round_ratios = []
        group_round_project = []
        group_round_exact = []
        for repeat in sorted({row["round"] for row in good}):
            round_rows = [row for row in good if row["round"] == repeat]
            if len({row["cell"] for row in round_rows}) != len(cells):
                continue
            project_sum = sum(row["project"]["ms"] for row in round_rows)
            exact_sum = sum(row["exactextract"]["ms"] for row in round_rows)
            group_round_project.append(project_sum)
            group_round_exact.append(exact_sum)
            if exact_sum > 0:
                group_round_ratios.append(project_sum / exact_sum)
        group_oracle = [row for row in oracle_rows if row.get("group") == name]
        group_correct = []  # correctness cohort is separate from performance
        groups.append({
            "group": name,
            "trait": group_rows[0].get("trait"),
            "asset": group_rows[0].get("asset"),
            "cells": len(cells),
            "rounds": len({row["round"] for row in group_rows}),
            "pairs": len(group_rows),
            "matched": len(good),
            "observed_rounds_per_cell": {
                cell: len({row["round"] for row in group_rows if row["cell"] == cell})
                for cell in cells
            },
            "observed_order_counts": {
                "project_first": sum(1 for row in good
                                     if row["order"][0] == "project"),
                "exactextract_first": sum(1 for row in good
                                          if row["order"][0] == "exactextract"),
            },
            "cell_summaries": cell_summaries,
            "group_round_project_ms_median": median(group_round_project),
            "group_round_project_ms_range": range_pair(group_round_project),
            "group_round_exact_ms_median": median(group_round_exact),
            "group_round_exact_ms_range": range_pair(group_round_exact),
            "paired_ratio_median": median(group_round_ratios),
            "paired_ratio_range": range_pair(group_round_ratios),
            "paired_rounds": len(group_round_ratios),
            "per_cell_paired_ratio_median": median(per_cell_ratios),
            "oracle_cells": len(group_oracle),
            "oracle_matched": sum(bool(row.get("matched")) for row in group_oracle),
        })

    correctness_summary = []
    for cohort in sorted({row["cohort"] for row in correctness}):
        cohort_rows = [row for row in correctness if row["cohort"] == cohort]
        correctness_summary.append({
            "cohort": cohort,
            "class": cohort_rows[0]["class"] if cohort_rows else None,
            "cells": len(cohort_rows),
            "matched": sum(bool(row.get("matched")) for row in cohort_rows),
            "rows": cohort_rows,
        })

    done = next((row for row in rows if row.get("type") == "done"), {})
    return {
        "node": node["name"],
        "host": node["host"],
        "python": node["python"],
        "returncode": returncode,
        "expected_pairs": expected_pairs,
        "pairs": len(pairs),
        "matched": matched,
        "mismatched": len(pairs) - matched,
        "oracle": len(oracle_rows),
        "oracle_matched": sum(bool(row.get("matched")) for row in oracle_rows),
        "correctness": len(correctness),
        "correctness_matched": sum(bool(row.get("matched")) for row in correctness),
        "errors": len(errors),
        "error_rows": errors[:10],
        "meta": meta,
        "assets": assets,
        "warm": warm,
        "groups": groups,
        "correctness_cohorts": correctness_summary,
        "done": done,
        "complete": (returncode == 0 and len(pairs) == expected_pairs
                     and not errors),
        "timing_comparable": (returncode == 0 and len(pairs) == expected_pairs
                              and matched == len(pairs) and oracle_rows
                              and all(row.get("matched") for row in oracle_rows)
                              and len(correctness) > 0
                              and all(row.get("matched") for row in correctness)
                              and not errors),
    }


def dispatch(node, source, site, strategy, out_dir, user):
    job = {
        "groups": node["groups"],
        "correctness_only": node.get("correctness_only", []),
        "rounds": node["rounds"],
        "oracle_limit": node.get("oracle_limit", 1),
        "strategy": strategy,
        "versions": node["versions"],
        "source_sha256": node["source_sha256"],
    }
    remote = shlex.join([
        *remote_env(site),
        node["python"],
        "-B",
        "-c",
        source,
        "worker",
        "--exactextract-site",
        site,
        "--strategy",
        strategy,
    ])
    command = ["ssh", *SSH_OPTIONS, ssh_host(node, user), remote]
    raw_path = out_dir / f"{node['name']}.jsonl"
    error_path = out_dir / f"{node['name']}.stderr.log"
    counts = Counter()
    with raw_path.open("x", encoding="utf-8") as raw, \
            error_path.open("x", encoding="utf-8") as errors:
        with subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=errors,
            text=True,
        ) as process:
            try:
                process.stdin.write(json.dumps(job))
            except BrokenPipeError:
                pass
            finally:
                try:
                    process.stdin.close()
                except BrokenPipeError:
                    pass
            for line in process.stdout:
                parsed = None
                try:
                    parsed = json.loads(line)
                except json.JSONDecodeError:
                    pass
                if parsed and parsed.get("type") == "pair":
                    counts["pair"] += 1
                    status = "OK" if parsed.get("compare", {}).get("matched") else "MISMATCH"
                    print(node["name"], parsed["group"], parsed["cell"],
                          parsed["round"], status, flush=True)
                elif parsed:
                    counts[parsed.get("type", "unknown")] += 1
                raw.write(line)
                raw.flush()
            code = process.wait()

    rows = parse_rows(raw_path.read_text(encoding="utf-8").splitlines())
    expected = sum(len(group["cells"]) * node["rounds"]
                   for group in node["groups"])
    summary = summarize_node(node, rows, code, expected)
    if counts["pair"] != summary["pairs"]:
        summary["print_count"] = counts["pair"]
    return summary


def run(args) -> int:
    manifest_path = args.manifest.resolve()
    raw_manifest = manifest_path.read_bytes()
    manifest = json.loads(raw_manifest)
    out_dir = args.out.resolve()
    if out_dir.exists():
        raise SystemExit(f"Output directory already exists: {out_dir}")
    out_dir.mkdir(parents=True)

    source_path = Path(__file__).resolve()
    source = source_path.read_text(encoding="utf-8")
    source_sha = hashlib.sha256(source.encode()).hexdigest()
    frozen_source = manifest.get("script_sha256")
    if frozen_source != source_sha:
        raise SystemExit(f"Frozen script hash mismatch: manifest {frozen_source} "
                         f"!= current {source_sha}")

    rounds = int(manifest["timing_protocol"]["rounds"])
    strategy = manifest["timing_protocol"]["strategy"]
    nodes = []
    for node in manifest["nodes"]:
        item = dict(node)
        item["rounds"] = rounds
        item["source_sha256"] = source_sha
        nodes.append(item)

    started = time.perf_counter()
    with ThreadPoolExecutor(max_workers=len(nodes)) as pool:
        tasks = [
            pool.submit(dispatch, node, source, args.exactextract_site,
                        strategy, out_dir, args.user)
            for node in nodes
        ]
        workers = [task.result() for task in tasks]

    summary = {
        "experiment": "E32",
        "observed_at": datetime.now(timezone.utc).isoformat(),
        "manifest": str(manifest_path),
        "manifest_sha256": hashlib.sha256(raw_manifest).hexdigest(),
        "source": str(source_path),
        "source_sha256": source_sha,
        "prescan": manifest.get("prescan"),
        "versions": manifest.get("versions"),
        "thresholds": manifest.get("thresholds"),
        "timing_protocol": manifest.get("timing_protocol"),
        "exclusions": manifest.get("exclusions"),
        "workers": workers,
        "coordinator_ms": (time.perf_counter() - started) * 1000,
        "complete": all(worker["complete"] for worker in workers),
        "matched": all(worker["matched"] == worker["pairs"] for worker in workers),
        "oracle_matched": all(worker["oracle"] > 0
                              and worker["oracle_matched"] == worker["oracle"]
                              for worker in workers),
        "correctness_matched": all(worker["correctness"] > 0
                                   and worker["correctness_matched"] == worker["correctness"]
                                   for worker in workers),
        "timing_comparable": all(worker["timing_comparable"] for worker in workers),
    }
    summary["replay"] = shlex.join([
        sys.executable, str(source_path), "run",
        "--manifest", str(manifest_path),
        "--out", str(out_dir),
        "--exactextract-site", args.exactextract_site,
    ])
    summary_path = out_dir / "summary.json"
    with summary_path.open("x", encoding="utf-8") as output:
        json.dump(summary, output, indent=2)
    print(json.dumps({
        "type": "summary",
        "out": str(out_dir),
        "complete": summary["complete"],
        "matched": summary["matched"],
        "oracle_matched": summary["oracle_matched"],
        "correctness_matched": summary["correctness_matched"],
        "timing_comparable": summary["timing_comparable"],
        "workers": [
            {"node": worker["node"], "pairs": worker["pairs"],
             "matched": worker["matched"], "oracle": worker["oracle"],
             "oracle_matched": worker["oracle_matched"],
             "correctness": worker["correctness"],
             "correctness_matched": worker["correctness_matched"],
             "errors": worker["errors"], "returncode": worker["returncode"]}
            for worker in workers
        ],
    }), flush=True)
    if not (summary["complete"] and summary["matched"]
            and summary["oracle_matched"] and summary["correctness_matched"]
            and summary["timing_comparable"]):
        return 1
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    subparsers = parser.add_subparsers(dest="command", required=True)

    run_parser = subparsers.add_parser("run", help="run the frozen paired experiment")
    run_parser.add_argument("--manifest", type=Path, required=True)
    run_parser.add_argument("--out", type=Path, required=True)
    run_parser.add_argument("--exactextract-site", default=DEFAULT_SITE)
    run_parser.add_argument("--user", default="liyajun")
    run_parser.set_defaults(func=run)

    worker_parser = subparsers.add_parser("worker", help="internal worker entry point")
    worker_parser.add_argument("--exactextract-site", default=DEFAULT_SITE)
    worker_parser.add_argument("--strategy", default="feature-sequential")
    worker_parser.set_defaults(func=worker_main)
    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
