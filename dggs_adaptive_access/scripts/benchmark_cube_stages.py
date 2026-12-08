#!/usr/bin/env python3
"""Benchmark logical-cube access stages on one frozen asset manifest.

This script exercises the *access* surface of the persistent cube after a
catalog already exists: batch and indexed-point plans over the same full query
grid, plain versus factored compact JSON serialisation, and fresh, materialised
and reused statistics on a bounded probe.  It never times cube construction or
append; append is used only to move the catalog to the next stage and to prove
that earlier facts survive.

The manifest schema is the same as ``scripts/benchmark_cube.py``:

    {
      "dataset": "name",
      "assets": [{"id", "path", "year", "variable", "phase", "sha256"}, ...],
      "cells": [...], "probe_cells": [...],
      "years": [...], "variables": [...]
    }

``phase`` is one of ``base``, ``same`` or ``new``.  Every source is opened with
``inventory.describe``, assigned the manifest ID and verified against its
SHA-256 before any timing starts.  Evidence contains query and fact identities,
never absolute source paths.

Example
-------
    PYTHONPATH=src .venv/bin/python scripts/benchmark_cube_stages.py \
        --manifest manifests/frozen_cube.json --out results/cube_stages \
        --root /data/relocated --repeats 5
"""
from __future__ import annotations

import argparse
from dataclasses import asdict
import json
import math
from pathlib import Path
import sqlite3
import sys
from statistics import median
from time import perf_counter
from typing import Any, Callable, Iterable

import h3
import numpy as np
import pyproj
import rasterio
import shapely

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from dggs_aa.core import Asset, sha256_file, sha256_json  # noqa: E402
from dggs_aa.cube import Cube, expand_plan  # noqa: E402
from dggs_aa.inventory import describe  # noqa: E402


PHASES = ("base", "same", "new")
STAGES = ("base", "after_same", "after_new")
STAGE_PHASE = {"after_same": "same", "after_new": "new"}
PLAN_KEYS = ("cell_id", "year", "variable", "asset_id", "window")
STAT_VARIANTS = ("fresh", "cold", "warm", "bypass_cached", "bypass_clean")
MAX_PROBE_CELLS = 4
MIN_PROBE_CELLS = 2


# --------------------------------------------------------------------------- #
# small IO, JSON and rotation helpers
# --------------------------------------------------------------------------- #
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


def write_json(path: Path, value: Any) -> None:
    with path.open("x", encoding="utf-8") as fh:
        json.dump(value, fh, ensure_ascii=False, indent=2, sort_keys=True,
                  default=_json_default)
        fh.write("\n")


def redact(text: str, roots: Iterable[Path | None]) -> str:
    for root in sorted((root for root in roots if root is not None),
                       key=lambda item: len(str(item)), reverse=True):
        text = text.replace(str(root), "<root>")
    return text


def rotate(items: list[Any], trial: int) -> list[Any]:
    if not items:
        return items
    offset = trial % len(items)
    return items[offset:] + items[:offset]


def measured(function: Callable[[], Any]) -> tuple[Any, float]:
    started = perf_counter()
    value = function()
    return value, (perf_counter() - started) * 1000.0


def median_value(values: Iterable[float | None]) -> float | None:
    kept = [float(value) for value in values if value is not None]
    return float(median(kept)) if kept else None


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
# manifest: same schema as benchmark_cube.py, paths kept out of evidence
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
    for index, item in enumerate(assets):
        label = str(item.get("id", f"#{index}"))
        for field in ("id", "path", "year", "variable", "phase", "sha256"):
            if field not in item:
                raise ValueError(f"asset {label}: record is missing {field!r}")
        if item["phase"] not in PHASES:
            raise ValueError(f"asset {label}: unknown phase {item['phase']!r}")
        if item["id"] in seen:
            raise ValueError(f"duplicate asset id: {item['id']}")
        seen.add(item["id"])
        sha = str(item["sha256"]).lower()
        if len(sha) != 64 or any(char not in "0123456789abcdef" for char in sha):
            raise ValueError(f"asset {label}: sha256 must be 64 hex characters")

    for phase in PHASES:
        if not any(item["phase"] == phase for item in assets):
            raise ValueError(f"manifest must contain assets for {phase!r}")

    cells = [str(value) for value in raw["cells"]]
    raw_probes = [str(value) for value in raw["probe_cells"]]
    if not cells or len(set(cells)) != len(cells):
        raise ValueError("cells must be non-empty and unique")
    if not raw_probes or len(set(raw_probes)) != len(raw_probes):
        raise ValueError("probe_cells must be non-empty and unique")
    invalid = [cell for cell in cells + raw_probes if not h3.is_valid_cell(cell)]
    if invalid:
        raise ValueError(f"invalid H3 cells: {invalid[:5]}")
    outside = sorted(set(raw_probes) - set(cells))
    if outside:
        raise ValueError(f"probe cells are not part of the cell set: {outside[:5]}")

    years = sorted({int(value) for value in raw["years"]})
    variables = sorted({str(value) for value in raw["variables"]})
    if not years or not variables:
        raise ValueError("years and variables must be non-empty")
    asset_years = {int(item["year"]) for item in assets}
    asset_variables = {str(item["variable"]) for item in assets}
    if asset_years - set(years):
        raise ValueError(f"assets contain unqueried years: {sorted(asset_years - set(years))}")
    if asset_variables - set(variables):
        raise ValueError("assets contain unqueried variables: "
                         f"{sorted(asset_variables - set(variables))}")

    # The probe is deliberately bounded to keep fresh and materialised
    # statistics comparable without turning this into a campaign.
    probes = tuple(sorted(raw_probes)[:MAX_PROBE_CELLS])
    return {
        "dataset": raw["dataset"],
        "assets": assets,
        "cells": tuple(sorted(cells)),
        "probe_cells": probes,
        "years": tuple(years),
        "variables": tuple(variables),
    }


def resolve_source(item: dict[str, Any], manifest_dir: Path,
                   root: Path | None) -> Path:
    path = Path(str(item["path"]))
    if path.is_absolute():
        return path.resolve(strict=True)
    base = root if root is not None else manifest_dir
    try:
        return (base / path).resolve(strict=True)
    except FileNotFoundError:
        raise ValueError(f"{item['id']}: source path does not exist") from None


def recorded_path(item: dict[str, Any]) -> str:
    """A relocatable label for evidence; never an absolute path."""
    path = Path(str(item["path"]))
    return path.as_posix() if not path.is_absolute() else path.name


def layout_fingerprint(asset: Asset) -> tuple:
    return (asset.crs, tuple(float(value) for value in asset.transform),
            int(asset.width), int(asset.height))


