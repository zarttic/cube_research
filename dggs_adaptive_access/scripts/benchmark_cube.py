#!/usr/bin/env python3
"""Benchmark persistent cube construction and incremental updates.

The benchmark compares a cold base build, an append-only update and a full
rebuild for both storage modes (``flat`` and ``shared``) on one frozen asset
manifest.  It never rewrites or resamples a source COG: every arm must return
the same native windows, arrays and masks for the probe cells, and an
independent raster oracle checks those facts directly.

The recorded evidence deliberately omits source URIs and absolute data paths;
SQLite catalog rows still need them to open the immutable COGs.

Example
-------
    PYTHONPATH=src .venv/bin/python scripts/benchmark_cube.py \
        --manifest manifests/frozen_cube.json --out results/cube_bench \
        --root /data/relocated --repeats 5
"""
from __future__ import annotations

import argparse
from collections import defaultdict
from dataclasses import asdict
import hashlib
import json
import math
from pathlib import Path
import sqlite3
import sys
from statistics import median
from time import perf_counter
from typing import Any, Iterable

import h3
import numpy as np
import pyproj
import rasterio
from pyproj import Transformer
from rasterio.windows import Window
import shapely
from shapely.geometry import Polygon, box

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from dggs_aa.core import Asset, sha256_file, sha256_json  # noqa: E402
from dggs_aa.cube import Cube  # noqa: E402
from dggs_aa.inventory import describe  # noqa: E402


PHASES = ("base", "same", "new")
MODES = ("flat", "shared")
ARMS = (("flat", "append"), ("flat", "rebuild"),
        ("shared", "append"), ("shared", "rebuild"))
ZERO_COUNTS = {"assets": 0, "layouts": 0, "windows": 0, "cells": 0}


# --------------------------------------------------------------------------- #
# small IO / hashing helpers
# --------------------------------------------------------------------------- #
def write_json(path: Path, value: Any) -> None:
    with path.open("x", encoding="utf-8") as fh:
        json.dump(value, fh, ensure_ascii=False, indent=2, sort_keys=True,
                  default=_json_default)
        fh.write("\n")


def _json_default(value: Any) -> Any:
    if isinstance(value, (np.integer,)):
        return int(value)
    if isinstance(value, (np.floating,)):
        return float(value)
    if isinstance(value, np.ndarray):
        return value.tolist()
    if isinstance(value, Path):
        return value.as_posix()
    raise TypeError(type(value))


def redact(text: str, roots: Iterable[Path]) -> str:
    for root in roots:
        if root:
            text = text.replace(str(root), "<root>")
    return text


def hash_array(array: np.ndarray) -> str:
    digest = hashlib.sha256()
    digest.update(str(array.dtype).encode())
    digest.update(repr(tuple(array.shape)).encode())
    digest.update(np.ascontiguousarray(array).tobytes())
    return digest.hexdigest()


def rotate(items: list[Any], trial: int) -> list[Any]:
    if not items:
        return items
    offset = trial % len(items)
    return items[offset:] + items[:offset]


def fact_key(row: dict[str, Any]) -> str:
    return "|".join((row["cell_id"], str(row["year"]), row["variable"],
                    row["asset_id"] or ""))


# --------------------------------------------------------------------------- #
# manifest, source hashes and frozen metadata
# --------------------------------------------------------------------------- #
def load_spec(path: Path) -> dict[str, Any]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    for field in ("dataset", "assets", "cells", "probe_cells", "years", "variables"):
        if field not in raw:
            raise ValueError(f"manifest is missing {field!r}")
    if not isinstance(raw["dataset"], str) or not raw["dataset"].strip():
        raise ValueError("manifest dataset must be a non-empty string")

    assets = raw["assets"]
    if not isinstance(assets, list) or not assets:
        raise ValueError("manifest assets must be a non-empty list")
    seen: set[str] = set()
    for item in assets:
        for field in ("id", "path", "year", "variable", "phase", "sha256"):
            if field not in item:
                raise ValueError(f"asset record is missing {field!r}: {item!r}")
        if item["phase"] not in PHASES:
            raise ValueError(f"{item['id']}: unknown phase {item['phase']!r}")
        if item["id"] in seen:
            raise ValueError(f"duplicate asset id: {item['id']}")
        seen.add(item["id"])
        sha = str(item["sha256"]).lower()
        if len(sha) != 64 or any(c not in "0123456789abcdef" for c in sha):
            raise ValueError(f"{item['id']}: sha256 must be 64 hex characters")
    if not all(any(item["phase"] == phase for item in assets) for phase in PHASES):
        raise ValueError("manifest must contain base, same and new assets")

    cells = [str(value) for value in raw["cells"]]
    probe_cells = [str(value) for value in raw["probe_cells"]]
    if not cells or len(set(cells)) != len(cells):
        raise ValueError("cells must be non-empty and unique")
    if not probe_cells or len(set(probe_cells)) != len(probe_cells):
        raise ValueError("probe_cells must be non-empty and unique")
    invalid = [cell for cell in cells + probe_cells if not h3.is_valid_cell(cell)]
    if invalid:
        raise ValueError(f"invalid H3 cells: {invalid[:5]}")
    outside = sorted(set(probe_cells) - set(cells))
    if outside:
        raise ValueError(f"probe cells are not part of the cell set: {outside[:5]}")

    years = sorted({int(value) for value in raw["years"]})
    variables = sorted({str(value) for value in raw["variables"]})
    if not years or not variables:
        raise ValueError("years and variables must be non-empty")
    query_years, query_variables = set(years), set(variables)
    unqueried = [str(item["id"]) for item in assets
                 if int(item["year"]) not in query_years
                 or str(item["variable"]) not in query_variables]
    source = raw.get("source") if isinstance(raw.get("source"), dict) else {}
    source_kind = str(source.get("kind", ""))
    mock_identity = ("mock" in str(raw["dataset"]).lower()
                     or "mock" in source_kind.lower())

    return {
        "dataset": raw["dataset"], "assets": assets,
        "cells": tuple(sorted(cells)), "probe_cells": tuple(sorted(probe_cells)),
        "years": tuple(years), "variables": tuple(variables),
        "unqueried_assets": unqueried, "source_kind": source_kind,
        "mock_identity": mock_identity,
        "declared_manifest_sha256": raw.get("sha256"),
    }


