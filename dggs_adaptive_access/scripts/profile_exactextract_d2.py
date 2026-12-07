"""E27: compare exactextract with the project's fractional-pixel statistics.

The same projected H3 geometry is evaluated on the real D2 COGs already stored
on the two worker nodes.  The project path uses ``sandcube.geo.build_weights``
plus the existing GDAL-mask/finite-value reduction; the library path uses the
public exactextract 0.3.0 Python API with the same raster handle and the same
geometry.  A deliberately slow, independent per-pixel overlap oracle is run on
a small sample.  Timings are reported by phase and are only comparable when
all three paths return the same count, coverage weight and weighted sums.

Run the coordinator from .16 after staging the pinned wheel on the workers:

    python dggs_adaptive_access/scripts/profile_exactextract_d2.py stage
    python dggs_adaptive_access/scripts/profile_exactextract_d2.py run \
        --manifest dggs_adaptive_access/manifests/v15/cube_execution_d2_initial.json \
        --out /tmp/e27_exactextract/measure_YYYYMMDD --repeats 3

The script is deliberately self-contained: ``run`` sends its own source to the
worker through ``ssh ... python -B -c <source> worker`` and writes the job JSON
on stdin.  Nothing is installed into a shared environment or repository.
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
DEFAULT_WHEEL_DIR = "/tmp/e27_exactextract/wheels"
DEFAULT_MIRROR = "https://pypi.tuna.tsinghua.edu.cn/simple"
SANDBOX_SRC = "/home/liyajun/projects/sandcube_worker/packages/sandcube/src"
POSTGRES_PYTHON = (
    "/home/liyajun/projects/sandcube_worker/run/postgresql-python"
)
SSH_OPTIONS = [
    "-T",
    "-o", "BatchMode=yes",
    "-o", "StrictHostKeyChecking=yes",
    "-o", "ConnectTimeout=8",
]
TOLERANCE = {"rel": 1e-6, "abs": 1e-6}
ORACLE_TOLERANCE = {"weight": 1e-6, "coverage": 1e-6}


# --------------------------------------------------------------------------- #
# small shared helpers
# --------------------------------------------------------------------------- #
def default_manifest() -> Path:
    return Path(__file__).resolve().parents[1] / "manifests/v15/cube_execution_d2_initial.json"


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


def close(a, b, *, rel=1e-6, abs_=1e-6) -> bool:
    if a is None or b is None:
        return a is None and b is None
    return math.isclose(float(a), float(b), rel_tol=rel, abs_tol=abs_)


def median(values):
    valid = [value for value in values if value is not None and math.isfinite(float(value))]
    return statistics.median(valid) if valid else None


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
    from sandcube.errors import CubeError
    from sandcube.geo import build_weights, cell_polygon, conservative_window, project_geometry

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

    def metrics_from_reduce(values, valid, weights):
        selected = valid & (weights > 1e-12)
        count = int(selected.sum())
        weight_sum = float(weights[selected].sum())
        weighted_sum = float(np.sum(weights[selected] * values[selected]))
        mean = weighted_sum / weight_sum if weight_sum > 0 else None
        return {"count": count, "weight_sum": weight_sum,
                "weighted_sum": weighted_sum, "mean": mean}

    def project_read_reduce(ds, window, sparse):
        r0, c0, r1, c1 = window
        raster_window = Window(c0, r0, c1 - c0, r1 - r0)
        started = time.perf_counter()
        values = ds.read(1, window=raster_window)
        mask = ds.read_masks(1, window=raster_window)
        valid = (mask != 0) & np.isfinite(values)
        read_ms = (time.perf_counter() - started) * 1000
        started = time.perf_counter()
        weights = np.zeros(sparse.shape, dtype=np.float64)
        weights[sparse.center] = 1.0
        weights[sparse.boundary_rows, sparse.boundary_cols] = sparse.boundary_weights
        metrics = metrics_from_reduce(values, valid, weights)
        reduce_ms = (time.perf_counter() - started) * 1000
        return metrics, read_ms, reduce_ms

    def exact_read(ds, source, feature_source, strategy):
        started = time.perf_counter()
        result = exact_extract(
            source,
            feature_source,
            ["count", "sum", "mean", "coverage"],
            strategy=strategy,
            output="geojson",
            progress=False,
        )
        call_ms = (time.perf_counter() - started) * 1000
        properties = result[0]["properties"]
        # exactextract 0.3.0 semantics: ``count`` is the sum of coverage
        # fractions over valid pixels (not a pixel count), and ``sum``/``mean``
        # are already coverage-weighted.  ``len(coverage)`` is the valid
        # touched-pixel count, matching the project's count definition.
        coverage = np.asarray(properties.get("coverage", []), dtype=np.float64)
        coverage = coverage[np.isfinite(coverage)]
        touched = int(np.count_nonzero(coverage > 1e-12))
        metrics = {
            "count": touched,
            "weight_sum": float(properties["count"]),
            "weighted_sum": float(properties["sum"]),
            "mean": float(properties["mean"]) if np.isfinite(properties["mean"]) else None,
            "coverage": coverage,
        }
        return metrics, call_ms

    def exact_pixel_check(source, feature_source, strategy, transform, window,
                          weights, values):
        result = exact_extract(
            source,
            feature_source,
            ["coverage", "center_x", "center_y", "values"],
            strategy=strategy,
            output="geojson",
            progress=False,
        )
        properties = result[0]["properties"]
        # exactextract 0.3.0 semantics: ``count`` is the sum of coverage
        # fractions over valid pixels (not a pixel count), and ``sum``/``mean``
        # are already coverage-weighted.  ``len(coverage)`` is the valid
        # touched-pixel count, matching the project's count definition.
        coverage = np.atleast_1d(np.asarray(properties.get("coverage", []),
                                             dtype=np.float64))
        center_x = np.atleast_1d(np.asarray(properties.get("center_x", []),
                                            dtype=np.float64))
        center_y = np.atleast_1d(np.asarray(properties.get("center_y", []),
                                            dtype=np.float64))
        exact_values = np.atleast_1d(np.asarray(properties.get("values", [])))
        count_equal = (len(coverage) == len(center_x) == len(center_y) == len(exact_values))
        base = {
            "coverage_count": int(len(coverage)),
            "center_count": int(len(center_x)),
            "value_count": int(len(exact_values)),
            "coverage_count_equal": bool(count_equal),
            "center_inside": False,
            "coverage_max_abs_diff": None,
            "value_mismatch_count": None,
            "mapping_matched": False,
        }
        if not count_equal:
            return base
        if len(coverage) == 0:
            return {**base, "center_inside": True, "coverage_max_abs_diff": 0.0,
                    "value_mismatch_count": 0, "mapping_matched": True}
        a, b, c, d, e, f = transform
        r0, c0 = window[0], window[1]
        cols = np.rint((center_x - c - a / 2) / a).astype(np.int64) - c0
        rows = np.rint((center_y - f - e / 2) / e).astype(np.int64) - r0
        inside = ((rows >= 0) & (rows < weights.shape[0])
                  & (cols >= 0) & (cols < weights.shape[1]))
        if not np.all(inside):
            return {**base, "center_inside": False}
        expected_weights = weights[rows, cols]
        expected_values = values[rows, cols]
        coverage_diff = float(np.max(np.abs(coverage - expected_weights)))
        value_mismatch = int(np.count_nonzero(exact_values != expected_values))
        matched = (coverage_diff <= ORACLE_TOLERANCE["coverage"]
                   and value_mismatch == 0)
        return {
            **base,
            "center_inside": True,
            "coverage_max_abs_diff": coverage_diff,
            "value_mismatch_count": value_mismatch,
            "mapping_matched": bool(matched),
        }

    def oracle_read_reduce(ds, transform, geometry, window, sparse):
        r0, c0, r1, c1 = window
        shape = (r1 - r0, c1 - c0)
        a, b, c, d, e, f = transform
        rows, cols = np.indices(shape)
        x = c + a * (cols + c0)
        y = f + e * (rows + r0)
        boxes = shapely.box(
            np.minimum(x, x + a),
            np.minimum(y, y + e),
            np.maximum(x, x + a),
            np.maximum(y, y + e),
        )
        started = time.perf_counter()
        weights = shapely.area(shapely.intersection(boxes, geometry)) / abs(a * e)
        weights = np.clip(weights, 0.0, 1.0)
        raster_window = Window(c0, r0, c1 - c0, r1 - r0)
        values = ds.read(1, window=raster_window)
        mask = ds.read_masks(1, window=raster_window)
        valid = (mask != 0) & np.isfinite(values)
        metrics = metrics_from_reduce(values, valid, weights)
        oracle_ms = (time.perf_counter() - started) * 1000

        project_weights = np.zeros(shape, dtype=np.float64)
        project_weights[sparse.center] = 1.0
        project_weights[sparse.boundary_rows, sparse.boundary_cols] = sparse.boundary_weights
        project_selected = valid & (project_weights > 1e-12)
        oracle_selected = valid & (weights > 1e-12)
        if np.any(valid):
            weight_max_abs_diff = float(np.max(np.abs(project_weights[valid] - weights[valid])))
        else:
            weight_max_abs_diff = 0.0
        return {
            "metrics": metrics,
            "oracle_ms": oracle_ms,
            "oracle_weights": weights[oracle_selected],
            "full_weights": weights,
            "full_values": values,
            "valid": valid,
            "project_count": int(project_selected.sum()),
            "oracle_count": int(oracle_selected.sum()),
            "weight_max_abs_diff": weight_max_abs_diff,
        }

    job = json.load(sys.stdin)
    cases = job["cases"]
    assets = job["assets"]
    repeats = max(1, int(job["repeats"]))
    oracle_limit = max(0, int(job.get("oracle_limit", 0)))
    strategy = job.get("strategy", "feature-sequential")

    print(json.dumps({
        "type": "meta",
        "host": socket.gethostname(),
        "pid": os.getpid(),
        "python": sys.version.split()[0],
        "exactextract": exactextract.__version__,
        "exactextract_file": exactextract.__file__,
        "rasterio": rasterio.__version__,
        "gdal": rasterio.__gdal_version__,
        "numpy": np.__version__,
        "shapely": shapely.__version__,
        "strategy": strategy,
    }), flush=True)

    errors = 0
    pairs = 0
    oracle_rows = 0
    for asset in assets:
        path = Path(asset["path"])
        if not path.exists():
            print(json.dumps({"type": "error", "asset": asset["id"],
                              "message": f"missing raster {path}"}), flush=True)
            errors += 1
            continue
        if not any(asset["period"] in case["periods"] for case in cases):
            continue
        digest = file_sha256(path)
        try:
            with rasterio.Env(GDAL_CACHEMAX=64 * 2**20, GDAL_NUM_THREADS="1"):
                with rasterio.open(path) as ds:
                    transform = tuple(ds.transform)[:6]
                    print(json.dumps({
                        "type": "asset",
                        "id": asset["id"],
                        "period": asset["period"],
                        "path": str(path),
                        "sha256": digest,
                        "bytes": path.stat().st_size,
                        "crs": str(ds.crs),
                        "transform": list(transform),
                        "shape": [ds.height, ds.width],
                        "dtype": ds.dtypes[0],
                        "scales": list(ds.scales),
                        "offsets": list(ds.offsets),
                        "nodata": ds.nodata,
                        "mask_flags": [flag.name for flag in ds.mask_flag_enums[0]],
                        "block_shapes": [list(shape) for shape in ds.block_shapes],
                    }), flush=True)
                    source = FiniteRasterioRasterSource(ds, 1, name=asset["id"])
                    srs_wkt = ds.crs.wkt

                    for case in cases:
                        if asset["period"] not in case["periods"]:
                            continue
                        first = {}
                        fallback = None
                        candidates = []
                        for cell in case["cells"]:
                            geometry_started = time.perf_counter()
                            sparse = None
                            projected = None
                            window = None
                            window_error = None
                            try:
                                ll_polygon = cell_polygon(cell)
                                projected = project_geometry(ll_polygon, "EPSG:4326", str(ds.crs))
                                if not projected.is_valid:
                                    projected = shapely.make_valid(projected)
                                try:
                                    window = conservative_window(
                                        ll_polygon, str(ds.crs), transform, ds.width, ds.height
                                    )
                                except CubeError as error:
                                    if error.code not in ("CUBE_OUTSIDE_ASSET", "CUBE_EMPTY_GEOMETRY"):
                                        raise
                                    window_error = error.code
                                else:
                                    sparse = build_weights(projected, transform, window)
                            except CubeError as error:
                                if error.code not in ("CUBE_OUTSIDE_ASSET", "CUBE_EMPTY_GEOMETRY"):
                                    raise
                                window_error = error.code
                            except Exception:
                                print(json.dumps({
                                    "type": "error", "case": case["name"],
                                    "asset": asset["id"], "cell": cell,
                                    "message": traceback.format_exc(),
                                }), flush=True)
                                errors += 1
                                continue
                            geometry_ms = (time.perf_counter() - geometry_started) * 1000

                            feature_started = time.perf_counter()
                            feature_source = JSONFeatureSource(
                                {"type": "Feature", "id": cell, "properties": {},
                                 "geometry": mapping(projected)},
                                srs_wkt=srs_wkt,
                            )
                            feature_ms = (time.perf_counter() - feature_started) * 1000

                            for repeat in range(repeats):
                                arms = ("project", "exactextract") if repeat % 2 == 0 else (
                                    "exactextract", "project")
                                records = {}
                                for arm in arms:
                                    try:
                                        if arm == "project":
                                            if sparse is None:
                                                project = {"count": 0, "weight_sum": 0.0,
                                                           "weighted_sum": 0.0, "mean": None}
                                                read_ms = reduce_ms = 0.0
                                            else:
                                                project, read_ms, reduce_ms = \
                                                    project_read_reduce(ds, window, sparse)
                                            records[arm] = {
                                                "metrics": project,
                                                "geometry_ms": geometry_ms,
                                                "read_ms": read_ms,
                                                "reduce_ms": reduce_ms,
                                                "total_ms": geometry_ms + read_ms + reduce_ms,
                                                "window": window,
                                                "window_error": window_error,
                                            }
                                        else:
                                            exact, call_ms = exact_read(
                                                ds, source, feature_source, strategy
                                            )
                                            records[arm] = {
                                                "metrics": exact,
                                                "call_ms": call_ms,
                                                "feature_ms": feature_ms,
                                                "total_ms": feature_ms + call_ms,
                                            }
                                    except Exception:
                                        print(json.dumps({
                                            "type": "error", "case": case["name"],
                                            "asset": asset["id"], "cell": cell,
                                            "arm": arm, "repeat": repeat,
                                            "message": traceback.format_exc(),
                                        }), flush=True)
                                        errors += 1
                                if len(records) != 2:
                                    continue
                                project = records["project"]["metrics"]
                                exact = records["exactextract"]["metrics"]
                                project_count = int(project["count"])
                                exact_count = int(exact["count"])
                                count_ok = project_count == exact_count
                                weight_ok = close(project["weight_sum"], exact["weight_sum"],
                                                  rel=TOLERANCE["rel"], abs_=TOLERANCE["abs"])
                                sum_ok = close(project["weighted_sum"], exact["weighted_sum"],
                                               rel=TOLERANCE["rel"], abs_=TOLERANCE["abs"])
                                mean_ok = close(project["mean"], exact["mean"],
                                                rel=TOLERANCE["rel"], abs_=1e-9)
                                matched = count_ok and weight_ok and sum_ok and mean_ok
                                pairs += 1
                                row = {
                                    "type": "pair",
                                    "case": case["name"],
                                    "asset": asset["id"],
                                    "period": asset["period"],
                                    "cell": cell,
                                    "repeat": repeat,
                                    "project": {
                                        "metrics": {key: finite(value) if key != "count" else value
                                                    for key, value in project.items()
                                                    if key != "coverage"},
                                        "geometry_ms": records["project"]["geometry_ms"],
                                        "read_ms": records["project"]["read_ms"],
                                        "reduce_ms": records["project"]["reduce_ms"],
                                        "read_plus_reduce_ms": (records["project"]["read_ms"]
                                                                + records["project"]["reduce_ms"]),
                                        "total_ms": records["project"]["total_ms"],
                                        "window": list(records["project"]["window"])
                                                  if records["project"]["window"] else None,
                                        "window_error": records["project"]["window_error"],
                                    },
                                    "exactextract": {
                                        "metrics": {key: finite(value) if key != "count" else value
                                                    for key, value in exact.items()
                                                    if key != "coverage"},
                                        "coverage_count": int(len(exact["coverage"])),
                                        "call_ms": records["exactextract"]["call_ms"],
                                        "feature_ms": records["exactextract"]["feature_ms"],
                                        "total_ms": records["exactextract"]["total_ms"],
                                    },
                                    "compare": {
                                        "count_equal": count_ok,
                                        "weight_sum_equal": weight_ok,
                                        "weighted_sum_equal": sum_ok,
                                        "mean_equal": mean_ok,
                                        "matched": matched,
                                        "count_delta": exact_count - project_count,
                                        "weight_sum_delta": finite(exact["weight_sum"]
                                                                   - project["weight_sum"]),
                                        "weighted_sum_delta": finite(exact["weighted_sum"]
                                                                      - project["weighted_sum"]),
                                    },
                                }
                                print(json.dumps(row), flush=True)
                                if repeat == 0:
                                    first[cell] = (records["project"], records["exactextract"],
                                                   projected, window, sparse)
                                    if oracle_limit:
                                        if fallback is None:
                                            fallback = (cell, projected, window, sparse, first[cell])
                                        candidate = (project_count > 0 or exact_count > 0)
                                        if candidate and len(candidates) < oracle_limit:
                                            candidates.append((cell, projected, window, sparse,
                                                               first[cell]))

                        if oracle_limit and first:
                            selected = candidates
                            if not selected and fallback is not None:
                                selected = [(fallback[0], fallback[1], fallback[2], fallback[3],
                                             fallback[4])]
                            for cell, projected, window, sparse, first_records in selected:
                                if sparse is None:
                                    continue
                                try:
                                    oracle = oracle_read_reduce(
                                        ds, transform, projected, window, sparse
                                    )
                                    project_first = first_records[0]["metrics"]
                                    exact_first = first_records[1]["metrics"]
                                    exact_coverage = exact_first["coverage"]
                                    exact_coverage = exact_coverage[exact_coverage > 1e-12]
                                    oracle_weights = oracle["oracle_weights"]
                                    if len(exact_coverage) == len(oracle_weights):
                                        coverage_max_diff = float(np.max(np.abs(
                                            np.sort(exact_coverage) - np.sort(oracle_weights)
                                        ))) if len(oracle_weights) else 0.0
                                    else:
                                        coverage_max_diff = None
                                    oracle_feature = JSONFeatureSource(
                                        {"type": "Feature", "id": cell, "properties": {},
                                         "geometry": mapping(projected)},
                                        srs_wkt=srs_wkt,
                                    )
                                    pixel_mapping = exact_pixel_check(
                                        source, oracle_feature, strategy, transform, window,
                                        oracle["full_weights"], oracle["full_values"],
                                    )
                                    if pixel_mapping["coverage_max_abs_diff"] is not None:
                                        coverage_max_diff = pixel_mapping["coverage_max_abs_diff"]
                                    oracle_count = int(oracle["metrics"]["count"])
                                    project_ok = (
                                        int(project_first["count"]) == oracle_count
                                        and close(project_first["weight_sum"],
                                                  oracle["metrics"]["weight_sum"],
                                                  rel=TOLERANCE["rel"], abs_=TOLERANCE["abs"])
                                        and close(project_first["weighted_sum"],
                                                  oracle["metrics"]["weighted_sum"],
                                                  rel=TOLERANCE["rel"], abs_=TOLERANCE["abs"])
                                        and close(project_first["mean"],
                                                  oracle["metrics"]["mean"],
                                                  rel=TOLERANCE["rel"], abs_=1e-9)
                                        and oracle["weight_max_abs_diff"] <= TOLERANCE["abs"]
                                    )
                                    exact_ok = (
                                        int(exact_first["count"]) == oracle_count
                                        and close(exact_first["weight_sum"],
                                                  oracle["metrics"]["weight_sum"],
                                                  rel=TOLERANCE["rel"], abs_=TOLERANCE["abs"])
                                        and close(exact_first["weighted_sum"],
                                                  oracle["metrics"]["weighted_sum"],
                                                  rel=TOLERANCE["rel"], abs_=TOLERANCE["abs"])
                                        and close(exact_first["mean"],
                                                  oracle["metrics"]["mean"],
                                                  rel=TOLERANCE["rel"], abs_=1e-9)
                                        and pixel_mapping["mapping_matched"]
                                        and coverage_max_diff is not None
                                        and coverage_max_diff <= ORACLE_TOLERANCE["coverage"]
                                    )
                                    oracle_rows += 1
                                    print(json.dumps({
                                        "type": "oracle",
                                        "case": case["name"],
                                        "asset": asset["id"],
                                        "cell": cell,
                                        "project": {
                                            key: finite(value) if key != "count" else value
                                            for key, value in project_first.items()
                                            if key != "coverage"
                                        },
                                        "exactextract": {
                                            key: finite(value) if key != "count" else value
                                            for key, value in exact_first.items()
                                            if key != "coverage"
                                        },
                                        "oracle": {
                                            "metrics": {
                                                key: finite(value) if key != "count" else value
                                                for key, value in oracle["metrics"].items()
                                            },
                                            "oracle_ms": oracle["oracle_ms"],
                                        },
                                        "count_equal": int(project_first["count"]) == oracle_count,
                                        "exact_coverage_count": int(len(exact_coverage)),
                                        "oracle_count": oracle_count,
                                        "project_oracle_weight_max_abs_diff":
                                            oracle["weight_max_abs_diff"],
                                        "exact_oracle_coverage_max_abs_diff":
                                            coverage_max_diff,
                                        "exact_mapping": pixel_mapping,
                                        "project_matched": project_ok,
                                        "exactextract_matched": exact_ok,
                                        "matched": project_ok and exact_ok,
                                    }), flush=True)
                                except Exception:
                                    print(json.dumps({
                                        "type": "error", "case": case["name"],
                                        "asset": asset["id"], "cell": cell, "arm": "oracle",
                                        "message": traceback.format_exc(),
                                    }), flush=True)
                                    errors += 1
        except Exception:
            print(json.dumps({"type": "error", "asset": asset["id"],
                              "message": traceback.format_exc()}), flush=True)
            errors += 1

    print(json.dumps({"type": "done", "pairs": pairs, "oracle": oracle_rows,
                      "errors": errors}), flush=True)
    return 1 if errors else 0


# --------------------------------------------------------------------------- #
# coordinator helpers
# --------------------------------------------------------------------------- #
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


def summarize_node(node, rows, returncode, expected):
    pairs = [row for row in rows if row.get("type") == "pair"]
    oracle_rows = [row for row in rows if row.get("type") == "oracle"]
    errors = [row for row in rows if row.get("type") in ("error", "parse_error")]
    matched = sum(bool(row.get("compare", {}).get("matched")) for row in pairs)
    oracle_matched = sum(bool(row.get("matched")) for row in oracle_rows)
    meta = next((row for row in rows if row.get("type") == "meta"), {})
    assets = [row for row in rows if row.get("type") == "asset"]
    done = next((row for row in rows if row.get("type") == "done"), {})

    medians = []
    for case in sorted({row["case"] for row in pairs}):
        case_pairs = [row for row in pairs if row["case"] == case]
        valid = [row for row in case_pairs if row.get("compare", {}).get("matched")]
        medians.append({
            "case": case,
            "pairs": len(case_pairs),
            "matched": len(valid),
            "project.geometry_ms": median(row["project"]["geometry_ms"] for row in valid),
            "project.read_ms": median(row["project"]["read_ms"] for row in valid),
            "project.reduce_ms": median(row["project"]["reduce_ms"] for row in valid),
            "project.read_plus_reduce_ms": median(
                row["project"]["read_plus_reduce_ms"] for row in valid),
            "project.total_ms": median(row["project"]["total_ms"] for row in valid),
            "exactextract.call_ms": median(row["exactextract"]["call_ms"] for row in valid),
            "exactextract.feature_ms": median(row["exactextract"]["feature_ms"] for row in valid),
            "exactextract.total_ms": median(row["exactextract"]["total_ms"] for row in valid),
        })

    return {
        "node": node["name"],
        "host": node["host"],
        "python": node["python"],
        "returncode": returncode,
        "expected_pairs": expected,
        "pairs": len(pairs),
        "matched": matched,
        "mismatched": len(pairs) - matched,
        "oracle": len(oracle_rows),
        "oracle_matched": oracle_matched,
        "errors": len(errors),
        "complete": returncode == 0 and len(pairs) == expected and not errors,
        "timing_comparable": (returncode == 0
                              and len(pairs) == expected
                              and matched == len(pairs)
                              and len(oracle_rows) > 0
                              and oracle_matched == len(oracle_rows)
                              and not errors),
        "meta": meta,
        "assets": assets,
        "medians": medians,
        "done": done,
        "error_rows": errors[:5],
        "oracle_rows": oracle_rows,
    }


def dispatch(node, manifest, cases, repeats, oracle_limit, source, site, strategy,
             out_dir, user):
    job = {
        "assets": node["assets"],
        "cases": cases,
        "repeats": repeats,
        "oracle_limit": oracle_limit,
        "strategy": strategy,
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
                    print(node["name"], parsed["case"], parsed["cell"], parsed["repeat"],
                          status, flush=True)
                elif parsed:
                    counts[parsed.get("type", "unknown")] += 1
                raw.write(line)
                raw.flush()
            code = process.wait()

    rows = parse_rows(raw_path.read_text(encoding="utf-8").splitlines())
    assets_per_period = Counter(asset["period"] for asset in node["assets"])
    expected = sum(
        len(case["cells"]) * repeats * assets_per_period[period]
        for case in cases
        for period in case["periods"]
    )
    summary = summarize_node(node, rows, code, expected)
    if counts["pair"] != summary["pairs"]:
        summary["print_count"] = counts["pair"]
    return summary


# --------------------------------------------------------------------------- #
# stage
# --------------------------------------------------------------------------- #
def ensure_wheel(path: Path, mirror: str) -> Path:
    if path.exists():
        if path.name == EXACTEXTRACT_WHEEL:
            actual = file_sha256(path)
            if actual != EXACTEXTRACT_WHEEL_SHA256:
                raise SystemExit(f"Wheel SHA-256 mismatch for {path}: {actual}")
        return path
    path.parent.mkdir(parents=True, exist_ok=True)
    command = [
        sys.executable, "-m", "pip", "download", "--no-deps",
        "--dest", str(path.parent), "-i", mirror,
        f"exactextract=={EXACTEXTRACT_VERSION}",
    ]
    subprocess.run(command, check=True)
    candidates = sorted(path.parent.glob(f"exactextract-{EXACTEXTRACT_VERSION}-*.whl"))
    if not candidates:
        raise SystemExit(f"No exactextract {EXACTEXTRACT_VERSION} wheel downloaded")
    wheel = candidates[0]
    if wheel.name == EXACTEXTRACT_WHEEL:
        actual = file_sha256(wheel)
        if actual != EXACTEXTRACT_WHEEL_SHA256:
            raise SystemExit(f"Wheel SHA-256 mismatch for {wheel}: {actual}")
    return wheel


def stage(args) -> int:
    manifest_path = (args.manifest or default_manifest()).resolve()
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    wheel = ensure_wheel(args.wheel.resolve(), args.mirror)
    wheel_sha = file_sha256(wheel)
    print(json.dumps({"type": "wheel", "path": str(wheel), "sha256": wheel_sha,
                      "version": EXACTEXTRACT_VERSION}), flush=True)
    site = args.site
    remote_root = posixpath.dirname(site)
    remote_wheel = posixpath.join(remote_root, "wheels",
                                  f"exactextract-{EXACTEXTRACT_VERSION}.whl")
    results = []
    for node in manifest["nodes"]:
        host = ssh_host(node, args.user)
        mkdir = ["ssh", *SSH_OPTIONS, host,
                 f"mkdir -p {shlex.quote(posixpath.dirname(remote_wheel))}"]
        subprocess.run(mkdir, check=True)
        scp = ["scp", "-q", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
               "-o", "ConnectTimeout=8", str(wheel), f"{host}:{remote_wheel}"]
        subprocess.run(scp, check=True)
        extract = (
            f"set -e; rm -rf {shlex.quote(site)}; mkdir -p {shlex.quote(site)}; "
            f"python3 -m zipfile -e {shlex.quote(remote_wheel)} {shlex.quote(site)}"
        )
        subprocess.run(["ssh", *SSH_OPTIONS, host, extract], check=True)
        verify_command = "import exactextract; print(exactextract.__version__)"
        remote_verify = shlex.join([
            "env", "PYTHONDONTWRITEBYTECODE=1",
            f"PYTHONPATH={site}",
            node["python"], "-c", verify_command,
        ])
        completed = subprocess.run(
            ["ssh", *SSH_OPTIONS, host, remote_verify],
            check=True, text=True, capture_output=True,
        )
        version = completed.stdout.strip()
        if version != EXACTEXTRACT_VERSION:
            raise SystemExit(f"{node['name']}: exactextract {version} != "
                             f"{EXACTEXTRACT_VERSION}")
        result = {"node": node["name"], "host": node["host"], "site": site,
                  "wheel": remote_wheel, "exactextract": version}
        results.append(result)
        print(json.dumps({"type": "staged", **result}), flush=True)
    print(json.dumps({"type": "staging", "wheel_sha256": wheel_sha,
                      "nodes": results}), flush=True)
    return 0


# --------------------------------------------------------------------------- #
# run
# --------------------------------------------------------------------------- #
def run(args) -> int:
    manifest_path = (args.manifest or default_manifest()).resolve()
    raw = manifest_path.read_bytes()
    manifest = json.loads(raw)
    out_dir = args.out.resolve()
    if out_dir.exists():
        raise SystemExit(f"Output directory already exists: {out_dir}")
    out_dir.mkdir(parents=True)

    wanted = [name.strip() for name in args.cases.split(",") if name.strip()]
    available = {case["name"]: case for case in manifest["cases"]}
    missing = [name for name in wanted if name not in available]
    if missing:
        raise SystemExit(f"Unknown cases: {missing}; available={sorted(available)}")
    cases = []
    for name in wanted:
        case = dict(available[name])
        if args.cells_per_case > 0:
            case["cells"] = case["cells"][:args.cells_per_case]
        cases.append(case)

    source_path = Path(__file__).resolve()
    source = source_path.read_text(encoding="utf-8")
    summary = {
        "observed_at": datetime.now(timezone.utc).isoformat(),
        "manifest": str(manifest_path),
        "manifest_sha256": hashlib.sha256(raw).hexdigest(),
        "source": str(source_path),
        "source_sha256": hashlib.sha256(source.encode()).hexdigest(),
        "exactextract": {
            "version": EXACTEXTRACT_VERSION,
            "wheel": EXACTEXTRACT_WHEEL,
            "wheel_sha256": EXACTEXTRACT_WHEEL_SHA256,
            "site": args.exactextract_site,
            "strategy": args.strategy,
        },
        "cases": cases,
        "repeats": args.repeats,
        "oracle_limit": args.oracle_limit,
        "timing_boundaries": {
            "project.geometry_ms": "cell_polygon + project_geometry + conservative_window + build_weights; built once per cell",
            "project.read_ms": "rasterio band and GDAL mask read for the conservative window",
            "project.reduce_ms": "expand sparse weights and apply GDAL-mask/finite-value reduction",
            "project.read_plus_reduce_ms": "read_ms + reduce_ms, excluding the once-per-cell geometry build",
            "project.total_ms": "geometry_ms + read_ms + reduce_ms; project geometry is built once per cell and reused across repeats",
            "exactextract.call_ms": "complete public exact_extract call, including its own geometry coverage, raster read and reduction on every repeat",
            "exactextract.feature_ms": "JSONFeatureSource construction from the same projected geometry",
            "exactextract.total_ms": "feature_ms + call_ms",
            "note": "Report timings only when timing_comparable is true; count, weight sum, weighted sum and mean all match the oracle and each other.",
            "cache_note": "Both arms share the same open raster handle and GDAL cache; arm order alternates by repeat and neither OS nor GDAL caches are flushed.",
        },
        "workers": [],
    }
    started = time.perf_counter()
    with ThreadPoolExecutor(max_workers=2) as pool:
        tasks = [
            pool.submit(
                dispatch, node, manifest, cases, args.repeats, args.oracle_limit,
                source, args.exactextract_site, args.strategy, out_dir, args.user,
            )
            for node in manifest["nodes"]
        ]
        workers = [task.result() for task in tasks]
    summary["workers"] = workers
    summary["coordinator_ms"] = (time.perf_counter() - started) * 1000
    summary["complete"] = all(worker["complete"] for worker in workers)
    summary["matched"] = all(worker["matched"] == worker["pairs"] for worker in workers)
    summary["oracle_matched"] = all(worker["oracle"] > 0
                                    and worker["oracle_matched"] == worker["oracle"]
                                    for worker in workers)
    summary["timing_comparable"] = all(worker["timing_comparable"] for worker in workers)
    summary["replay"] = shlex.join([
        sys.executable, str(source_path), "run",
        "--manifest", str(manifest_path),
        "--out", str(out_dir),
        "--repeats", str(args.repeats),
        "--cases", ",".join(wanted),
        "--cells-per-case", str(args.cells_per_case),
        "--oracle-limit", str(args.oracle_limit),
        "--exactextract-site", args.exactextract_site,
        "--strategy", args.strategy,
    ])
    with (out_dir / "summary.json").open("x", encoding="utf-8") as output:
        json.dump(summary, output, indent=2)
    print(json.dumps({
        "type": "summary",
        "out": str(out_dir),
        "complete": summary["complete"],
        "matched": summary["matched"],
        "oracle_matched": summary["oracle_matched"],
        "timing_comparable": summary["timing_comparable"],
        "workers": [
            {"node": worker["node"], "pairs": worker["pairs"],
             "matched": worker["matched"], "oracle": worker["oracle"],
             "oracle_matched": worker["oracle_matched"],
             "errors": worker["errors"], "returncode": worker["returncode"]}
            for worker in workers
        ],
    }), flush=True)
    if not (summary["complete"] and summary["matched"]
            and summary["oracle_matched"] and summary["timing_comparable"]):
        return 1
    return 0


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    subparsers = parser.add_subparsers(dest="command", required=True)

    stage_parser = subparsers.add_parser("stage", help="stage the pinned wheel on workers")
    stage_parser.add_argument("--manifest", type=Path)
    stage_parser.add_argument("--wheel", type=Path,
                              default=Path(DEFAULT_WHEEL_DIR) / EXACTEXTRACT_WHEEL)
    stage_parser.add_argument("--site", default=DEFAULT_SITE)
    stage_parser.add_argument("--mirror", default=DEFAULT_MIRROR)
    stage_parser.add_argument("--user", default="liyajun")
    stage_parser.set_defaults(func=stage)

    run_parser = subparsers.add_parser("run", help="run the paired experiment")
    run_parser.add_argument("--manifest", type=Path)
    run_parser.add_argument("--out", type=Path, required=True)
    run_parser.add_argument("--repeats", type=int, default=3)
    run_parser.add_argument("--cases", default="sparse,dense")
    run_parser.add_argument("--cells-per-case", type=int, default=0)
    run_parser.add_argument("--oracle-limit", type=int, default=3)
    run_parser.add_argument("--exactextract-site", default=DEFAULT_SITE)
    run_parser.add_argument("--strategy", default="feature-sequential")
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
    if args.command == "run":
        if args.repeats < 1:
            parser.error("--repeats must be positive")
        if args.oracle_limit < 0:
            parser.error("--oracle-limit must be non-negative")
        if args.cells_per_case < 0:
            parser.error("--cells-per-case must be non-negative")
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