def freeze_sources(spec: dict[str, Any], manifest_dir: Path,
                   root: Path | None) -> tuple[list[Asset], list[dict[str, Any]],
                                               dict[str, list[Asset]]]:
    """Open and verify every source before any timer is started."""
    assets: list[Asset] = []
    records: list[dict[str, Any]] = []
    by_phase: dict[str, list[Asset]] = {phase: [] for phase in PHASES}
    for item in spec["assets"]:
        source = resolve_source(item, manifest_dir, root)
        expected = str(item["sha256"]).lower()
        actual = sha256_file(source)
        if actual != expected:
            raise ValueError(f"{item['id']}: source SHA-256 differs from the frozen manifest")
        asset = describe(source, variable=str(item["variable"]),
                         year=int(item["year"]))
        asset.asset_id = str(item["id"])
        metadata = asdict(asset)
        metadata["uri"] = recorded_path(item)
        records.append({
            "id": asset.asset_id,
            "phase": item["phase"],
            "year": int(asset.year),
            "variable": asset.variable,
            "path": recorded_path(item),
            "sha256": actual,
            "sha256_expected": expected,
            "sha256_ok": True,
            "layout": list(layout_fingerprint(asset)),
            "metadata": metadata,
        })
        assets.append(asset)
        by_phase[item["phase"]].append(asset)
    return assets, records, by_phase


# --------------------------------------------------------------------------- #
# plan / stats identities and checks
# --------------------------------------------------------------------------- #
def sanitized_plan(rows: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{
        "cell_id": row["cell_id"],
        "year": row["year"],
        "variable": row["variable"],
        "asset_id": row["asset_id"],
        "window": None if row["window"] is None else [int(value) for value in row["window"]],
    } for row in rows]


def sanitized_stats(rows: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{
        "cell_id": row["cell_id"],
        "year": row["year"],
        "variable": row["variable"],
        "asset_id": row["asset_id"],
        "window": None if row["window"] is None else [int(value) for value in row["window"]],
        "valid_count": row["valid_count"],
        "sum": row["sum"],
        "mean": row["mean"],
    } for row in rows]


def sanitized_factor(factored: dict[str, Any],
                     uri_labels: dict[str, str]) -> dict[str, Any]:
    return {
        "cells": list(factored["cells"]),
        "years": list(factored["years"]),
        "variables": list(factored["variables"]),
        "assets": [[asset_id, year, variable,
                    uri_labels.get(uri, Path(uri).name), layout]
                   for asset_id, year, variable, uri, layout in factored["assets"]],
        "windows": [[int(row[0]), str(row[1]), *[int(value) for value in row[2:]]]
                    for row in factored["windows"]],
    }


def fact_key(row: dict[str, Any]) -> str:
    return "|".join((row["cell_id"], str(row["year"]), row["variable"],
                     row["asset_id"] or ""))


def combo_key(row: dict[str, Any]) -> tuple[str, int, str]:
    return row["cell_id"], int(row["year"]), row["variable"]


def coverage(rows: list[dict[str, Any]], combos: set[tuple[str, int, str]]) -> dict[str, Any]:
    covered: set[tuple[str, int, str]] = set()
    missing: set[tuple[str, int, str]] = set()
    missing_rows = 0
    present = 0
    outside = 0
    for row in rows:
        combo = combo_key(row)
        if combo not in combos:
            outside += 1
        if row["asset_id"] is None:
            missing.add(combo)
            missing_rows += 1
        else:
            present += 1
            covered.add(combo)
    return {
        "combos": len(combos),
        "covered_combos": len(covered),
        "uncovered_combos": len(combos - covered),
        "missing_combos": len(missing),
        "rowless_combos": len(combos - covered - missing),
        "rows": len(rows),
        "present_rows": present,
        "missing_rows": missing_rows,
        "outside_combos": outside,
    }


def missing_combos(rows: Iterable[dict[str, Any]]) -> set[tuple[str, int, str]]:
    return {combo_key(row) for row in rows if row["asset_id"] is None}


def plans_equal(left: list[dict[str, Any]], right: list[dict[str, Any]]) -> tuple[bool, str]:
    if len(left) != len(right):
        return False, f"row count differs: {len(left)} != {len(right)}"
    for index, (first, second) in enumerate(zip(left, right)):
        if first != second:
            return False, f"row {index} differs at {fact_key(first)}"
    return True, ""


def stats_equal(left: list[dict[str, Any]],
                right: list[dict[str, Any]]) -> tuple[bool, str]:
    if len(left) != len(right):
        return False, f"row count differs: {len(left)} != {len(right)}"
    for index, (first, second) in enumerate(zip(left, right)):
        if first != second:
            return False, f"row {index} differs at {fact_key(first)}"
    return True, ""


def stats_plan_fields_equal(stats_rows: list[dict[str, Any]],
                            plan_rows: list[dict[str, Any]]) -> tuple[bool, str]:
    if len(stats_rows) != len(plan_rows):
        return False, f"row count differs from probe plan: {len(stats_rows)} != {len(plan_rows)}"
    for index, (stat, plan) in enumerate(zip(stats_rows, plan_rows)):
        for key in PLAN_KEYS:
            if stat[key] != plan[key]:
                return False, f"row {index} plan field {key!r} differs at {fact_key(stat)}"
    return True, ""


def stats_values_valid(rows: Iterable[dict[str, Any]]) -> tuple[bool, str]:
    for row in rows:
        count, total, mean = row["valid_count"], row["sum"], row["mean"]
        key = fact_key(row)
        if count is None:
            if total is not None or mean is not None:
                return False, f"missing stats is not all-null at {key}"
            continue
        if not isinstance(count, int) or count < 0:
            return False, f"invalid valid_count at {key}"
        if total is None:
            return False, f"present stats has no sum at {key}"
        if count == 0:
            if mean is not None:
                return False, f"empty mask has a mean at {key}"
        elif mean is None or not math.isclose(mean, total / count,
                                              rel_tol=1e-12, abs_tol=1e-15):
            return False, f"mean is inconsistent with sum/count at {key}"
    return True, ""