def resolve_source(item: dict[str, Any], manifest_dir: Path, root: Path | None) -> Path:
    path = Path(str(item["path"]))
    if path.is_absolute():
        try:
            return path.resolve(strict=True)
        except FileNotFoundError:
            raise ValueError(f"{item['id']}: absolute source path does not exist; "
                             "use a manifest-relative path with --root to "
                             "relocate") from None
    base = root if root is not None else manifest_dir
    try:
        return (base / path).resolve(strict=True)
    except FileNotFoundError:
        raise ValueError(f"{item['id']}: source path does not exist under the "
                         "manifest directory or --root") from None


def recorded_path(item: dict[str, Any]) -> str:
    """A relocatable, non-absolute label for evidence."""
    path = Path(str(item["path"]))
    return path.as_posix() if not path.is_absolute() else path.name


def layout_fingerprint(asset: Asset) -> tuple:
    crs = pyproj.CRS.from_user_input(asset.crs)
    epsg = crs.to_epsg()
    identity = ("EPSG", epsg) if epsg is not None else ("WKT", crs.to_wkt())
    return (identity, tuple(float(v) for v in asset.transform),
            int(asset.height), int(asset.width))


def freeze_sources(spec: dict[str, Any], manifest_dir: Path,
                   root: Path | None) -> tuple[list[Asset], list[dict[str, Any]], dict[str, Any]]:
    assets: list[Asset] = []
    records: list[dict[str, Any]] = []
    for item in spec["assets"]:
        source = resolve_source(item, manifest_dir, root)
        expected = str(item["sha256"]).lower()
        actual = sha256_file(source)
        if actual != expected:
            raise ValueError(f"{item['id']}: source SHA-256 differs from the frozen manifest")
        asset = describe(source, variable=str(item["variable"]),
                         year=int(item["year"]))
        asset.asset_id = str(item["id"])
        if asset.count != 1:
            raise ValueError(f"{asset.asset_id}: the cube benchmark requires "
                             f"single-band sources, found {asset.count} bands")
        meta = asdict(asset)
        meta["uri"] = recorded_path(item)  # keep the full metadata, not a private path
        assets.append(asset)
        records.append({
            "id": asset.asset_id, "phase": item["phase"],
            "year": int(asset.year), "variable": asset.variable,
            "path": recorded_path(item), "sha256": actual,
            "sha256_expected": expected, "sha256_ok": True,
            "layout": list(layout_fingerprint(asset)),
            "metadata": meta,
        })

    by_phase = {phase: [r for r in records if r["phase"] == phase] for phase in PHASES}
    base_layouts = {tuple(r["layout"]) for r in by_phase["base"]}
    same_mismatch = [r["id"] for r in by_phase["same"]
                     if tuple(r["layout"]) not in base_layouts]
    new_mismatch = [r["id"] for r in by_phase["new"]
                    if tuple(r["layout"]) in base_layouts]
    precheck = {
        "same_with_unknown_layout": same_mismatch,
        "new_with_base_layout": new_mismatch,
        "layout_phase_consistent": not same_mismatch and not new_mismatch,
        "equal_addition_sizes": len(by_phase["same"]) == len(by_phase["new"]),
    }
    source_hash = sha256_json([(r["id"], r["sha256"]) for r in records])
    return assets, records, {"by_phase": by_phase, "source_set_sha256": source_hash,
                             **precheck}


def package_versions() -> dict[str, str]:
    return {
        "python": sys.version.split()[0],
        "rasterio": rasterio.__version__,
        "gdal": rasterio.__gdal_version__,
        "h3": h3.__version__,
        "shapely": shapely.__version__,
        "pyproj": pyproj.__version__,
        "numpy": np.__version__,
        "sqlite": sqlite3.sqlite_version,
    }


