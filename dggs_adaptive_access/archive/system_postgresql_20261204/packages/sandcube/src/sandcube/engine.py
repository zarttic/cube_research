"""Cube engine: catalog + DGGS windows + block-aware access + cell facts.

The engine owns three layers that the research prototype kept separate:

1. ``CubeCatalog`` stores products, immutable slices, scopes, windows and
   additive cell facts.
2. The vendored ``_dggs`` planner/reader decides which native windows to read
   and merges them when that reduces physical block reads.
3. Operators turn the returned native arrays into exact fractional-weight
   facts (continuous), class areas (categorical), zonal totals and transitions.

Only the cells that are actually queried are mapped to windows; the global grid
is never pre-populated. No source raster is resampled or retiled.
"""

from __future__ import annotations

import csv
import json
import os
import threading
import uuid
from pathlib import Path
from time import perf_counter
from typing import Any, Iterable, Sequence

import numpy as np
import pandas as pd
import rasterio
import shapely
from shapely import wkb as shapely_wkb
from shapely.geometry import MultiPolygon, Polygon, mapping

from ._dggs.blocks import window_blocks
from ._dggs.core import Asset, Request, win_area
from ._dggs.methods import run_method
from ._dggs.planner import CostModel
from .catalog import CubeCatalog, METHOD_VERSION, digest_json, now_iso
from .errors import CubeError
from .geo import (area_epsg6933, build_weights, cell_polygon, cell_resolution,
                  check_north_up, conservative_window, footprint_geometry,
                  geometry_from_geojson, geometry_to_geojson, project_geometry)
from .storage import RasterSource, RasterStorage


DEFAULT_SCOPE = "full_cell"
DEFAULT_LIMIT = 512
MAX_REQUESTS = 20000


def _year_from_period(period: str | None) -> int:
    if not period:
        return 0
    text = str(period)
    for size in (4,):
        head = text[:size]
        if head.isdigit():
            return int(head)
    return 0