# --------------------------------------------------------------------------- #
# measured units
# --------------------------------------------------------------------------- #
def measure_plan_pair(cube: Cube, stage: str, repeat: int,
                      cells: tuple[str, ...], years: tuple[int, ...],
                      variables: tuple[str, ...], combos: set[tuple[str, int, str]],
                      query_sha: str, emit: Callable[[dict[str, Any]], None],
                      errors: list[str]) -> dict[str, Any]:
    order = rotate(["batch", "points"], repeat - 1)
    results: dict[str, dict[str, Any]] = {}
    for lookup in order:
        rows, elapsed = measured(
            lambda lookup=lookup: cube.plan(cells, years, variables, lookup=lookup)
        )
        cover = coverage(rows, combos)
        plan_sha = sha256_json(sanitized_plan(rows))
        record = {
            "unit": "plan", "stage": stage, "repeat": repeat, "lookup": lookup,
            "ms": elapsed, "query_sha256": query_sha, "plan_sha256": plan_sha,
            **cover,
        }
        results[lookup] = {"rows": rows, "ms": elapsed, "record": record}
        emit(record)
        if cover["outside_combos"]:
            errors.append(f"{stage}/r{repeat}/{lookup}: plan returned "
                          f"{cover['outside_combos']} rows outside the query grid")
        if cover["rowless_combos"]:
            errors.append(f"{stage}/r{repeat}/{lookup}: plan leaves "
                          f"{cover['rowless_combos']} combos without a row")
        if cover["missing_rows"] != cover["missing_combos"]:
            errors.append(f"{stage}/r{repeat}/{lookup}: {cover['missing_rows']} missing "
                          f"rows for {cover['missing_combos']} missing combos")

    equal, detail = plans_equal(results["batch"]["rows"], results["points"]["rows"])
    if not equal:
        errors.append(f"{stage}/r{repeat}: batch and points plans differ: {detail}")
    emit({
        "unit": "plan.paired", "stage": stage, "repeat": repeat,
        "order": order, "batch_ms": results["batch"]["ms"],
        "points_ms": results["points"]["ms"],
        "delta_ms": results["points"]["ms"] - results["batch"]["ms"],
        "batch_sha256": results["batch"]["record"]["plan_sha256"],
        "points_sha256": results["points"]["record"]["plan_sha256"],
        "equal": equal, "query_sha256": query_sha,
    })
    return {"batch": results["batch"]["rows"], "batch_ms": results["batch"]["ms"],
            "batch_sha256": results["batch"]["record"]["plan_sha256"],
            "points_sha256": results["points"]["record"]["plan_sha256"],
            "equal": equal}


def measure_serialization(cube: Cube, stage: str, repeat: int, plan: list[dict[str, Any]],
                          cells: tuple[str, ...], years: tuple[int, ...],
                          variables: tuple[str, ...], uri_labels: dict[str, str],
                          query_sha: str, emit: Callable[[dict[str, Any]], None],
                          errors: list[str]) -> dict[str, Any]:
    order = rotate(["plain", "factored"], repeat - 1)
    factored, factor_plan_ms = measured(
        lambda: cube.factor_plan(cells, years, variables)
    )
    payloads = {"plain": plan, "factored": factored}
    encoded: dict[str, str] = {}
    encode_ms: dict[str, float] = {}
    for side in order:
        text, elapsed = measured(
            lambda payload=payloads[side]: json.dumps(
                payload, separators=(",", ":"), ensure_ascii=False, allow_nan=False,
                default=_json_default,
            )
        )
        encoded[side] = text
        encode_ms[side] = elapsed

    plain_decoded, plain_decode_ms = measured(lambda: json.loads(encoded["plain"]))
    factored_decoded, factored_decode_ms = measured(lambda: json.loads(encoded["factored"]))
    expanded, expand_ms = measured(lambda: expand_plan(factored_decoded))
    expanded_normalized = json.loads(json.dumps(expanded, sort_keys=True,
                                                allow_nan=False, default=_json_default))
    decoded_equal = plain_decoded == expanded_normalized
    if not decoded_equal:
        errors.append(f"{stage}/r{repeat}: expanded factored plan differs from the "
                      "decoded plain plan")
    plain_bytes = len(encoded["plain"].encode("utf-8"))
    factored_bytes = len(encoded["factored"].encode("utf-8"))
    plain_sha = sha256_json(sanitized_plan(plan))
    expanded_sha = sha256_json(sanitized_plan(expanded))
    if expanded_sha != plain_sha:
        errors.append(f"{stage}/r{repeat}: expanded plan identity differs from plain plan")
    factored_sha = sha256_json(sanitized_factor(factored, uri_labels))
    record = {
        "unit": "serialization", "stage": stage, "repeat": repeat,
        "order": order, "factor_plan_ms": factor_plan_ms,
        "plain_bytes": plain_bytes, "factored_bytes": factored_bytes,
        "factored_to_plain_ratio": (factored_bytes / plain_bytes) if plain_bytes else None,
        "plain_encode_ms": encode_ms["plain"], "factored_encode_ms": encode_ms["factored"],
        "plain_decode_ms": plain_decode_ms, "factored_decode_ms": factored_decode_ms,
        "factored_expand_ms": expand_ms, "decoded_equal": decoded_equal,
        "plain_sha256": plain_sha, "factored_sha256": factored_sha,
        "expanded_sha256": expanded_sha, "query_sha256": query_sha,
    }
    emit(record)
    return record