# --------------------------------------------------------------------------- #
# build timing
# --------------------------------------------------------------------------- #
def cold_build(path: Path, cells: tuple[str, ...], mode: str,
               assets: list[Asset]) -> tuple[Cube, dict[str, int], float]:
    """Create a cube from empty and append the whole asset set inside the timer."""
    clock = perf_counter()
    cube = Cube.create(path, cells, mode=mode)
    try:
        inserted = cube.append(assets)
    except BaseException:
        cube.__exit__(None, None, None)
        raise
    elapsed = (perf_counter() - clock) * 1000.0
    return cube, inserted, elapsed


def incremental_build(path: Path, cells: tuple[str, ...], mode: str,
                      base: list[Asset], additions: list[Asset]
                      ) -> tuple[Cube, dict[str, int], dict[str, int], float, float]:
    """Create and close an independent base state, reopen it, then append.

    Reopening matters: ``Cube.open`` starts with no prepared-cell cache, so the
    timed append pays the same per-update geometry preparation a fresh process
    would, instead of inheriting the build process's in-memory cache.
    """
    clock = perf_counter()
    built = Cube.create(path, cells, mode=mode)
    try:
        built.append(base)
    finally:
        built.__exit__(None, None, None)
    base_ms = (perf_counter() - clock) * 1000.0

    cube = Cube.open(path)
    try:
        before = cube.counts()
        clock = perf_counter()
        inserted = cube.append(additions)
        append_ms = (perf_counter() - clock) * 1000.0
    except BaseException:
        cube.__exit__(None, None, None)
        raise
    return cube, inserted, before, append_ms, base_ms


# --------------------------------------------------------------------------- #
# facts, plans and finalisation
# --------------------------------------------------------------------------- #
def sanitized_plan(plan: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{"cell_id": row["cell_id"], "year": row["year"],
             "variable": row["variable"], "asset_id": row["asset_id"],
             "window": None if row["window"] is None else list(row["window"])}
            for row in plan]


def plan_coverage(plan: list[dict[str, Any]], cells: Iterable[str],
                  years: Iterable[int], variables: Iterable[str]) -> dict[str, int]:
    expected = {(cell, year, variable) for cell in cells
                for year in years for variable in variables}
    seen: defaultdict[tuple, int] = defaultdict(int)
    missing = 0
    for row in plan:
        seen[(row["cell_id"], row["year"], row["variable"])] += 1
        if row["asset_id"] is None:
            missing += 1
    return {"combos": len(expected), "covered": len(expected & set(seen)),
            "rows": len(plan), "missing": missing,
            "uncovered": len(expected - set(seen))}


def native_facts(read_rows: list[tuple[dict[str, Any], np.ndarray | None,
                                       np.ndarray | None]]) -> dict[str, Any]:
    facts: dict[str, Any] = {}
    for row, array, mask in read_rows:
        key = fact_key(row)
        if array is None:
            facts[key] = {"none": True, "window": None}
            continue
        facts[key] = {
            "none": False,
            "window": list(row["window"]),
            "dtype": array.dtype.str,
            "shape": list(array.shape),
            "data_sha256": hash_array(array),
            "mask_sha256": hash_array(mask),
            "valid_count": int(np.count_nonzero(mask)),
            "sum": float(np.sum(array, where=mask, dtype=np.float64)),
        }
    return facts


def stats_facts(stats_rows: list[dict[str, Any]]) -> dict[str, Any]:
    return {fact_key(row): {"valid_count": row["valid_count"],
                            "sum": row["sum"], "mean": row["mean"]}
            for row in stats_rows}


def check_stats(facts: dict[str, Any],
                stats_rows: list[dict[str, Any]]) -> list[str]:
    errors: list[str] = []
    if len(stats_rows) != len(facts):
        errors.append(f"stats returned {len(stats_rows)} rows for {len(facts)} facts")
    for row in stats_rows:
        key = fact_key(row)
        fact = facts.get(key)
        if fact is None:
            errors.append(f"stats contains an unplanned row: {key}")
            continue
        count, total, mean = row["valid_count"], row["sum"], row["mean"]
        if fact["none"]:
            if (count, total, mean) != (None, None, None):
                errors.append(f"missing row has non-null stats: {key}")
            continue
        if count != fact["valid_count"]:
            errors.append(f"valid_count differs: {key}")
        if total is None:
            errors.append(f"present row has a null sum: {key}")
        elif not math.isclose(total, fact["sum"], rel_tol=1e-12, abs_tol=1e-9):
            errors.append(f"sum differs: {key}")
        if fact["valid_count"]:
            if mean is None or not math.isclose(mean, fact["sum"] / fact["valid_count"],
                                                rel_tol=1e-12, abs_tol=1e-9):
                errors.append(f"mean differs: {key}")
        elif mean is not None:
            errors.append(f"empty valid mask has a mean: {key}")
    return errors


def delta_counts(after: dict[str, int], before: dict[str, int]) -> dict[str, int]:
    return {key: int(after[key]) - int(before.get(key, 0)) for key in after}