def _identifier(value: Any, label: str) -> str:
    if not isinstance(value, str) or not 1 <= len(value) <= 128:
        raise CubeError(f"{label} 必须是 1–128 个字符。", code="CUBE_BAD_ID")
    if any(ch not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._:-" for ch in value):
        raise CubeError(f"{label} 含有非法字符。", code="CUBE_BAD_ID")
    return value


class CubeEngine:
    def __init__(self, root: str | Path, *, cache_mib: int = 64, threads: int = 1,
                 memory_budget_mib: int = 512, method: str = "OursV2",
                 max_cells: int = DEFAULT_LIMIT, worker_token: str | None = None,
                 database_url: str | None = None) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.storage = RasterStorage(self.root, os.environ.get("SANDCUBE_HTTP_RASTER_ROOT", ""))
        self.catalog = CubeCatalog(database_url)
        self.cache_mib = int(cache_mib)
        self.threads = int(threads)
        self.memory_budget_mib = int(memory_budget_mib)
        self.method = method
        self.max_cells = int(max_cells)
        self.worker_token = worker_token if worker_token is not None else os.environ.get("SANDCUBE_TOKEN", "")
        self._run_lock = threading.RLock()
        self._weight_cache: dict[tuple, Any] = {}

    # ---------------------------------------------------------------- registration
    def register_product(self, payload: dict) -> dict:
        product_id = _identifier(payload.get("productId") or payload.get("id"), "产品 ID")
        variable = payload.get("variable") or "value"
        if not isinstance(variable, str) or not 1 <= len(variable) <= 64:
            raise CubeError("变量名必须是 1–64 个字符。", code="CUBE_BAD_PRODUCT")
        kind = payload.get("kind") or "continuous"
        spec = payload.get("spec")
        if not isinstance(spec, dict):
            raise CubeError("产品必须声明取值规则 spec。", code="CUBE_BAD_PRODUCT")
        op = spec.get("op") or "band"
        if op not in ("band", "ndvi"):
            raise CubeError("spec.op 目前只支持 band 或 ndvi。", code="CUBE_BAD_PRODUCT")
        classes = payload.get("classes")
        if kind == "categorical":
            if not isinstance(classes, list) or not classes:
                raise CubeError("类别产品必须提供 classes。", code="CUBE_BAD_PRODUCT")
            ids = []
            for item in classes:
                if not isinstance(item, dict) or type(item.get("id")) is not int:
                    raise CubeError("classes 每项必须包含整数 id。", code="CUBE_BAD_PRODUCT")
                ids.append(item["id"])
            if len(set(ids)) != len(ids):
                raise CubeError("classes 的 id 不能重复。", code="CUBE_BAD_PRODUCT")
        self.catalog.put_product(
            product_id=product_id, name=str(payload.get("name") or product_id),
            variable=variable, kind=kind, spec=spec, classes=classes,
            unit=payload.get("unit"),
        )
        product = self.catalog.get_product(product_id)
        assert product is not None
        return product

    def register_slice(self, payload: dict) -> dict:
        product_id = _identifier(payload.get("productId"), "产品 ID")
        product = self.catalog.get_product(product_id)
        if product is None:
            raise CubeError(f"产品不存在：{product_id}", status=404, code="CUBE_PRODUCT_NOT_FOUND")
        slice_id = _identifier(payload.get("sliceId") or payload.get("id"), "切片 ID")
        uri = payload.get("uri")
        if not isinstance(uri, str) or not uri:
            raise CubeError("切片必须提供 GeoTIFF uri。", code="CUBE_BAD_SLICE")
        source = self.storage.identify(uri, payload.get("digest") or "fast")
        period = payload.get("period")
        period = str(period) if period is not None else None
        acquired_at = payload.get("acquiredAt")
        meta, layout, band_map = self._inspect_raster(source)
        layout_id = self._layout_id(layout)
        footprint = footprint_geometry(meta["bounds"], meta["crs"])
        self.catalog.put_layout(
            layout_id=layout_id, crs=meta["crs"], affine=layout["affine"],
            width=layout["width"], height=layout["height"],
            block_width=layout["blockWidth"], block_height=layout["blockHeight"],
            itemsize=meta["itemsize"], bbox=footprint.bounds,
            footprint_wkb=shapely_wkb.dumps(footprint),
        )
        status = self.catalog.put_slice(
            slice_id=slice_id, product_id=product_id, period=period,
            acquired_at=str(acquired_at) if acquired_at is not None else None,
            uri=source.uri, layout_id=layout_id, band_map=band_map, digest=source.digest,
            meta={**meta, "sliceId": slice_id}, replace=bool(payload.get("replace")),
        )
        return {"productId": product_id, "sliceId": slice_id, "status": status,
                "layoutId": layout_id, "digest": source.digest,
                "bands": len(band_map), "period": period}

    @staticmethod
    def _inspect_raster(source: RasterSource) -> tuple[dict, dict, dict]:
        options = {}
        if source.uri.startswith(("http://", "https://")):
            options["GDAL_DISABLE_READDIR_ON_OPEN"] = "EMPTY_DIR"
        try:
            with rasterio.Env(**options), rasterio.open(source.uri) as dataset:
                if dataset.crs is None:
                    raise CubeError("切片缺少坐标系。", code="CUBE_NO_CRS")
                transform = dataset.transform
                affine = check_north_up(transform)
                width, height = int(dataset.width), int(dataset.height)
                block_height, block_width = (int(v) for v in dataset.block_shapes[0])
                descriptions = [str(name or "").strip() for name in dataset.descriptions]
                band_map = {}
                for index, name in enumerate(descriptions, start=1):
                    if name:
                        band_map[name] = index
                        band_map.setdefault(name.upper(), index)
                for index in range(1, dataset.count + 1):
                    band_map.setdefault(f"B{index}", index)
                profile = dataset.profile
                bounds = tuple(float(v) for v in dataset.bounds)
                crs = str(dataset.crs)
        except CubeError:
            raise
        except Exception as error:
            raise CubeError(f"无法读取切片 {source.uri}：{error}", code="CUBE_BAD_SLICE") from error
        itemsize = int(np.dtype(profile.get("dtype", "float32")).itemsize)
        meta = {
            "width": width, "height": height, "count": int(profile.get("count", 1)),
            "dtype": str(profile.get("dtype", "float32")),
            "nodata": float(profile["nodata"]) if profile.get("nodata") is not None else None,
            "driver": str(profile.get("driver", "GTiff")),
            "compression": (str(profile.get("compress")).lower()
                            if profile.get("compress") else None),
            "fileSize": source.size, "bounds": bounds, "crs": crs,
            "itemsize": itemsize,
        }
        layout = {
            "crs": crs, "affine": list(affine),
            "width": width, "height": height,
            "blockWidth": block_width, "blockHeight": block_height,
        }
        return meta, layout, band_map

    @staticmethod
    def _layout_id(layout: dict) -> str:
        return "lay_" + digest_json({
            "crs": layout["crs"],
            "affine": [round(float(v), 9) for v in layout["affine"]],
            "width": layout["width"], "height": layout["height"],
            "blockWidth": layout["blockWidth"], "blockHeight": layout["blockHeight"],
        })[:20]

    def register_scope(self, payload: dict) -> dict:
        scope_id = _identifier(payload.get("scopeId") or payload.get("id"), "范围 ID")
        geometry = geometry_from_geojson(payload.get("geometry"))
        canonical = shapely.to_wkb(shapely.normalize(geometry), hex=False)
        digest = "scp_" + digest_json({"wkb": shapely_wkb.dumps(geometry, hex=True)})[:24]
        area = area_epsg6933(geometry)
        status = self.catalog.put_scope(
            scope_id=scope_id, digest=digest, geometry_wkb=canonical,
            bbox=geometry.bounds, area_m2=area, replace=bool(payload.get("replace")),
        )
        return {"scopeId": scope_id, "status": status, "digest": digest,
                "bbox": list(geometry.bounds), "areaM2": area}

    # --------------------------------------------------------------------------- #
    # planning
    # --------------------------------------------------------------------------- #
    def _scope_geometry(self, scope_id: str | None) -> Polygon | MultiPolygon | None:
        if not scope_id or scope_id == DEFAULT_SCOPE:
            return None
        scope = self.catalog.get_scope(scope_id)
        if scope is None:
            raise CubeError(f"范围不存在：{scope_id}", status=404, code="CUBE_SCOPE_NOT_FOUND")
        return shapely.from_wkb(scope["geometryWkb"])

    def _resolve_slices(self, product_id: str, payload: dict) -> list[dict]:
        slice_ids = payload.get("sliceIds")
        periods = payload.get("periods")
        if slice_ids is not None and (not isinstance(slice_ids, list) or not slice_ids):
            raise CubeError("sliceIds 必须是非空数组。", code="CUBE_BAD_QUERY")
        if periods is not None and (not isinstance(periods, list) or not periods):
            raise CubeError("periods 必须是非空数组。", code="CUBE_BAD_QUERY")
        slices = self.catalog.list_slices(product_id, periods=periods,
                                          slice_ids=slice_ids)
        if not slices:
            raise CubeError("查询没有匹配的切片。", status=404, code="CUBE_NO_SLICES")
        return slices

    @staticmethod
    def _cells(payload: dict, *, limit: int) -> list[str]:
        cells = payload.get("cells")
        if not isinstance(cells, list) or not cells:
            raise CubeError("cells 必须是非空 H3 单元数组。", code="CUBE_BAD_QUERY")
        if len(cells) > limit:
            raise CubeError(f"单次最多处理 {limit} 个格网单元；请分批请求。",
                            status=413, code="CUBE_TOO_MANY_CELLS")
        seen = set()
        out = []
        for cell in cells:
            if not isinstance(cell, str):
                raise CubeError("H3 单元必须是字符串。", code="CUBE_BAD_CELL")
            cell_resolution(cell)
            if cell not in seen:
                seen.add(cell)
                out.append(cell)
        return out

    def _band_index(self, token: Any, band_map: dict, label: str) -> int:
        if token is None:
            return 1
        if type(token) is int:
            index = token
        elif isinstance(token, str) and token.strip().isdigit():
            index = int(token.strip())
        elif isinstance(token, str):
            index = band_map.get(token) or band_map.get(token.upper())
            if index is None:
                raise CubeError(f"切片缺少波段 {token}（{label}）。", code="CUBE_BAD_BAND")
        else:
            raise CubeError(f"无效的波段标识 {token!r}。", code="CUBE_BAD_BAND")
        if index < 1:
            raise CubeError("波段序号必须从 1 开始。", code="CUBE_BAD_BAND")
        return index

    def _band_roles(self, product: dict, slice_row: dict) -> dict[str, int]:
        spec = product["spec"]
        band_map = slice_row["bandMap"]
        if spec.get("op") == "ndvi":
            return {
                "red": self._band_index(spec.get("red", 1), band_map, "red"),
                "nir": self._band_index(spec.get("nir", 2), band_map, "nir"),
            }
        return {"value": self._band_index(spec.get("band", 1), band_map, "value")}

    def _window(self, layout: dict, cell: str, pad: int = 1) -> tuple[int, int, int, int]:
        cached = self.catalog.get_window(layout["id"], cell)
        if cached is not None:
            return cached
        polygon = cell_polygon(cell)
        window = conservative_window(
            polygon, layout["crs"], layout["affine"], layout["width"], layout["height"],
            per_edge=48, pad=pad,
        )
        self.catalog.put_window(layout["id"], cell, cell_resolution(cell), window, pad)
        return window

    def _assets(self, slices: Sequence[dict], layouts: dict | None = None) -> dict[str, Asset]:
        assets: dict[str, Asset] = {}
        for row in slices:
            if layouts is None:
                layout = self.catalog.get_layout(row["layoutId"])
            else:
                layout = layouts.get(row["layoutId"])
            if layout is None:
                raise CubeError(f"切片 {row['id']} 的布局不存在。", code="CUBE_BAD_LAYOUT")
            meta = row["meta"]
            variable = row.get("variable") or ""
            assets[row["id"]] = Asset(
                asset_id=row["id"], variable=variable,
                year=_year_from_period(row["period"]), uri=row["uri"],
                crs=layout["crs"], transform=tuple(layout["affine"]),
                width=layout["width"], height=layout["height"],
                count=int(meta.get("count", 1)), dtype=str(meta.get("dtype", "float32")),
                nodata=meta.get("nodata"),
                block_width=int(layout["blockWidth"]), block_height=int(layout["blockHeight"]),
                compression=meta.get("compression"), driver=str(meta.get("driver", "GTiff")),
                file_size=int(meta.get("fileSize", 0)), bounds=tuple(meta.get("bounds") or (0, 0, 0, 0)),
                scene=row["layoutId"], texture="cube", itemsize=int(layout["itemsize"]),
            )
        return assets

    def _grouped_plan(self, product, slices, cells, scope_geometry):
        """Resolve coverage and native windows once per layout."""
        layout_ids = list(dict.fromkeys(row["layoutId"] for row in slices))
        layouts = [layout for lid in layout_ids if (layout := self.catalog.get_layout(lid)) is not None]
        geometries = [cell_polygon(cell) for cell in cells]
        tree = shapely.STRtree([shapely.from_wkb(layout["footprintWkb"]) for layout in layouts])
        coverage = {layout["id"]: set() for layout in layouts}
        for cell_index, layout_index in tree.query(geometries, predicate="intersects").T.tolist():
            coverage[layouts[layout_index]["id"]].add(cells[cell_index])
        outside_scope = {
            cell for cell, geom in zip(cells, geometries)
            if scope_geometry is not None and geom.intersection(scope_geometry).is_empty
        }
        groups = {}
        for layout in layouts:
            lid = layout["id"]
            windows = {}
            missing = {}
            for cell in cells:
                if cell not in coverage[lid]:
                    missing[cell] = "no_coverage"
                elif cell in outside_scope:
                    missing[cell] = "outside_scope"
                else:
                    try:
                        windows[cell] = self._window(layout, cell)
                    except CubeError as error:
                        missing[cell] = error.code
            groups[lid] = {"layout": layout, "windows": windows, "missing": missing, "slices": []}
        rows = []
        count = 0
        for row in slices:
            group = groups.get(row["layoutId"])
            if group is None:
                continue
            roles = self._band_roles(product, row)
            count += len(group["windows"]) * len(roles)
            if count > MAX_REQUESTS:
                raise CubeError(f"单次请求超过 {MAX_REQUESTS} 个读取请求；请分批。",
                                status=413, code="CUBE_TOO_MANY_REQUESTS")
            group["slices"].append((row, roles))
            rows.append((group, row, roles))
        return groups, rows

    @staticmethod
    def _missing_windows(rows):
        return [{"cellId": cell, "sliceId": row["id"], "reason": reason}
                for group, row, _ in rows for cell, reason in group["missing"].items()]

    @staticmethod
    def _plan_stats(groups):
        result = {"requests": 0, "uniqueBlocks": 0, "windowBlockTouches": 0, "requestedPixels": 0}
        for group in groups.values():
            windows = group["windows"].values()
            layout = group["layout"]
            blocks = [window_blocks(window, layout["blockWidth"], layout["blockHeight"]) for window in windows]
            pixels = sum(win_area(window) for window in windows)
            band_count = sum(len(roles) for _, roles in group["slices"])
            result["requests"] += len(windows) * band_count
            result["uniqueBlocks"] += len(set().union(*blocks)) * len(group["slices"])
            result["windowBlockTouches"] += sum(map(len, blocks)) * band_count
            result["requestedPixels"] += pixels * band_count
        return result

    def plan(self, payload: dict) -> dict:
        product_id = _identifier(payload.get("productId"), "产品 ID")
        product = self.catalog.get_product(product_id)
        if product is None:
            raise CubeError(f"产品不存在：{product_id}", status=404, code="CUBE_PRODUCT_NOT_FOUND")
        cells = self._cells(payload, limit=self.max_cells)
        scope_id = payload.get("scopeId") or DEFAULT_SCOPE
        scope = self._scope_geometry(scope_id)
        slices = self._resolve_slices(product_id, payload)
        plan_format = payload.get("planFormat", "flat")
        if plan_format not in ("flat", "factorized"):
            raise CubeError("planFormat 必须是 flat 或 factorized。", code="CUBE_BAD_QUERY")
        groups, rows = self._grouped_plan(product, slices, cells, scope)
        result = {
            "productId": product_id, "variable": product["variable"], "scopeId": scope_id,
            "cells": len(cells), "slices": len(slices),
            "missing": self._missing_windows(rows), "plan": self._plan_stats(groups), "method": self.method,
        }
        if plan_format == "flat":
            result["records"] = [
                {"cellId": cell, "sliceId": row["id"], "band": band,
                 "role": role, "window": list(window), "uri": row["uri"],
                 "layoutId": row["layoutId"], "worker": row.get("worker")}
                for group, row, roles in rows for cell, window in group["windows"].items()
                for role, band in roles.items()
            ]
        else:
            result["planFormat"] = "factorized"
            result["sliceOrder"] = [row["id"] for _, row, _ in rows]
            result["groups"] = [
                {"layoutId": lid,
                 "windows": [{"cellId": cell, "window": list(window)}
                             for cell, window in group["windows"].items()],
                 "slices": [{"sliceId": row["id"], "period": row["period"], "bands": roles,
                             "uri": row["uri"], "worker": row.get("worker")}
                            for row, roles in group["slices"]]}
                for lid, group in groups.items() if group["windows"]
            ]
        return result

    # ---------------------------------------------------------------- execution
    def _weights(self, layout: dict, cell: str, scope_id: str, scope_geometry, *,
                 window: tuple[int, int, int, int] | None = None):
        key = (layout["id"], cell, scope_id)
        cached = self._weight_cache.get(key)
        if cached is not None:
            return cached
        cell_geom = cell_polygon(cell)
        geometry = cell_geom if scope_geometry is None else cell_geom.intersection(scope_geometry)
        if geometry.is_empty:
            return None
        projected = project_geometry(geometry, "EPSG:4326", layout["crs"])
        if window is None:
            window = self._window(layout, cell)
        weights = build_weights(projected, layout["affine"], window)
        if len(self._weight_cache) > 128:
            self._weight_cache.clear()
        self._weight_cache[key] = weights
        return weights

    def _value_arrays(self, product: dict, slice_row: dict, arrays: dict[str, np.ndarray]):
        spec = product["spec"]
        meta = slice_row["meta"]
        nodata = meta.get("nodata")
        bands = {role: np.asarray(values, dtype=np.float64)
                 for role, values in arrays.items()}
        scale_spec = spec.get("scale")
        offset_spec = spec.get("offset")

        def scale_for(role: str) -> tuple[float, float]:
            scale = scale_spec.get(role, 1.0) if isinstance(scale_spec, dict) else (scale_spec or 1.0)
            offset = offset_spec.get(role, 0.0) if isinstance(offset_spec, dict) else (offset_spec or 0.0)
            return float(scale), float(offset)

        valid = np.ones(next(iter(bands.values())).shape, dtype=bool)
        for role, values in bands.items():
            valid &= np.isfinite(values)
            if nodata is not None:
                valid &= values != float(nodata)
        if spec.get("op") == "ndvi":
            red_scale, red_offset = scale_for("red")
            nir_scale, nir_offset = scale_for("nir")
            red = bands["red"] * red_scale + red_offset
            nir = bands["nir"] * nir_scale + nir_offset
            denominator = nir + red
            valid &= np.abs(denominator) > float(spec.get("minDenominator", 1e-6))
            values = np.zeros_like(red)
            np.divide(nir - red, denominator, out=values, where=valid)
        else:
            scale, offset = scale_for("value")
            values = bands["value"] * scale + offset
        if spec.get("clip"):
            low, high = (float(v) for v in spec["clip"])
            values = np.clip(values, low, high)
        if spec.get("validRange"):
            low, high = (float(v) for v in spec["validRange"])
            valid &= (values >= low) & (values <= high)
        if product["kind"] == "categorical":
            valid &= np.isfinite(values)
        return values, valid

    def _compute_local(self, product: dict, slices: list[dict], cells: list[str],
                       scope_id: str, scope) -> dict:
        """Compute one product's facts for slices that live on this node.

        Nothing is published here; the caller combines local and worker facts
        and publishes them in one transaction.
        """
        groups, rows = self._grouped_plan(product, slices, cells, scope)
        missing = self._missing_windows(rows)
        plan = self._plan_stats(groups)
        if not plan["requests"]:
            return {"facts": [], "missing": missing, "plan": plan, "stats": None}
        cfg = {"execution": {"gdal_cache_mib": self.cache_mib, "threads": self.threads,
                             "memory_budget_mib": self.memory_budget_mib}}
        model = CostModel()
        facts = []
        parts = []
        for group, row, roles in rows:
            layout, windows = group["layout"], group["windows"]
            if not windows:
                continue
            requests = []
            role_ids = {}
            for cell, window in windows.items():
                for role, band in roles.items():
                    offset = len(requests)
                    role_ids[(cell, role)] = offset
                    requests.append(Request(req_id=offset, query_id="cube", cell_id=cell,
                                            asset_id=row["id"], band=band, window=window))
            assets = self._assets([row], {layout["id"]: layout})
            output = run_method(self.method, requests, assets, model, cfg)
            parts.append({
                "totalMs": output.total_ms, "planMs": output.stats.plan_ms,
                "readMs": output.stats.read_ms, "openCalls": output.stats.open_calls,
                "readCalls": output.stats.read_calls, "pixelsRead": output.stats.pixels_read,
                "requiredBlocks": int(output.extra.get("required_unique_blocks", 0)),
                "plannedBlocks": int(output.extra.get("planned_blocks", 0)),
                "chosen": output.extra.get("chosen"),
            })
            for cell, window in windows.items():
                weights = self._weights(layout, cell, scope_id, scope, window=window)
                if weights is None:
                    continue
                arrays = {role: output.arrays[role_ids[(cell, role)]]
                          for role in roles}
                values, valid = self._value_arrays(product, row, arrays)
                if product["kind"] == "categorical":
                    class_ids = [int(item["id"]) for item in product["classes"] or []]
                    index_of = {class_id: index for index, class_id in enumerate(class_ids)}
                    classes = np.full(values.shape, -1, dtype=np.int32)
                    for class_id, index in index_of.items():
                        classes[values == class_id] = index
                    valid = valid & (classes >= 0)
                    totals = weights.class_weights(classes, valid, len(class_ids))
                    class_area = {str(class_id): float(total) * weights.pixel_area_m2
                                  for class_id, total in zip(class_ids, totals)}
                    weight_sum = float(totals.sum())
                    value_sum = None
                    min_value = max_value = None
                    rows_b, cols_b = weights.boundary_rows, weights.boundary_cols
                    pixel_count = int(np.count_nonzero(valid & weights.center))
                    if len(rows_b):
                        outside = valid[rows_b, cols_b] & ~weights.center[rows_b, cols_b]
                        pixel_count += int(np.count_nonzero(outside))
                    state = "ok" if weight_sum > 0 else "empty"
                else:
                    weight_sum, value_sum, pixel_count = weights.accumulate(values, valid)
                    class_area = None
                    state = "ok" if weight_sum > 0 else "empty"
                    if np.any(valid):
                        min_value = float(np.nanmin(values[valid]))
                        max_value = float(np.nanmax(values[valid]))
                    else:
                        min_value = max_value = None
                facts.append({
                    "productId": product["id"], "sliceId": row["id"],
                    "variable": product["variable"], "period": row["period"],
                    "cellId": cell, "resolution": cell_resolution(cell),
                    "scopeId": scope_id, "state": state,
                    "totalAreaM2": weights.geometry_area_m2,
                    "validAreaM2": weight_sum * weights.pixel_area_m2,
                    "weightSum": weight_sum,
                    "sumValueWeight": value_sum,
                    "mean": (value_sum / weight_sum) if (value_sum is not None and weight_sum > 0) else None,
                    "pixelCount": pixel_count,
                    "classAreaM2": class_area,
                    "minValue": min_value, "maxValue": max_value,
                    "geometryAreaM2": weights.geometry_area_m2,
                    "coverageError": weights.coverage_error,
                    "worker": row.get("worker"),
                    "runId": None, "computedAt": now_iso(),
                })
        stats = self._merge_stats(parts)
        stats["chosen"] = [decision for part in parts for decision in part.get("chosen") or ()]
        return {"facts": facts, "missing": missing, "plan": plan, "stats": stats}

    @staticmethod
    def _merge_stats(parts: list[dict]) -> dict:
        keys = ("totalMs", "planMs", "readMs", "openCalls", "readCalls", "pixelsRead",
                "requiredBlocks", "plannedBlocks")
        merged = {key: sum(float(part.get(key) or 0) for part in parts) for key in keys}
        merged["chosen"] = [part.get("chosen") for part in parts if part.get("chosen")]
        return merged

    def stats(self, payload: dict) -> dict:
        product_id = _identifier(payload.get("productId"), "产品 ID")
        product = self.catalog.get_product(product_id)
        if product is None:
            raise CubeError(f"产品不存在：{product_id}", status=404, code="CUBE_PRODUCT_NOT_FOUND")
        cells = self._cells(payload, limit=self.max_cells)
        scope_id = payload.get("scopeId") or DEFAULT_SCOPE
        scope = self._scope_geometry(scope_id)
        slices = self._resolve_slices(product_id, payload)
        materialize = bool(payload.get("materialize", True))
        slice_ids = [row["id"] for row in slices]

        if not materialize:
            facts = self.catalog.query_facts(product_id=product_id, scope_id=scope_id,
                                             cells=cells, slice_ids=slice_ids)
            present = {(fact["sliceId"], fact["cellId"]) for fact in facts}
            missing = [{"cellId": cell, "sliceId": slice_id, "reason": "not_materialized"}
                       for slice_id in slice_ids for cell in cells
                       if (slice_id, cell) not in present]
            return {"productId": product_id, "variable": product["variable"],
                    "scopeId": scope_id, "facts": facts, "missing": missing,
                    "plan": None, "run": None, "method": self.method}

        with self._run_lock:
            run = {"id": "run_" + uuid.uuid4().hex, "kind": "cell_stats", "createdAt": now_iso(),
                   "request": {"productId": product_id, "cells": cells,
                               "sliceIds": slice_ids, "scopeId": scope_id}}
            local_slices = [row for row in slices if not row.get("worker")]
            groups: dict[str, list[dict]] = {}
            for row in slices:
                worker = row.get("worker")
                if worker:
                    groups.setdefault(str(worker), []).append(row)
            facts: list[dict] = []
            missing: list[dict] = []
            plan_parts: list[dict] = []
            stats_parts: list[dict] = []
            remote_runs: list[dict] = []
            scope_payload = None
            if scope is not None:
                scope_row = self.catalog.get_scope(scope_id)
                if scope_row is not None:
                    scope_payload = {"scopeId": scope_id,
                                     "geometry": mapping(shapely.from_wkb(scope_row["geometryWkb"]))}
            try:
                if local_slices:
                    local = self._compute_local(product, local_slices, cells, scope_id, scope)
                    for fact in local["facts"]:
                        fact["runId"] = run["id"]
                    facts.extend(local["facts"])
                    missing.extend(local["missing"])
                    plan_parts.append(local["plan"])
                    if local["stats"]:
                        stats_parts.append(local["stats"])
                for worker, group in groups.items():
                    from .worker_client import WorkerClient

                    client = WorkerClient(worker, token=self.worker_token)
                    try:
                        if scope_payload is not None:
                            client.put_scope(scope_payload)
                        rpc_start = perf_counter()
                        response = client.stats({
                            "productId": product_id,
                            "sliceIds": [row["id"] for row in group],
                            "cells": cells, "scopeId": scope_id, "materialize": True,
                        })
                        rpc_ms = (perf_counter() - rpc_start) * 1000
                    finally:
                        client.close()
                    remote_facts = response.get("facts", [])
                    for fact in remote_facts:
                        fact["worker"] = worker
                        fact["runId"] = run["id"]
                    facts.extend(remote_facts)
                    missing.extend(response.get("missing", []))
                    plan_parts.append(response.get("plan") or {"worker": worker})
                    if response.get("run", {}).get("stats"):
                        stats_parts.append(response["run"]["stats"])
                    remote_runs.append({"worker": worker, "rpcMs": rpc_ms, "run": response.get("run")})
            except Exception as error:
                if isinstance(error, CubeError):
                    raise
                self.catalog.fail_run(run, f"{type(error).__name__}: {error}")
                raise CubeError(f"分布式格网执行失败：{error}", status=502,
                                code="CUBE_WORKER_FAILED") from error

            stats = self._merge_stats(stats_parts)
            merged_plan = {"requests": sum(int(part.get("requests") or 0) for part in plan_parts),
                           "uniqueBlocks": sum(int(part.get("uniqueBlocks") or 0) for part in plan_parts),
                           "windowBlockTouches": sum(int(part.get("windowBlockTouches") or 0)
                                                     for part in plan_parts),
                           "requestedPixels": sum(int(part.get("requestedPixels") or 0)
                                                  for part in plan_parts),
                           "parts": plan_parts}
            if remote_runs or groups:
                stats["remoteRuns"] = remote_runs
            self.catalog.publish_facts(facts, {**run, "stats": stats})
            return {"productId": product_id, "variable": product["variable"],
                    "scopeId": scope_id, "facts": facts, "missing": missing,
                    "plan": merged_plan,
                    "run": {"id": run["id"], "status": "SUCCEEDED", "stats": stats},
                    "method": self.method}

    def series(self, payload: dict) -> dict:
        product_id = _identifier(payload.get("productId"), "产品 ID")
        product = self.catalog.get_product(product_id)
        if product is None:
            raise CubeError(f"产品不存在：{product_id}", status=404, code="CUBE_PRODUCT_NOT_FOUND")
        cells = self._cells(payload, limit=self.max_cells)
        scope_id = payload.get("scopeId") or DEFAULT_SCOPE
        self._scope_geometry(scope_id)
        slices = self._resolve_slices(product_id, payload)
        materialize = bool(payload.get("materialize", True))
        facts = self.catalog.query_facts(product_id=product_id, scope_id=scope_id,
                                         cells=cells, slice_ids=[row["id"] for row in slices])
        present = {(fact["sliceId"], fact["cellId"]) for fact in facts}
        missing_pairs = [(row, cell) for row in slices for cell in cells
                         if (row["id"], cell) not in present]
        run = None
        if missing_pairs and materialize:
            response = self.stats({**payload, "materialize": True})
            facts = response["facts"]
            run = response["run"]
            present = {(fact["sliceId"], fact["cellId"]) for fact in facts}
            missing_pairs = [(row, cell) for row, cell in missing_pairs
                             if (row["id"], cell) not in present]
        by_cell: dict[str, list[dict]] = {cell: [] for cell in cells}
        for fact in facts:
            by_cell.setdefault(fact["cellId"], []).append(fact)
        order = {row["id"]: index for index, row in enumerate(slices)}
        for items in by_cell.values():
            items.sort(key=lambda fact: (order.get(fact["sliceId"], 10**9), fact["sliceId"]))
        return {"productId": product_id, "variable": product["variable"],
                "scopeId": scope_id,
                "series": [{"cellId": cell, "points": by_cell.get(cell, [])} for cell in cells],
                "missing": [{"cellId": cell, "sliceId": row["id"]} for row, cell in missing_pairs],
                "run": run}

    # ---------------------------------------------------------------- zonal / transition
    def zonal(self, payload: dict) -> dict:
        product_id = _identifier(payload.get("productId"), "产品 ID")
        product = self.catalog.get_product(product_id)
        if product is None:
            raise CubeError(f"产品不存在：{product_id}", status=404, code="CUBE_PRODUCT_NOT_FOUND")
        geometry_ll = geometry_from_geojson(payload.get("geometry"))
        slices = self._resolve_slices(product_id, payload)
        if any(row.get("worker") for row in slices):
            raise CubeError("分布式分区统计暂未实现；请在单个计算节点上查询。",
                            status=501, code="CUBE_DISTRIBUTED_UNSUPPORTED")
        results = []
        for row in slices:
            layout = self.catalog.get_layout(row["layoutId"])
            if layout is None:
                continue
            footprint = shapely.from_wkb(layout["footprintWkb"])
            if not footprint.intersects(geometry_ll):
                results.append({"sliceId": row["id"], "state": "no_coverage", "mean": None})
                continue
            window = conservative_window(geometry_ll, layout["crs"], layout["affine"],
                                          layout["width"], layout["height"], per_edge=32)
            projected = project_geometry(geometry_ll, "EPSG:4326", layout["crs"])
            weights = build_weights(projected, layout["affine"], window)
            roles = self._band_roles(product, row)
            requests = [Request(req_id=index, query_id="zonal", cell_id="@zonal", asset_id=row["id"],
                                band=band, window=window)
                        for index, band in enumerate(roles.values())]
            assets = self._assets([row])
            cfg = {"execution": {"gdal_cache_mib": self.cache_mib, "threads": self.threads,
                                 "memory_budget_mib": self.memory_budget_mib}}
            output = run_method(self.method, requests, assets, CostModel(), cfg)
            arrays = {}
            for index, role in enumerate(roles):
                arrays[role] = output.arrays[index]
            values, valid = self._value_arrays(product, row, arrays)
            if product["kind"] == "categorical":
                class_ids = [int(item["id"]) for item in product["classes"] or []]
                classes = np.full(values.shape, -1, dtype=np.int32)
                for index, class_id in enumerate(class_ids):
                    classes[values == class_id] = index
                valid = valid & (classes >= 0)
                totals = weights.class_weights(classes, valid, len(class_ids))
                results.append({
                    "sliceId": row["id"], "period": row["period"], "state": "ok",
                    "totalAreaM2": weights.geometry_area_m2,
                    "validAreaM2": float(totals.sum()) * weights.pixel_area_m2,
                    "classAreaM2": {str(class_id): float(total) * weights.pixel_area_m2
                                    for class_id, total in zip(class_ids, totals)},
                })
            else:
                weight_sum, value_sum, pixel_count = weights.accumulate(values, valid)
                results.append({
                    "sliceId": row["id"], "period": row["period"],
                    "state": "ok" if weight_sum > 0 else "empty",
                    "totalAreaM2": weights.geometry_area_m2,
                    "validAreaM2": weight_sum * weights.pixel_area_m2,
                    "mean": (value_sum / weight_sum) if weight_sum > 0 else None,
                    "pixelCount": pixel_count,
                })
        return {"productId": product_id, "variable": product["variable"], "results": results}

    def transition(self, payload: dict) -> dict:
        from_id = _identifier(payload.get("fromProductId"), "起始产品 ID")
        to_id = _identifier(payload.get("toProductId"), "目标产品 ID")
        from_product = self.catalog.get_product(from_id)
        to_product = self.catalog.get_product(to_id)
        if from_product is None or to_product is None:
            raise CubeError("过渡产品的起点或终点不存在。", status=404, code="CUBE_PRODUCT_NOT_FOUND")
        if from_product["kind"] != "categorical" or to_product["kind"] != "categorical":
            raise CubeError("转移矩阵要求两个产品都是类别产品。", code="CUBE_NOT_CATEGORICAL")
        def one_slice(product_id: str, period_key: str, slice_key: str) -> dict:
            slice_id = payload.get(slice_key)
            period = payload.get(period_key)
            slices = self.catalog.list_slices(product_id, periods=[str(period)] if period is not None else None,
                                              slice_ids=[slice_id] if slice_id is not None else None)
            if len(slices) != 1:
                raise CubeError("转移矩阵必须为起点/终点各指定一个切片（sliceIds 或 periods）。",
                                code="CUBE_BAD_TRANSITION")
            return slices[0]
        from_slice = one_slice(from_id, "fromPeriod", "fromSliceId")
        to_slice = one_slice(to_id, "toPeriod", "toSliceId")
        if from_slice.get("worker") or to_slice.get("worker"):
            raise CubeError("分布式类别转移暂未实现；请在两期切片所在同一节点查询。",
                            status=501, code="CUBE_DISTRIBUTED_UNSUPPORTED")
        if from_slice["layoutId"] != to_slice["layoutId"]:
            raise CubeError(
                "两期类别产品不在同一像元布局上；当前版本不做重采样配准，请先统一导出网格。",
                code="CUBE_ALIGNMENT_UNSUPPORTED",
            )
        layout = self.catalog.get_layout(from_slice["layoutId"])
        assert layout is not None
        scope_id = payload.get("scopeId") or DEFAULT_SCOPE
        scope = self._scope_geometry(scope_id)
        geometry = payload.get("geometry")
        if geometry is not None:
            geometry_ll = geometry_from_geojson(geometry)
            window = conservative_window(geometry_ll, layout["crs"], layout["affine"],
                                          layout["width"], layout["height"], per_edge=32)
            weights = build_weights(project_geometry(geometry_ll, "EPSG:4326", layout["crs"]),
                                    layout["affine"], window)
            cells = ["@zonal"]
            windows = {"@zonal": window}
            weight_by_cell = {"@zonal": weights}
        else:
            cells = self._cells(payload, limit=self.max_cells)
            windows, weight_by_cell = {}, {}
            for cell in cells:
                window = self._window(layout, cell)
                weights = self._weights(layout, cell, scope_id, scope)
                if weights is None:
                    continue
                windows[cell] = window
                weight_by_cell[cell] = weights
            if not windows:
                raise CubeError("没有落在范围内的格网单元。", code="CUBE_EMPTY_SELECTION")
        class_ids = [int(item["id"]) for item in from_product["classes"] or []]
        targets = [int(item["id"]) for item in to_product["classes"] or []]
        from_band = self._band_index(from_product["spec"].get("band", 1), from_slice["bandMap"], "value")
        to_band = self._band_index(to_product["spec"].get("band", 1), to_slice["bandMap"], "value")
        requests = []
        for index, cell in enumerate(windows):
            window = windows[cell]
            requests.append(Request(req_id=index * 2, query_id="transition", cell_id=cell,
                                    asset_id=from_slice["id"], band=from_band, window=window))
            requests.append(Request(req_id=index * 2 + 1, query_id="transition", cell_id=cell,
                                    asset_id=to_slice["id"], band=to_band, window=window))
        assets = self._assets([from_slice, to_slice])
        cfg = {"execution": {"gdal_cache_mib": self.cache_mib, "threads": self.threads,
                             "memory_budget_mib": self.memory_budget_mib}}
        output = run_method(self.method, requests, assets, CostModel(), cfg)
        from_index = {class_id: i for i, class_id in enumerate(class_ids)}
        to_index = {class_id: i for i, class_id in enumerate(targets)}
        matrix = np.zeros((len(class_ids), len(targets)), dtype=np.float64)
        per_cell = []
        for index, cell in enumerate(windows):
            weights = weight_by_cell[cell]
            before = output.arrays[index * 2]
            after = output.arrays[index * 2 + 1]
            valid = np.isfinite(before) & np.isfinite(after)
            nodata_before = from_slice["meta"].get("nodata")
            nodata_after = to_slice["meta"].get("nodata")
            if nodata_before is not None:
                valid &= before != nodata_before
            if nodata_after is not None:
                valid &= after != nodata_after
            pair = np.full(before.shape, -1, dtype=np.int64)
            for class_id, row_index in from_index.items():
                for target_id, col_index in to_index.items():
                    pair[(before == class_id) & (after == target_id)] = row_index * len(targets) + col_index
            valid &= pair >= 0
            totals = np.bincount(pair[weights.center & valid],
                                 minlength=len(class_ids) * len(targets)).astype(np.float64)
            if len(weights.boundary_rows):
                rows, cols = weights.boundary_rows, weights.boundary_cols
                ok = valid[rows, cols] & (pair[rows, cols] >= 0)
                bins = pair[rows[ok], cols[ok]]
                np.add.at(totals, bins, weights.boundary_weights[ok])
                centred = weights.center[rows[ok], cols[ok]]
                np.add.at(totals, bins[centred], -1.0)
            totals = totals.reshape(len(class_ids), len(targets)) * weights.pixel_area_m2
            matrix += totals
            per_cell.append({"cellId": cell, "validAreaM2": float(totals.sum()),
                             "matrix": totals.tolist()})
        return {
            "from": {"productId": from_id, "sliceId": from_slice["id"], "period": from_slice["period"]},
            "to": {"productId": to_id, "sliceId": to_slice["id"], "period": to_slice["period"]},
            "classOrder": {"from": class_ids, "to": targets},
            "layoutId": layout["id"], "cells": len(windows),
            "commonValidAreaM2": float(matrix.sum()),
            "matrix": [{"fromClassId": from_id_, "toClassId": to_id_,
                        "areaM2": float(matrix[i, j])}
                       for i, from_id_ in enumerate(class_ids)
                       for j, to_id_ in enumerate(targets)],
            "perCell": per_cell,
        }

    # ---------------------------------------------------------------- coverage
    def coverage_series(self, payload: dict) -> dict:
        """Slice footprints covering a region, without reading a single pixel.

        Coverage is the intersection of each immutable slice footprint with the
        requested region on EPSG:6933. Overlapping scenes are returned as
        separate candidates; the caller decides whether a unique mosaic exists.
        """
        geometry = geometry_from_geojson(payload.get("geometry") or payload.get("aoi"))
        region_aea = project_geometry(geometry, "EPSG:4326", "EPSG:6933")
        region_area = float(region_aea.area)
        if region_area <= 0:
            raise CubeError("区域面积无效。", code="CUBE_BAD_GEOMETRY")
        variable = payload.get("variable")
        product_ids = payload.get("productIds")
        if product_ids is not None:
            if not isinstance(product_ids, list) or not product_ids:
                raise CubeError("productIds 必须是非空数组。", code="CUBE_BAD_QUERY")
            products = [p for pid in product_ids
                        if (p := self.catalog.get_product(str(pid))) is not None]
        else:
            products = self.catalog.list_products()
        if variable:
            products = [p for p in products if p["variable"] == variable]
        start = payload.get("startPeriod")
        end = payload.get("endPeriod")
        items = []
        for product in products:
            for row in self.catalog.list_slices(product["id"]):
                period = row.get("period")
                if start is not None and period is not None and str(period) < str(start):
                    continue
                if end is not None and period is not None and str(period) > str(end):
                    continue
                layout = self.catalog.get_layout(row["layoutId"])
                if layout is None:
                    continue
                footprint = shapely.from_wkb(layout["footprintWkb"])
                if not footprint.intersects(geometry):
                    continue
                intersection = footprint.intersection(geometry)
                if intersection.is_empty:
                    continue
                coverage = float(project_geometry(intersection, "EPSG:4326", "EPSG:6933").area) / region_area
                if coverage <= 0:
                    continue
                items.append({
                    "productId": product["id"], "datasetId": None,
                    "variable": product["variable"], "sliceId": row["id"],
                    "period": period, "coverage": min(1.0, coverage),
                    "bbox": list(footprint.bounds), "uri": row["uri"],
                    "worker": row.get("worker"), "layoutId": row["layoutId"],
                })
        items.sort(key=lambda item: (str(item["period"] or ""), item["productId"], -item["coverage"]))
        return {
            "region": {"geometry": mapping(geometry), "bbox": list(geometry.bounds),
                       "areaM2": region_area},
            "items": items[:5000],
            "truncated": len(items) > 5000,
        }

    # ---------------------------------------------------------------- export / health
    def export_dataset(self, directory: str | Path, resolution: int = 8) -> dict:
        out = Path(directory)
        out.mkdir(parents=True, exist_ok=True)
        products = {row["id"]: row for row in self.catalog.list_products()}
        with self.catalog.connect() as db:
            slices = db.execute("SELECT * FROM slices ORDER BY id").fetchall()
            layouts = {row["id"]: row for row in db.execute("SELECT * FROM layouts").fetchall()}
            windows = db.execute(
                "SELECT * FROM windows WHERE resolution=? ORDER BY layout_id, cell_id",
                (int(resolution),),
            ).fetchall()
        assets = []
        for row in slices:
            product = products.get(row["product_id"])
            if product is None:
                continue
            meta = json.loads(row["meta_json"])
            layout = layouts[row["layout_id"]]
            asset = Asset(
                asset_id=row["id"], variable=product["variable"],
                year=_year_from_period(row["period"]), uri=row["uri"],
                crs=layout["crs"], transform=tuple(json.loads(layout["affine_json"])),
                width=layout["width"], height=layout["height"],
                count=int(meta.get("count", 1)), dtype=str(meta.get("dtype", "float32")),
                nodata=meta.get("nodata"),
                block_width=layout["block_width"], block_height=layout["block_height"],
                compression=meta.get("compression"), driver=str(meta.get("driver", "GTiff")),
                file_size=int(meta.get("fileSize", 0)), bounds=tuple(meta.get("bounds") or (0, 0, 0, 0)),
                scene=row["layout_id"], texture=product["id"], itemsize=int(layout["itemsize"]),
            )
            assets.append(asset)
        with (out / "assets.csv").open("w", newline="", encoding="utf-8") as stream:
            writer = csv.DictWriter(stream, fieldnames=list(Asset.__dataclass_fields__))
            writer.writeheader()
            for asset in assets:
                writer.writerow(asset.to_row())
        layout_rows = [{
            "layout_id": row["id"], "crs": row["crs"],
            "affine": json.loads(row["affine_json"]),
            "width": row["width"], "height": row["height"],
            "block_width": row["block_width"], "block_height": row["block_height"],
            "bbox": json.loads(row["bbox_json"]),
            "footprint_wkb": bytes(row["footprint_wkb"]),
        } for row in layouts.values()]
        pd.DataFrame(layout_rows).to_parquet(out / "layouts.parquet", index=False)
        pd.DataFrame([{
            "cell_id": row["cell_id"], "layout_id": row["layout_id"],
            "r0": row["r0"], "c0": row["c0"], "r1": row["r1"], "c1": row["c1"],
        } for row in windows]).to_parquet(out / f"cell_layout_r{resolution}.parquet", index=False)
        summary = {"products": len(products), "slices": len(assets),
                   "layouts": len(layouts), "windows": len(windows),
                   "resolution": int(resolution)}
        (out / "dataset_summary.json").write_text(
            json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        return summary

    def health(self) -> dict:
        return {"ok": True, "root": str(self.root), "method": self.method,
                "storage": "postgresql", "rasterFormat": "COG",
                "limits": {"maxCells": self.max_cells, "maxRequests": MAX_REQUESTS},
                "counts": self.catalog.counts()}