def measure_stats(cube: Cube, stage: str, repeat: int,
                  probe_cells: tuple[str, ...], years: tuple[int, ...],
                  variables: tuple[str, ...], probe_plan: list[dict[str, Any]],
                  query_sha: str, emit: Callable[[dict[str, Any]], None],
                  errors: list[str]) -> dict[str, Any]:
    expected_cache = len({(row["asset_id"], row["cell_id"])
                          for row in probe_plan if row["asset_id"] is not None})
    variant_rows: dict[str, list[dict[str, Any]]] = {}
    variant_times: dict[str, float] = {}
    variant_before: dict[str, int] = {}
    variant_after: dict[str, int] = {}

    def run(variant: str, reuse: bool) -> None:
        before = cube.stat_cache_counts()
        rows, elapsed = measured(
            lambda reuse=reuse: cube.stats(probe_cells, years, variables,
                                           reuse=reuse, lookup="batch",
                                           access="asset")
        )
        after = cube.stat_cache_counts()
        variant_rows[variant] = rows
        variant_times[variant] = elapsed
        variant_before[variant] = before
        variant_after[variant] = after

    cube.clear_stats()
    if cube.stat_cache_counts() != 0:
        errors.append(f"{stage}/r{repeat}: clear_stats left rows behind")
    run("fresh", False)
    run("cold", True)
    run("warm", True)
    run("bypass_cached", False)
    cube.clear_stats()
    clean_after_clear = cube.stat_cache_counts()
    if clean_after_clear != 0:
        errors.append(f"{stage}/r{repeat}: clear_stats left rows before clean bypass")
    run("bypass_clean", False)

    warm = variant_rows["warm"]
    warm_valid, warm_detail = stats_values_valid(warm)
    if not warm_valid:
        errors.append(f"{stage}/r{repeat}: warm stats are inconsistent: {warm_detail}")
    expected_after = {"fresh": 0, "cold": expected_cache, "warm": expected_cache,
                      "bypass_cached": expected_cache, "bypass_clean": 0}
    results: dict[str, Any] = {}
    for variant in STAT_VARIANTS:
        rows = variant_rows[variant]
        equal, detail = stats_equal(rows, warm)
        plan_equal, plan_detail = stats_plan_fields_equal(rows, probe_plan)
        values_ok, values_detail = stats_values_valid(rows)
        expected_before = {"fresh": 0, "cold": 0, "warm": expected_cache,
                           "bypass_cached": expected_cache, "bypass_clean": 0}
        cache_ok = (variant_before[variant] == expected_before[variant]
                    and variant_after[variant] == expected_after[variant])
        if variant != "warm" and not equal:
            errors.append(f"{stage}/r{repeat}/{variant}: stats differ from warm: {detail}")
        if not plan_equal:
            errors.append(f"{stage}/r{repeat}/{variant}: stats plan fields differ: "
                          f"{plan_detail}")
        if not values_ok:
            errors.append(f"{stage}/r{repeat}/{variant}: stats values are inconsistent: "
                          f"{values_detail}")
        if not cache_ok:
            errors.append(f"{stage}/r{repeat}/{variant}: cache rows were "
                          f"{variant_before[variant]}->{variant_after[variant]}, expected "
                          f"{expected_cache if variant not in ('fresh', 'bypass_clean') else 0}")
        record = {
            "unit": "stats", "stage": stage, "repeat": repeat, "variant": variant,
            "lookup": "batch", "access": "asset", "ms": variant_times[variant],
            "rows": len(rows),
            "cache_rows_before": variant_before[variant],
            "cache_rows_after": variant_after[variant],
            "expected_cache_rows": expected_cache,
            "cache_counts_ok": cache_ok, "equal_to_warm": equal,
            "plan_fields_equal": plan_equal, "values_valid": values_ok,
            "stats_sha256": sha256_json(sanitized_stats(rows)),
            "query_sha256": query_sha,
        }
        emit(record)
        results[variant] = record
    results["stats_values_valid"] = warm_valid
    results["expected_cache_rows"] = expected_cache
    return results


def measure_access_ablation(cube: Cube, stage: str, repeat: int,
                            probe_cells: tuple[str, ...], years: tuple[int, ...],
                            variables: tuple[str, ...],
                            probe_plan: list[dict[str, Any]], query_sha: str,
                            emit: Callable[[dict[str, Any]], None],
                            errors: list[str]) -> dict[str, Any]:
    """Compare canonical ordered reads with URI-sorted reads, no fact hits."""
    targets = {(row["asset_id"], row["cell_id"]) for row in probe_plan
               if row["asset_id"] is not None}
    requests = len(targets)
    unique_assets = len({asset_id for asset_id, _ in targets})
    crosses_eight = unique_assets > 8

    cube.clear_stats()
    if cube.stat_cache_counts() != 0:
        errors.append(f"{stage}/r{repeat}: access ablation did not start with no facts")

    access_order = rotate(["ordered", "asset"], repeat - 1)
    access_rows: dict[str, list[dict[str, Any]]] = {}
    access_ms: dict[str, float] = {}
    access_io: dict[str, dict[str, int]] = {}
    for access_mode in access_order:
        rows, elapsed = measured(
            lambda access_mode=access_mode: cube.stats(
                probe_cells, years, variables, reuse=False,
                lookup="batch", access=access_mode)
        )
        access_rows[access_mode] = rows
        access_ms[access_mode] = elapsed
        access_io[access_mode] = dict(cube.last_io)
    cache_after_pair = cube.stat_cache_counts()
    equal, detail = stats_equal(access_rows["ordered"], access_rows["asset"])
    ordered_rows, ordered_ms, ordered_io = (access_rows["ordered"],
                                            access_ms["ordered"],
                                            access_io["ordered"])
    asset_rows, asset_ms, asset_io = (access_rows["asset"], access_ms["asset"],
                                      access_io["asset"])
    if not equal:
        errors.append(f"{stage}/r{repeat}: ordered and asset stats differ: {detail}")
    if cache_after_pair != 0:
        errors.append(f"{stage}/r{repeat}: no-hit access ablation wrote "
                      f"{cache_after_pair} fact rows")
    if ordered_io.get("reads") != requests or asset_io.get("reads") != requests:
        errors.append(f"{stage}/r{repeat}: access ablation reads do not match "
                      f"{requests} requested facts")

    emit({
        "unit": "access", "stage": stage, "repeat": repeat, "access": "ordered",
        "lookup": "batch", "reuse": False, "order": access_order,
        "ms": ordered_ms,
        "rows": len(ordered_rows), "opens": ordered_io.get("opens", 0),
        "reads": ordered_io.get("reads", 0), "assets_accessed": unique_assets,
        "requests": requests, "cache_rows_before": 0,
        "cache_rows_after": cube.stat_cache_counts(), "query_sha256": query_sha,
    })
    emit({
        "unit": "access", "stage": stage, "repeat": repeat, "access": "asset",
        "lookup": "batch", "reuse": False, "order": access_order,
        "ms": asset_ms,
        "rows": len(asset_rows), "opens": asset_io.get("opens", 0),
        "reads": asset_io.get("reads", 0), "assets_accessed": unique_assets,
        "requests": requests, "cache_rows_before": 0,
        "cache_rows_after": cube.stat_cache_counts(), "query_sha256": query_sha,
    })
    emit({
        "unit": "access.paired", "stage": stage, "repeat": repeat,
        "order": access_order, "ordered_ms": ordered_ms, "asset_ms": asset_ms,
        "delta_ms": asset_ms - ordered_ms, "ordered_io": ordered_io,
        "asset_io": asset_io, "equal": equal, "fact_hits": False,
        "cache_rows_after_pair": cache_after_pair,
        "assets_accessed": unique_assets, "requests": requests,
        "crosses_eight_assets": crosses_eight, "eligible": crosses_eight,
        "query_sha256": query_sha,
    })

    # Mixed end-to-end arms: no-hit points/ordered versus warm batch/asset.
    warm_rows = cube.stats(probe_cells, years, variables, reuse=True,
                           lookup="batch", access="asset")
    warm_cache_rows = cube.stat_cache_counts()
    warm_equal, warm_detail = stats_equal(warm_rows, ordered_rows)
    if not warm_equal:
        errors.append(f"{stage}/r{repeat}: warm facts differ from fresh facts: "
                      f"{warm_detail}")
    left, left_ms = measured(
        lambda: cube.stats(probe_cells, years, variables, reuse=False,
                           lookup="points", access="ordered")
    )
    left_io = dict(cube.last_io)
    right, right_ms = measured(
        lambda: cube.stats(probe_cells, years, variables, reuse=True,
                           lookup="batch", access="asset")
    )
    right_io = dict(cube.last_io)
    mixed_equal, mixed_detail = stats_equal(left, right)
    if not mixed_equal:
        errors.append(f"{stage}/r{repeat}: mixed points/ordered and batch/asset "
                      f"stats differ: {mixed_detail}")
    if left_io.get("reads") != requests or right_io.get("reads") != 0:
        errors.append(f"{stage}/r{repeat}: mixed ablation read counts are "
                      f"{left_io.get('reads')} and {right_io.get('reads')}; expected "
                      f"{requests} and 0")
    emit({
        "unit": "access.mixed", "stage": stage, "repeat": repeat,
        "label": "points/ordered/reuse=false vs batch/asset/reuse=true",
        "left": {"lookup": "points", "access": "ordered", "reuse": False},
        "right": {"lookup": "batch", "access": "asset", "reuse": True},
        "left_ms": left_ms, "right_ms": right_ms, "delta_ms": right_ms - left_ms,
        "left_io": left_io, "right_io": right_io, "equal": mixed_equal,
        "warm_equal_to_fresh": warm_equal, "warm_cache_rows": warm_cache_rows,
        "assets_accessed": unique_assets, "requests": requests,
        "query_sha256": query_sha,
    })
    return {
        "ordered_ms": ordered_ms, "asset_ms": asset_ms,
        "ordered_io": ordered_io, "asset_io": asset_io,
        "left_ms": left_ms, "right_ms": right_ms,
        "left_io": left_io, "right_io": right_io,
        "unique_assets": unique_assets, "requests": requests,
        "crosses_eight": crosses_eight, "equal": equal,
        "mixed_equal": mixed_equal, "warm_cache_rows": warm_cache_rows,
    }