def finalize_cube(cube: Cube, db_path: Path, *, case: str, trial: int,
                  mode: str, arm: str, cells: tuple[str, ...],
                  years: tuple[int, ...], variables: tuple[str, ...],
                  probe_cells: tuple[str, ...], build_ms: float,
                  base_untimed_ms: float | None, before: dict[str, int],
                  inserted: dict[str, int], expected_assets: int,
                  expected_total_assets: int,
                  expected_asset_ids: set[str]) -> dict[str, Any]:
    """Measure plans and probe pixels, then close the catalog before stat."""
    try:
        clock = perf_counter()
        plan = cube.plan(cells, years, variables)
        plan_ms = (perf_counter() - clock) * 1000.0
        errors: list[str] = []
        counts = cube.counts()
        read_rows = list(cube.read(probe_cells, years, variables))
        stats_rows = cube.stats(probe_cells, years, variables)
        plan_rows = sanitized_plan(plan)
        order = [(row["cell_id"], row["year"], row["variable"],
                  row["asset_id"] or "") for row in plan_rows]
        if order != sorted(order):
            errors.append("plan rows are not in cell/year/variable/asset order")
        planned_assets = {row["asset_id"] for row in plan_rows
                          if row["asset_id"] is not None}
        unplanned_assets = sorted(expected_asset_ids - planned_assets)
        coverage = plan_coverage(plan_rows, cells, years, variables)
        probe_coverage = plan_coverage(plan_rows, probe_cells, years, variables)
        facts = native_facts(read_rows)
        stats = stats_facts(stats_rows)
        errors.extend(check_stats(facts, stats_rows))
        if coverage["covered"] != coverage["combos"]:
            errors.append(f"plan leaves {coverage['uncovered']} cell/year/variable combos uncovered")
    finally:
        cube.__exit__(None, None, None)

    db_bytes = db_path.stat().st_size
    delta = delta_counts(counts, before)
    if inserted.get("assets") != delta["assets"]:
        errors.append("append reported a different asset delta")
    if inserted.get("layouts") != delta["layouts"]:
        errors.append("append reported a different layout delta")
    if inserted.get("windows") != delta["windows"]:
        errors.append("append reported a different window delta")
    if delta["assets"] != expected_assets:
        errors.append(f"catalog has {delta['assets']} new assets, expected {expected_assets}")
    if counts["assets"] != expected_total_assets:
        errors.append(f"catalog has {counts['assets']} assets, expected "
                      f"{expected_total_assets}")
    if counts["cells"] != len(cells):
        errors.append(f"catalog has {counts['cells']} cells, expected {len(cells)}")

    record = {
        "case": case, "trial": trial + 1, "mode": mode, "arm": arm,
        "build_ms": float(build_ms), "plan_ms": float(plan_ms),
        "base_untimed_ms": None if base_untimed_ms is None else float(base_untimed_ms),
        "db": f"dbs/{db_path.name}", "db_bytes": int(db_bytes),
        "counts": counts, "counts_before": dict(before), "counts_delta": delta,
        "assets_delta": delta["assets"], "layouts_delta": delta["layouts"],
        "windows_delta": delta["windows"],
        "inserted": dict(inserted),
        "plan_rows": coverage["rows"], "plan_missing": coverage["missing"],
        "plan_coverage": coverage, "probe_coverage": probe_coverage,
        "plan_sha256": sha256_json(plan_rows),
        "native_sha256": sha256_json(facts),
        "stats_sha256": sha256_json(stats),
        "probe_rows": len(read_rows), "probe_missing": probe_coverage["missing"],
        "unplanned_asset_count": len(unplanned_assets),
        "unplanned_assets": unplanned_assets[:20],
        "errors": errors,
    }
    return {"record": record, "rows": read_rows, "facts": facts,
            "stats": stats, "errors": errors}


# --------------------------------------------------------------------------- #
# independent raster oracle
# --------------------------------------------------------------------------- #
def oracle_window(poly: Polygon,
                  dataset: rasterio.DatasetReader) -> tuple[int, int, int, int] | None:
    """Pixel-space overlap window, independent of ``cube_geometry``.

    Cell vertices are projected and moved through the inverse affine.  The
    polygon is intersected with the raster viewport in pixel coordinates, so
    rotated affines and edge slivers use the same positive-area rule as the
    cube without importing its window helper.
    """
    inverse = ~dataset.transform
    xs = np.array([point[0] for point in poly.exterior.coords], dtype="float64")
    ys = np.array([point[1] for point in poly.exterior.coords], dtype="float64")
    cols, rows = inverse * (xs, ys)
    width, height = float(dataset.width), float(dataset.height)
    if (cols.max() <= 0.0 or cols.min() >= width
            or rows.max() <= 0.0 or rows.min() >= height):
        return None
    overlap = Polygon(zip(cols, rows)).intersection(box(0.0, 0.0, width, height))
    if overlap.is_empty or overlap.area <= 0.0:
        return None
    minx, miny, maxx, maxy = overlap.bounds
    r0 = max(0, min(int(math.floor(miny)), dataset.height))
    c0 = max(0, min(int(math.floor(minx)), dataset.width))
    r1 = max(r0, min(int(math.ceil(maxy)), dataset.height))
    c1 = max(c0, min(int(math.ceil(maxx)), dataset.width))
    if r1 <= r0 or c1 <= c0:
        return None
    return (r0, c0, r1, c1)


def oracle_read(asset: Asset, cell: str) -> dict[str, Any] | None:
    """Read the cell window directly and test pixel centres against the polygon."""
    lat, lon = zip(*h3.cell_to_boundary(cell))
    with rasterio.open(asset.uri) as dataset:
        transform = Transformer.from_crs("EPSG:4326", dataset.crs, always_xy=True)
        xs, ys = transform.transform(lon, lat)
        polygon = Polygon(zip(xs, ys))
        window = oracle_window(polygon, dataset)
        if window is None:
            return None
        r0, c0, r1, c1 = window
        data = dataset.read(1, window=Window(c0, r0, c1 - c0, r1 - r0),
                            masked=True)
        pixel_valid = ~np.ma.getmaskarray(data)
        if np.issubdtype(data.dtype, np.floating):
            pixel_valid &= np.isfinite(data.data)
        rr, cc = np.indices(data.shape, dtype="float64")
        rr += r0 + 0.5
        cc += c0 + 0.5
        a, b, c, d, e, f = (dataset.transform.a, dataset.transform.b,
                            dataset.transform.c, dataset.transform.d,
                            dataset.transform.e, dataset.transform.f)
        px = a * cc + b * rr + c
        py = d * cc + e * rr + f
        inside = shapely.contains_xy(polygon, px, py)
        closed = shapely.intersects_xy(polygon, px, py)
        return {"window": window, "data": np.array(data.data, copy=True),
                "pixel_valid": pixel_valid, "inside": inside, "closed": closed}


def oracle_facts(assets: list[Asset], cells: tuple[str, ...],
                 years: tuple[int, ...], variables: tuple[str, ...]
                 ) -> dict[str, Any]:
    by_dimension: defaultdict[tuple, list[Asset]] = defaultdict(list)
    for asset in assets:
        by_dimension[(asset.year, asset.variable)].append(asset)

    matches: defaultdict[tuple, list[dict[str, Any]]] = defaultdict(list)
    for cell in cells:
        for year in years:
            for variable in variables:
                for asset in by_dimension.get((year, variable), ()):
                    hit = oracle_read(asset, cell)
                    if hit is not None:
                        matches[(cell, year, variable)].append((asset.asset_id, hit))

    facts: dict[str, Any] = {}
    for cell in cells:
        for year in years:
            for variable in variables:
                combo = (cell, year, variable)
                rows = matches.get(combo, [])
                prefix = f"{cell}|{year}|{variable}|"
                if not rows:
                    facts[prefix] = {"none": True}
                for asset_id, hit in rows:
                    facts[prefix + asset_id] = {"none": False, **hit}
    return facts


def compare_to_oracle(read_rows: list[tuple[dict[str, Any], np.ndarray | None,
                                            np.ndarray | None]],
                      expected: dict[str, Any]) -> tuple[list[str], dict[str, int]]:
    actual: dict[str, Any] = {}
    for row, array, mask in read_rows:
        actual[fact_key(row)] = (row, array, mask)
    errors: list[str] = []
    missing = sorted(set(expected) - set(actual))
    extra = sorted(set(actual) - set(expected))
    if missing:
        errors.append(f"cube misses {len(missing)} oracle associations, e.g. {missing[:3]}")
    if extra:
        errors.append(f"cube has {len(extra)} oracle-unknown associations, e.g. {extra[:3]}")

    boundary_pixels = 0
    for key in sorted(set(expected) & set(actual)):
        want = expected[key]
        row, array, mask = actual[key]
        if want["none"]:
            if array is not None:
                errors.append(f"expected missing but got rows: {key}")
            continue
        if array is None:
            errors.append(f"expected a row but got none: {key}")
            continue
        if tuple(row["window"]) != tuple(want["window"]):
            errors.append(f"window differs from the direct oracle: {key}")
            continue
        if not np.array_equal(array, want["data"], equal_nan=True):
            errors.append(f"native array differs from the direct oracle: {key}")
            continue
        native = np.asarray(mask, dtype=bool)
        inside = want["inside"]
        closed = want["closed"]
        boundary_pixels += int(np.count_nonzero(inside != closed))
        missed = int(np.count_nonzero(inside & want["pixel_valid"] & ~native))
        added = int(np.count_nonzero(~closed & native))
        not_valid = int(np.count_nonzero(native & ~want["pixel_valid"]))
        if missed:
            errors.append(f"mask drops {missed} valid interior pixels: {key}")
        if added:
            errors.append(f"mask adds {added} exterior pixels: {key}")
        if not_valid:
            errors.append(f"mask marks {not_valid} GDAL-invalid pixels valid: {key}")
    return errors, {"oracle_rows": len(expected),
                    "oracle_missing": sum(1 for value in expected.values() if value["none"]),
                    "boundary_pixels": boundary_pixels}


# --------------------------------------------------------------------------- #
# equality checks
# --------------------------------------------------------------------------- #
def compare_finalized(results: list[dict[str, Any]], label: str,
                      compare_counts: bool = True) -> list[str]:
    errors: list[str] = []
    for field in ("plan_sha256", "native_sha256", "stats_sha256",
                  "plan_rows", "plan_missing"):
        values = {item["record"][field] for item in results}
        if len(values) != 1:
            errors.append(f"{label}: {field} differs between arms: {sorted(values)}")
    if compare_counts:
        by_mode: defaultdict[str, list[dict[str, Any]]] = defaultdict(list)
        for item in results:
            by_mode[item["record"]["mode"]].append(item)
        for mode, items in by_mode.items():
            values = {tuple(sorted(item["record"]["counts"].items())) for item in items}
            if len(values) != 1:
                errors.append(f"{label}: {mode} counts differ between append and rebuild")
    return errors