# --------------------------------------------------------------------------- #
# stage snapshots and append preservation
# --------------------------------------------------------------------------- #
def snapshot_stage(cube: Cube, stage: str, cells: tuple[str, ...],
                   years: tuple[int, ...], variables: tuple[str, ...],
                   probe_cells: tuple[str, ...], combos: set[tuple[str, int, str]]
                   ) -> dict[str, Any]:
    plan = cube.plan(cells, years, variables)
    stats = cube.stats(probe_cells, years, variables, reuse=True,
                       lookup="batch", access="asset")
    cover = coverage(plan, combos)
    return {
        "stage": stage, "plan": plan, "stats": stats, "counts": cube.counts(),
        "cache_rows": cube.stat_cache_counts(),
        "state": {
            "stage": stage, "counts": cube.counts(),
            "cache_rows": cube.stat_cache_counts(),
            "plan": cover,
            "plan_sha256": sha256_json(sanitized_plan(plan)),
            "stats_rows": len(stats),
            "stats_sha256": sha256_json(sanitized_stats(stats)),
        },
    }


def append_and_verify(cube: Cube, stage: str, phase: str, added: list[Asset],
                      prior: dict[str, Any], cells: tuple[str, ...],
                      years: tuple[int, ...], variables: tuple[str, ...],
                      probe_cells: tuple[str, ...], emit: Callable[[dict[str, Any]], None],
                      errors: list[str]) -> dict[str, Any]:
    before_counts = prior["counts"]
    cache_before = cube.stat_cache_counts()
    inserted = cube.append(added)
    after_counts = cube.counts()
    cache_after = cube.stat_cache_counts()

    delta = {key: int(after_counts[key]) - int(before_counts[key])
             for key in after_counts}
    counts_consistent = (
        inserted.get("assets") == delta["assets"] == len(added)
        and inserted.get("layouts") == delta["layouts"]
        and inserted.get("windows") == delta["windows"]
        and after_counts["assets"] == before_counts["assets"] + len(added)
        and delta["cells"] == 0
    )
    cache_unchanged = cache_before == cache_after == prior["cache_rows"]
    if not counts_consistent:
        errors.append(f"{stage}: append counts disagree with catalog delta")
    if not cache_unchanged:
        errors.append(f"{stage}: append changed persistent stats rows "
                      f"({cache_before}->{cache_after}, prior {prior['cache_rows']})")

    plan = cube.plan(cells, years, variables)
    old_present = {(row["cell_id"], row["year"], row["variable"], row["asset_id"]): row
                   for row in prior["plan"] if row["asset_id"] is not None}
    new_present = {(row["cell_id"], row["year"], row["variable"], row["asset_id"]): row
                   for row in plan if row["asset_id"] is not None}
    changed = sorted(key for key, row in old_present.items()
                     if new_present.get(key) != row)
    if changed:
        errors.append(f"{stage}: append changed or removed {len(changed)} prior plan rows")
    old_missing = missing_combos(prior["plan"])
    new_missing = missing_combos(plan)
    no_new_missing = new_missing <= old_missing
    if not no_new_missing:
        errors.append(f"{stage}: append created "
                      f"{len(new_missing - old_missing)} newly missing combos")

    stats = cube.stats(probe_cells, years, variables, reuse=True,
                       lookup="batch", access="asset")
    old_stats = {(row["cell_id"], row["year"], row["variable"], row["asset_id"]): row
                 for row in prior["stats"] if row["asset_id"] is not None}
    new_stats = {(row["cell_id"], row["year"], row["variable"], row["asset_id"]): row
                 for row in stats if row["asset_id"] is not None}
    changed_stats = sorted(key for key, row in old_stats.items()
                           if new_stats.get(key) != row)
    if changed_stats:
        errors.append(f"{stage}: append changed {len(changed_stats)} prior stats facts")
    cache_after_stats = cube.stat_cache_counts()

    record = {
        "unit": "append.verify", "stage": stage, "phase": phase,
        "added_assets": len(added),
        "added_ids": [asset.asset_id for asset in added],
        "inserted": dict(inserted),
        "counts_before": dict(before_counts), "counts_after": dict(after_counts),
        "counts_delta": delta, "counts_consistent": counts_consistent,
        "cache_rows_before": cache_before, "cache_rows_after_append": cache_after,
        "cache_unchanged": cache_unchanged,
        "cache_rows_after_stats": cache_after_stats,
        "prior_present_rows": len(old_present),
        "prior_present_rows_preserved": not changed,
        "prior_missing_combos": len(old_missing),
        "filled_missing_combos": len(old_missing - new_missing),
        "remaining_missing_combos": len(new_missing),
        "no_new_missing": no_new_missing,
        "prior_stats_rows": len(old_stats),
        "prior_stats_preserved": not changed_stats,
    }
    emit(record)
    return record


# --------------------------------------------------------------------------- #
# stage execution
# --------------------------------------------------------------------------- #
def run_stage(cube: Cube, stage: str, repeats: int, cells: tuple[str, ...],
              years: tuple[int, ...], variables: tuple[str, ...],
              probe_cells: tuple[str, ...], uri_labels: dict[str, str],
              query_sha: str, probe_sha: str,
              emit: Callable[[dict[str, Any]], None], errors: list[str]
              ) -> dict[str, Any]:
    combos = {(cell, year, variable) for cell in cells
              for year in years for variable in variables}
    probe_combos = {(cell, year, variable) for cell in probe_cells
                    for year in years for variable in variables}
    probe_plan = cube.plan(probe_cells, years, variables)
    probe_cover = coverage(probe_plan, probe_combos)
    if probe_cover["outside_combos"] or probe_cover["rowless_combos"]:
        errors.append(f"{stage}: probe plan does not cover every probe combo")

    plan_hashes: dict[str, set[str]] = {"batch": set(), "points": set()}
    serialization_rows: list[dict[str, Any]] = []
    for repeat in range(1, repeats + 1):
        pair = measure_plan_pair(cube, stage, repeat, cells, years, variables,
                                 combos, query_sha, emit, errors)
        plan_hashes["batch"].add(pair["batch_sha256"])
        plan_hashes["points"].add(pair["points_sha256"])
        serialization_rows.append(
            measure_serialization(cube, stage, repeat, pair["batch"], cells, years,
                                  variables, uri_labels, query_sha, emit, errors)
        )
        measure_access_ablation(cube, stage, repeat, probe_cells, years, variables,
                                probe_plan, probe_sha, emit, errors)
        measure_stats(cube, stage, repeat, probe_cells, years, variables,
                      probe_plan, probe_sha, emit, errors)

    if len(plan_hashes["batch"]) != 1 or len(plan_hashes["points"]) != 1:
        errors.append(f"{stage}: plan identity is not stable across repeats")
    if len({row["plain_bytes"] for row in serialization_rows}) != 1:
        errors.append(f"{stage}: plain serialised size changes across repeats")
    if len({row["factored_bytes"] for row in serialization_rows}) != 1:
        errors.append(f"{stage}: factored serialised size changes across repeats")

    return snapshot_stage(cube, stage, cells, years, variables, probe_cells, combos)


# --------------------------------------------------------------------------- #
# summary
# --------------------------------------------------------------------------- #
def _median_field(rows: list[dict[str, Any]], key: str) -> float | None:
    return median_value(row.get(key) for row in rows)