# --------------------------------------------------------------------------- #
# run
# --------------------------------------------------------------------------- #
def sum_records(records: list[dict[str, Any]]) -> dict[str, Any]:
    groups: defaultdict[tuple, list[dict[str, Any]]] = defaultdict(list)
    for record in records:
        groups[(record["case"], record["mode"], record["arm"])].append(record)
    summary: dict[str, Any] = {}
    for (case, mode, arm), rows in groups.items():
        item = {
            "build_ms": median(row["build_ms"] for row in rows),
            "plan_ms": median(row["plan_ms"] for row in rows),
            "db_bytes": int(median(row["db_bytes"] for row in rows)),
            "assets": rows[0]["counts"]["assets"],
            "layouts": rows[0]["counts"]["layouts"],
            "windows": rows[0]["counts"]["windows"],
            "cells": rows[0]["counts"]["cells"],
            "assets_delta": rows[0]["assets_delta"],
            "layouts_delta": rows[0]["layouts_delta"],
            "windows_delta": rows[0]["windows_delta"],
            "plan_rows": rows[0]["plan_rows"],
            "plan_missing": rows[0]["plan_missing"],
            "probe_rows": rows[0]["probe_rows"],
            "probe_missing": rows[0]["probe_missing"],
            "unplanned_asset_count": rows[0]["unplanned_asset_count"],
            "inserted": rows[0]["inserted"],
            "plan_sha256": rows[0]["plan_sha256"],
            "native_sha256": rows[0]["native_sha256"],
            "stats_sha256": rows[0]["stats_sha256"],
            "repeats": len(rows),
        }
        if "oracle_ok" in rows[0]:
            item["oracle_ok"] = all(row.get("oracle_ok") for row in rows)
            item["oracle"] = rows[0]["oracle"]
            item["probe_addition_rows"] = rows[0].get("probe_addition_rows", 0)
        base = [row["base_untimed_ms"] for row in rows if row["base_untimed_ms"] is not None]
        if base:
            item["base_untimed_ms"] = median(base)
        summary[f"{case}/{mode}/{arm}"] = item
    return summary


def paired_speedups(records: list[dict[str, Any]]) -> dict[str, Any]:
    index = {(record["case"], record["mode"], record["arm"],
              record["trial"]): record for record in records}
    trials = sorted({record["trial"] for record in records})
    result: dict[str, Any] = {}
    for case in ("same", "new"):
        for mode in MODES:
            ratios = []
            for trial in trials:
                append = index.get((case, mode, "append", trial))
                rebuild = index.get((case, mode, "rebuild", trial))
                if append and rebuild and append["build_ms"] > 0:
                    ratios.append(rebuild["build_ms"] / append["build_ms"])
            if ratios:
                result[f"{case}/{mode}"] = {
                    "rebuild_over_append": median(ratios), "pairs": len(ratios)}
    ratios = []
    for trial in trials:
        flat = index.get(("base", "flat", "cold", trial))
        shared = index.get(("base", "shared", "cold", trial))
        if flat and shared and flat["build_ms"] > 0:
            ratios.append(shared["build_ms"] / flat["build_ms"])
    if ratios:
        result["base/shared_over_flat"] = {"shared_over_flat": median(ratios),
                                           "pairs": len(ratios)}
    return result


def run(spec: dict[str, Any], assets: list[Asset], frozen: dict[str, Any],
        out: Path, repeats: int, roots: list[Path], manifest_sha: str) -> int:
    cells, probes = spec["cells"], spec["probe_cells"]
    years, variables = spec["years"], spec["variables"]
    by_phase = frozen["by_phase"]
    phase_by_id = {record["id"]: record["phase"] for record in frozen["assets"]}
    base = [asset for asset in assets if phase_by_id[asset.asset_id] == "base"]
    groups = {phase: [asset for asset in assets if phase_by_id[asset.asset_id] == phase]
              for phase in ("same", "new")}
    if any(len(group) != len(by_phase[phase])
           for phase, group in (("base", base), *groups.items())):
        raise RuntimeError("frozen asset records do not match the parsed assets")
    additions_ids = {phase: {asset.asset_id for asset in group}
                     for phase, group in groups.items()}
    unqueried = set(spec.get("unqueried_assets", ()))
    queried_ids = {asset.asset_id for asset in assets
                   if asset.year in set(years) and asset.variable in set(variables)}
    if not ({asset.asset_id for asset in base} & queried_ids):
        raise ValueError("base assets are outside the query years/variables; "
                         "the benchmark cannot compare a plan")
    out.mkdir(parents=True, exist_ok=False)
    (out / "dbs").mkdir()
    write_json(out / "frozen.json", {
        "dataset": spec["dataset"], "manifest_sha256": manifest_sha,
        "declared_manifest_sha256": spec.get("declared_manifest_sha256"),
        "versions": package_versions(), "cells": list(cells),
        "probe_cells": list(probes), "years": list(years),
        "variables": list(variables),
        "source_set_sha256": frozen["source_set_sha256"],
        "layout_phase_consistent": frozen["layout_phase_consistent"],
        "equal_addition_sizes": frozen["equal_addition_sizes"],
        "source_kind": spec["source_kind"],
        "mock_identity": spec["mock_identity"],
        "assets": frozen["assets"],
        "note": "Metadata is Frozen with asdict(); uri fields are relocatable labels, "
                "not private absolute paths. SQLite rows still hold the URIs needed "
                "to open the immutable sources.",
    })

    errors: list[str] = []
    records: list[dict[str, Any]] = []
    log_path = out / "run.log"
    jsonl_path = out / "build.jsonl"

    with log_path.open("x", encoding="utf-8") as log, \
            jsonl_path.open("x", encoding="utf-8") as raw:
        def say(message: str) -> None:
            text = redact(str(message), roots)
            print(text, flush=True)
            log.write(text + "\n")
            log.flush()

        def emit(record: dict[str, Any]) -> None:
            records.append(record)
            raw.write(json.dumps(record, ensure_ascii=False, sort_keys=True,
                                 default=_json_default) + "\n")
            raw.flush()

        say(f"dataset: {spec['dataset']}")
        say(f"manifest_sha256: {manifest_sha}")
        say(f"versions: {json.dumps(package_versions(), sort_keys=True)}")
        say(f"assets: base={len(base)} same={len(groups['same'])} "
            f"new={len(groups['new'])}")
        say(f"cells={len(cells)} probe_cells={len(probes)} "
            f"years={list(years)} variables={list(variables)}")
        if spec["mock_identity"]:
            say("WARN: the manifest identifies mock or synthetic data "
                f"(dataset={spec['dataset']!r}, source_kind={spec['source_kind']!r}); "
                "these numbers are not real-data evidence and must not stand in "
                "for a full run")
        if unqueried:
            say(f"WARN: {len(unqueried)} assets are built but outside the query "
                f"years/variables and therefore never planned: "
                f"{sorted(unqueried)[:10]}")
        if not frozen["equal_addition_sizes"]:
            say("WARN: same and new additions differ in size; the two cases are "
                "reported separately and are not a paired comparison")
        if not frozen["layout_phase_consistent"]:
            say("WARN: manifest phase labels disagree with the local layout "
                "fingerprint; the shared append layout delta is checked at runtime")
        for phase in PHASES:
            say(f"phase {phase}: " + ", ".join(record["id"] for record in by_phase[phase]))

        for trial in range(repeats):
            say(f"trial {trial + 1}/{repeats}")
            say("base modes: " + ", ".join(rotate(list(MODES), trial)))
            say("cases: " + ", ".join(rotate(list(groups), trial)))
            say("arms: " + ", ".join(f"{mode}/{arm}"
                                     for mode, arm in rotate(list(ARMS), trial)))
            base_results: dict[str, dict[str, Any]] = {}
            for mode in rotate(list(MODES), trial):
                path = out / "dbs" / f"base-{mode}-r{trial + 1}.sqlite"
                cube, inserted, build_ms = cold_build(path, cells, mode, base)
                result = finalize_cube(
                    cube, path, case="base", trial=trial, mode=mode,
                    arm="cold", cells=cells, years=years, variables=variables,
                    probe_cells=probes, build_ms=build_ms,
                    base_untimed_ms=None, before=ZERO_COUNTS,
                    inserted=inserted, expected_assets=len(base),
                    expected_total_assets=len(base),
                    expected_asset_ids={asset.asset_id for asset in base
                                        if asset.asset_id in queried_ids},
                )
                errors.extend(f"trial {trial + 1} base: {error}"
                              for error in result["errors"])
                base_results[mode] = result
            for error in compare_finalized(list(base_results.values()),
                                           f"trial {trial + 1} base", compare_counts=False):
                errors.append(error)
                say(f"ERROR: {error}")
            for mode in MODES:
                emit(base_results[mode]["record"])

            for case in rotate(list(groups), trial):
                additions = groups[case]
                results: list[dict[str, Any]] = []
                for mode, arm in rotate(list(ARMS), trial):
                    path = out / "dbs" / f"{case}-{mode}-{arm}-r{trial + 1}.sqlite"
                    if arm == "append":
                        cube, inserted, before, build_ms, base_ms = incremental_build(
                            path, cells, mode, base, additions)
                        expected_assets = len(additions)
                    else:
                        base_ms = None
                        cube, inserted, build_ms = cold_build(
                            path, cells, mode, base + additions)
                        before = ZERO_COUNTS
                        expected_assets = len(base) + len(additions)
                    result = finalize_cube(
                        cube, path, case=case, trial=trial, mode=mode,
                        arm=arm, cells=cells, years=years, variables=variables,
                        probe_cells=probes, build_ms=build_ms,
                        base_untimed_ms=base_ms, before=before,
                        inserted=inserted, expected_assets=expected_assets,
                        expected_total_assets=len(base) + len(additions),
                        expected_asset_ids={asset.asset_id
                                            for asset in base + additions
                                            if asset.asset_id in queried_ids},
                    )
                    errors.extend(f"trial {trial + 1} {case}/{mode}/{arm}: {error}"
                                  for error in result["errors"])
                    if mode == "shared" and arm == "append":
                        if case == "same" and (inserted["layouts"]
                                               or inserted["windows"]):
                            errors.append(f"trial {trial + 1}: same-phase append "
                                          f"created {inserted['layouts']} layouts and "
                                          f"{inserted['windows']} windows")
                        if case == "new" and not inserted["layouts"]:
                            errors.append(f"trial {trial + 1}: new-phase append "
                                          f"created no shared layout")
                    results.append(result)

                for error in compare_finalized(
                        results, f"trial {trial + 1} case {case}"):
                    errors.append(error)
                    say(f"ERROR: {error}")

                if not (additions_ids[case] & queried_ids):
                    errors.append(f"trial {trial + 1}: case {case} additions are "
                                  "outside the query years/variables; the update "
                                  "cannot be observed by plan or data equality")
                expected = oracle_facts(base + additions, probes, years, variables)
                for result in results:
                    oracle_errors, oracle_stats = compare_to_oracle(
                        result["rows"], expected)
                    result["record"]["oracle"] = oracle_stats
                    result["record"]["oracle_ok"] = not oracle_errors
                    result["record"]["oracle_errors"] = oracle_errors[:5]
                    result["record"]["probe_addition_rows"] = sum(
                        1 for key in result["facts"] if key.rsplit("|", 1)[-1] in additions_ids[case])
                    errors.extend(f"trial {trial + 1} oracle: {error}"
                                  for error in oracle_errors)
                    for error in oracle_errors:
                        say(f"ERROR: {error}")
                    emit(result["record"])
                if not any(result["record"]["probe_missing"] for result in results):
                    say("WARN: probe cells contain no missing cell/year/variable "
                        "combination; the missing branch is exercised only through "
                        "uncovered plan rows")
                if results[0]["record"]["probe_addition_rows"] == 0:
                    say(f"WARN: case {case} additions are not represented in the "
                        "probe cells; native pixels differ only through the base state")
                say(f"case {case}: plan={results[0]['record']['plan_rows']} "
                    f"missing={results[0]['record']['plan_missing']} "
                    f"probe={results[0]['record']['probe_rows']} oracle=checked")

    summary = {
        "dataset": spec["dataset"], "manifest_sha256": manifest_sha,
        "declared_manifest_sha256": spec.get("declared_manifest_sha256"),
        "script_sha256": sha256_file(Path(__file__)),
        "cube_module_sha256": sha256_file(Path(sys.modules[Cube.__module__].__file__)),
        "versions": package_versions(), "repeats": repeats,
        "cells": len(cells), "probe_cells": len(probes),
        "years": list(years), "variables": list(variables),
        "asset_counts": {phase: len(by_phase[phase]) for phase in PHASES},
        "queried_asset_count": len(queried_ids),
        "unqueried_asset_count": len(unqueried),
        "unqueried_assets": sorted(unqueried)[:20],
        "source_set_sha256": frozen["source_set_sha256"],
        "sha256_verified": True,
        "sha256_checked": len(frozen["assets"]),
        "equal_addition_sizes": frozen["equal_addition_sizes"],
        "layout_phase_consistent": frozen["layout_phase_consistent"],
        "source_kind": spec["source_kind"],
        "mock_identity": spec["mock_identity"],
        "arms": sum_records(records),
        "speedups": paired_speedups(records),
        "errors": errors,
        "ok": not errors,
        "note": "Build timers cover Cube.create/append on persistent SQLite outputs "
                "including the transaction. plan_sha256 covers the full query; "
                "native_sha256 and stats_sha256 cover the probe cells only. "
                "Textual evidence excludes absolute source paths.",
    }
    with (out / "summary.json").open("x", encoding="utf-8") as fh:
        json.dump(summary, fh, ensure_ascii=False, indent=2, sort_keys=True,
                  default=_json_default)
        fh.write("\n")
    return 0 if not errors else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path,
                        help="new evidence directory (must not exist)")
    parser.add_argument("--repeats", type=int, default=5)
    parser.add_argument("--root", type=Path, default=None,
                        help="optional root for relative source paths")
    args = parser.parse_args(argv)
    if args.repeats < 1:
        parser.error("--repeats must be positive")
    if args.out.exists():
        parser.error(f"--out already exists: {args.out}")

    manifest = args.manifest.resolve(strict=True)
    spec = load_spec(manifest)
    manifest_dir = manifest.parent
    root = args.root.resolve() if args.root is not None else None
    if root is not None and not root.is_dir():
        parser.error("--root must be an existing directory")
    assets, asset_records, frozen = freeze_sources(spec, manifest_dir, root)
    frozen["assets"] = asset_records
    frozen["by_phase"] = {phase: [record for record in asset_records
                                  if record["phase"] == phase] for phase in PHASES}
    manifest_sha = sha256_file(manifest)
    roots = [root, manifest_dir, args.out.resolve(), Path.cwd()]
    return run(spec, assets, frozen, args.out, args.repeats, roots, manifest_sha)


if __name__ == "__main__":
    sys.exit(main())