def build_units(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    units: list[dict[str, Any]] = []

    def add(stage: str, unit: str, **fields: Any) -> None:
        units.append({"stage": stage, "unit": unit, **fields})

    for stage in STAGES:
        stage_rows = [row for row in records if row.get("stage") == stage]
        for lookup in ("batch", "points"):
            rows = [row for row in stage_rows
                    if row["unit"] == "plan" and row["lookup"] == lookup]
            if not rows:
                continue
            first = rows[0]
            add(stage, f"plan.{lookup}", lookup=lookup,
                ms_median=_median_field(rows, "ms"),
                ms_min=min(row["ms"] for row in rows),
                ms_max=max(row["ms"] for row in rows),
                rows=first["rows"], present_rows=first["present_rows"],
                missing_rows=first["missing_rows"],
                missing_combos=first["missing_combos"],
                rowless_combos=first["rowless_combos"],
                combos=first["combos"],
                covered_combos=first["covered_combos"],
                uncovered_combos=first["uncovered_combos"],
                plan_sha256=first["plan_sha256"],
                hashes_consistent=len({row["plan_sha256"] for row in rows}) == 1,
                query_sha256=first["query_sha256"])

        pairs = [row for row in stage_rows if row["unit"] == "plan.paired"]
        if pairs:
            add(stage, "plan.paired",
                batch_ms_median=_median_field(pairs, "batch_ms"),
                points_ms_median=_median_field(pairs, "points_ms"),
                delta_ms_median=_median_field(pairs, "delta_ms"),
                equal=all(row["equal"] for row in pairs),
                orders=[row["order"] for row in pairs],
                query_sha256=pairs[0]["query_sha256"])

        for access_mode in ("ordered", "asset"):
            rows = [row for row in stage_rows
                    if row["unit"] == "access" and row["access"] == access_mode]
            if not rows:
                continue
            first = rows[0]
            add(stage, f"access.{access_mode}",
                lookup=first["lookup"], reuse=False,
                ms_median=_median_field(rows, "ms"),
                ms_min=min(row["ms"] for row in rows),
                ms_max=max(row["ms"] for row in rows),
                rows=first["rows"],
                opens_median=median_value(row["opens"] for row in rows),
                reads_median=median_value(row["reads"] for row in rows),
                assets_accessed=first["assets_accessed"],
                requests=first["requests"],
                crosses_eight_assets=first["assets_accessed"] > 8,
                query_sha256=first["query_sha256"])

        access_pairs = [row for row in stage_rows if row["unit"] == "access.paired"]
        if access_pairs:
            add(stage, "access.paired",
                ordered_ms_median=_median_field(access_pairs, "ordered_ms"),
                asset_ms_median=_median_field(access_pairs, "asset_ms"),
                delta_ms_median=_median_field(access_pairs, "delta_ms"),
                ordered_opens_median=median_value(
                    row["ordered_io"].get("opens", 0) for row in access_pairs),
                asset_opens_median=median_value(
                    row["asset_io"].get("opens", 0) for row in access_pairs),
                ordered_reads_median=median_value(
                    row["ordered_io"].get("reads", 0) for row in access_pairs),
                asset_reads_median=median_value(
                    row["asset_io"].get("reads", 0) for row in access_pairs),
                equal=all(row["equal"] for row in access_pairs),
                orders=[row["order"] for row in access_pairs],
                fact_hits=False,
                crosses_eight_assets=all(row["crosses_eight_assets"]
                                         for row in access_pairs),
                assets_accessed=access_pairs[0]["assets_accessed"],
                requests=access_pairs[0]["requests"],
                query_sha256=access_pairs[0]["query_sha256"])

        access_mixed = [row for row in stage_rows if row["unit"] == "access.mixed"]
        if access_mixed:
            add(stage, "access.mixed",
                label=access_mixed[0]["label"],
                left_ms_median=_median_field(access_mixed, "left_ms"),
                right_ms_median=_median_field(access_mixed, "right_ms"),
                delta_ms_median=_median_field(access_mixed, "delta_ms"),
                left_reads_median=median_value(
                    row["left_io"].get("reads", 0) for row in access_mixed),
                right_reads_median=median_value(
                    row["right_io"].get("reads", 0) for row in access_mixed),
                equal=all(row["equal"] for row in access_mixed),
                warm_equal_to_fresh=all(row["warm_equal_to_fresh"]
                                        for row in access_mixed),
                warm_cache_rows=access_mixed[0]["warm_cache_rows"],
                assets_accessed=access_mixed[0]["assets_accessed"],
                requests=access_mixed[0]["requests"],
                query_sha256=access_mixed[0]["query_sha256"])

        serial = [row for row in stage_rows if row["unit"] == "serialization"]
        if serial:
            first = serial[0]
            add(stage, "serialization.plain",
                bytes=first["plain_bytes"],
                encode_ms_median=_median_field(serial, "plain_encode_ms"),
                decode_ms_median=_median_field(serial, "plain_decode_ms"),
                bytes_stable=len({row["plain_bytes"] for row in serial}) == 1,
                query_sha256=first["query_sha256"])
            add(stage, "serialization.factored",
                bytes=first["factored_bytes"],
                encode_ms_median=_median_field(serial, "factored_encode_ms"),
                decode_ms_median=_median_field(serial, "factored_decode_ms"),
                expand_ms_median=_median_field(serial, "factored_expand_ms"),
                factor_plan_ms_median=_median_field(serial, "factor_plan_ms"),
                bytes_stable=len({row["factored_bytes"] for row in serial}) == 1,
                query_sha256=first["query_sha256"])
            add(stage, "serialization.comparison",
                plain_bytes=first["plain_bytes"],
                factored_bytes=first["factored_bytes"],
                factored_to_plain_ratio_median=_median_field(serial, "factored_to_plain_ratio"),
                decoded_equal=all(row["decoded_equal"] for row in serial),
                query_sha256=first["query_sha256"])

        for variant in STAT_VARIANTS:
            rows = [row for row in stage_rows
                    if row["unit"] == "stats" and row["variant"] == variant]
            if not rows:
                continue
            first = rows[0]
            add(stage, f"stats.{variant}",
                lookup=first.get("lookup", "batch"),
                access=first.get("access", "asset"),
                ms_median=_median_field(rows, "ms"),
                ms_min=min(row["ms"] for row in rows),
                ms_max=max(row["ms"] for row in rows),
                rows=first["rows"],
                cache_rows=first["cache_rows_after"],
                expected_cache_rows=first["expected_cache_rows"],
                cache_counts_ok=all(row["cache_counts_ok"] for row in rows),
                equal_to_warm=all(row["equal_to_warm"] for row in rows),
                plan_fields_equal=all(row["plan_fields_equal"] for row in rows),
                stats_sha256=first["stats_sha256"],
                query_sha256=first["query_sha256"])

        append = [row for row in stage_rows if row["unit"] == "append.verify"]
        if append:
            row = append[-1]
            add(stage, "append.verify",
                phase=row["phase"],
                added_assets=row["added_assets"],
                inserted=row["inserted"],
                counts_before=row["counts_before"],
                counts_after=row["counts_after"],
                counts_consistent=row["counts_consistent"],
                cache_unchanged=row["cache_unchanged"],
                prior_present_rows=row["prior_present_rows"],
                prior_present_rows_preserved=row["prior_present_rows_preserved"],
                prior_missing_combos=row["prior_missing_combos"],
                filled_missing_combos=row["filled_missing_combos"],
                remaining_missing_combos=row["remaining_missing_combos"],
                no_new_missing=row["no_new_missing"],
                prior_stats_rows=row["prior_stats_rows"],
                prior_stats_preserved=row["prior_stats_preserved"])
    return units


def build_checks(records: list[dict[str, Any]],
                 probe_cells: tuple[str, ...]) -> dict[str, bool]:
    plan_rows = [row for row in records if row["unit"] == "plan"]
    pair_rows = [row for row in records if row["unit"] == "plan.paired"]
    serial_rows = [row for row in records if row["unit"] == "serialization"]
    stats_rows = [row for row in records if row["unit"] == "stats"]
    access_rows = [row for row in records if row["unit"] == "access"]
    access_pairs = [row for row in records if row["unit"] == "access.paired"]
    access_mixed = [row for row in records if row["unit"] == "access.mixed"]
    append_rows = [row for row in records if row["unit"] == "append.verify"]
    return {
        "probe_bounded": MIN_PROBE_CELLS <= len(probe_cells) <= MAX_PROBE_CELLS,
        "plan_coverage_complete": all(
            row["outside_combos"] == 0 and row["rowless_combos"] == 0
            and row["missing_rows"] == row["missing_combos"]
            for row in plan_rows
        ),
        "plan_batch_points_equal": all(row["equal"] for row in pair_rows),
        "plan_hashes_stable": all(
            len({row["plan_sha256"] for row in plan_rows
                 if row["stage"] == stage and row["lookup"] == lookup}) == 1
            for stage in STAGES for lookup in ("batch", "points")
        ),
        "serialization_sizes_stable": all(
            len({row["plain_bytes"] for row in serial_rows
                 if row["stage"] == stage}) == 1
            and len({row["factored_bytes"] for row in serial_rows
                     if row["stage"] == stage}) == 1
            for stage in STAGES
        ),
        "factored_expansion_equal": all(row["decoded_equal"] for row in serial_rows),
        "stats_variants_equal": all(row["equal_to_warm"] for row in stats_rows),
        "stats_plan_fields_equal": all(row["plan_fields_equal"] for row in stats_rows),
        "stats_values_valid": all(row["values_valid"] for row in stats_rows),
        "stats_cache_counts": all(row["cache_counts_ok"] for row in stats_rows),
        "access_ablation_crosses_eight_assets": any(
            row["crosses_eight_assets"] for row in access_pairs),
        "access_ablation_equal": all(row["equal"] for row in access_pairs),
        "access_ablation_no_fact_hits": all(
            row["cache_rows_after_pair"] == 0 for row in access_pairs),
        "access_ablation_io_counts": all(
            row["ordered_io"].get("reads") == row["requests"]
            and row["asset_io"].get("reads") == row["requests"]
            for row in access_pairs),
        "access_mixed_equal": all(row["equal"] for row in access_mixed),
        "access_mixed_warm_facts_equal": all(
            row["warm_equal_to_fresh"] for row in access_mixed),
        "access_mixed_read_counts": all(
            row["left_io"].get("reads") == row["requests"]
            and row["right_io"].get("reads") == 0 for row in access_mixed),
        "append_counts_consistent": all(row["counts_consistent"] for row in append_rows),
        "append_prior_plan_preserved": all(
            row["prior_present_rows_preserved"] for row in append_rows),
        "append_prior_stats_preserved": all(
            row["prior_stats_preserved"] for row in append_rows),
        "append_missing_monotone": all(row["no_new_missing"] for row in append_rows),
    }


def build_summary(spec: dict[str, Any], manifest_sha: str,
                  asset_records: list[dict[str, Any]],
                  by_phase: dict[str, list[Asset]], records: list[dict[str, Any]],
                  stage_states: dict[str, dict[str, Any]], errors: list[str],
                  repeats: int, query_sha: str, probe_sha: str,
                  roots: list[Path | None]) -> dict[str, Any]:
    cells = spec["cells"]
    years = spec["years"]
    variables = spec["variables"]
    probes = spec["probe_cells"]
    combos = len(cells) * len(years) * len(variables)
    probe_combos = len(probes) * len(years) * len(variables)
    checks = build_checks(records, probes)
    summary = {
        "dataset": spec["dataset"],
        "manifest_sha256": manifest_sha,
        "script_sha256": sha256_file(Path(__file__)),
        "cube_module_sha256": sha256_file(Path(sys.modules[Cube.__module__].__file__)),
        "versions": package_versions(),
        "mode": "shared",
        "repeats": repeats,
        "stage_order": list(STAGES),
        "query": {
            "cells": list(cells),
            "years": list(years),
            "variables": list(variables),
            "combos": combos,
            "query_sha256": query_sha,
            "probe_cells": list(probes),
            "probe_combos": probe_combos,
            "probe_query_sha256": probe_sha,
            "probe_capped_at": MAX_PROBE_CELLS,
        },
        "assets": {
            "counts_by_phase": {phase: len(by_phase[phase]) for phase in PHASES},
            "source_set_sha256": sha256_json(
                [(record["id"], record["sha256"]) for record in asset_records]),
            "records": asset_records,
        },
        "stages": {stage: stage_states[stage]["state"] for stage in STAGES},
        "unit_table": build_units(records),
        "checks": checks,
        "errors": [redact(error, roots) for error in errors],
        "notes": [
            "Timers cover only plan lookup, JSON encoding/decoding/expansion and "
            "statistics access. No cube construction or append time is reported.",
            "No network is exercised: factored serialisation timing is local sender "
            "encoding and receiver decoding/expansion only.",
            "The raster-access ablation compares ordered and URI-sorted stats reads "
            "with no fact hits, then a labelled mixed points/ordered versus warm "
            "batch/asset pair; opens and reads come from cube.last_io.",
            "The probe is capped at four cells; fresh, cold, warm and bypass "
            "statistics use that fixed probe at every stage.",
            "Every append is untimed and is followed by prior plan-row, prior "
            "statistics-row, catalog-count and missing-combo preservation checks.",
            "Evidence keeps query and fact identities and relocatable source "
            "labels; it contains no absolute source paths.",
        ],
    }
    summary["ok"] = not summary["errors"] and all(checks.values())
    return summary


# --------------------------------------------------------------------------- #
# run
# --------------------------------------------------------------------------- #
def run(spec: dict[str, Any], assets: list[Asset], asset_records: list[dict[str, Any]],
        by_phase: dict[str, list[Asset]], manifest_sha: str,
        out: Path, repeats: int, roots: list[Path | None]) -> int:
    cells = spec["cells"]
    years = spec["years"]
    variables = spec["variables"]
    probes = spec["probe_cells"]
    combos = {(cell, year, variable) for cell in cells
              for year in years for variable in variables}
    query_sha = sha256_json({"cells": list(cells), "years": list(years),
                             "variables": list(variables)})
    probe_sha = sha256_json({"cells": list(probes), "years": list(years),
                             "variables": list(variables)})
    uri_labels = {asset.uri: record["path"]
                  for asset, record in zip(assets, asset_records)}

    out.mkdir(parents=True, exist_ok=False)
    db_path = out / "cube.sqlite"
    errors: list[str] = []
    if len(probes) < MIN_PROBE_CELLS:
        errors.append(f"probe_cells must contain at least {MIN_PROBE_CELLS} cells")
    records: list[dict[str, Any]] = []
    stage_states: dict[str, dict[str, Any]] = {}
    jsonl_path = out / "stages.jsonl"
    log_path = out / "run.log"
    summary_path = out / "summary.json"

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
                                 allow_nan=False, default=_json_default) + "\n")
            raw.flush()

        say(f"dataset: {spec['dataset']}")
        say(f"manifest_sha256: {manifest_sha}")
        say(f"query_sha256: {query_sha}")
        say(f"assets: " + ", ".join(f"{phase}={len(by_phase[phase])}"
                                    for phase in PHASES))
        say(f"cells={len(cells)} probe_cells={len(probes)} "
            f"years={list(years)} variables={list(variables)}")
        say(f"repeats={repeats} stages={list(STAGES)}")

        cube = Cube.create(db_path, cells, mode="shared")
        try:
            base_inserted = cube.append(by_phase["base"])
            base_counts = cube.counts()
            if (base_inserted.get("assets") != len(by_phase["base"])
                    or base_counts["assets"] != len(by_phase["base"])):
                errors.append("base: initial catalog does not contain every base asset")
            prior = run_stage(cube, "base", repeats, cells, years, variables, probes,
                              uri_labels, query_sha, probe_sha, emit, errors)
            stage_states["base"] = prior

            for stage in ("after_same", "after_new"):
                phase = STAGE_PHASE[stage]
                append_record = append_and_verify(
                    cube, stage, phase, by_phase[phase], prior, cells, years,
                    variables, probes, emit, errors)
                current = run_stage(cube, stage, repeats, cells, years, variables,
                                    probes, uri_labels, query_sha, probe_sha,
                                    emit, errors)
                stage_states[stage] = current
                prior = current
            if not any(record["unit"] == "access.paired"
                       and record["crosses_eight_assets"] for record in records):
                errors.append("access ablation: no stage query crossed >8 unique assets")
        finally:
            cube.__exit__(None, None, None)
            try:
                db_path.unlink()
            except FileNotFoundError:
                pass

    summary = build_summary(spec, manifest_sha, asset_records, by_phase, records,
                            stage_states, errors, repeats, query_sha, probe_sha,
                            roots)
    write_json(summary_path, summary)
    return 0 if summary["ok"] else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", required=True, type=Path,
                        help="frozen manifest with base, same and new assets")
    parser.add_argument("--out", required=True, type=Path,
                        help="new evidence directory (must not exist)")
    parser.add_argument("--root", type=Path, default=None,
                        help="optional root for relative source paths")
    parser.add_argument("--repeats", type=int, default=5,
                        help="repeats per measured access unit (default: 5)")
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
    assets, asset_records, by_phase = freeze_sources(spec, manifest_dir, root)
    manifest_sha = sha256_file(manifest)
    roots: list[Path | None] = [root, manifest_dir, args.out, Path.cwd()]
    return run(spec, assets, asset_records, by_phase, manifest_sha, args.out,
               args.repeats, roots)


if __name__ == "__main__":
    sys.exit(main())
