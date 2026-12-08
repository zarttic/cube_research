#!/usr/bin/env python3
"""Line-delimited JSON worker for native-window cube facts.

The worker owns no catalog.  The coordinator sends explicit
``(asset_id, cell_id, r0, c0, r1, c1)`` rows and receives the native-pixel
valid count and float64 sum for each row.  Raster files are resolved through a
JSON manifest mapping asset IDs to node-local paths; relative manifest paths
are resolved against the manifest file's directory.

Protocol (UTF-8 JSON, one object per input line, one object per output line):

    request   {"rows": [[asset_id, cell_id, r0, c0, r1, c1], ...],
               "access": "ordered" | "asset", "reuse": false}
    grouped   {"groups": [[[asset_id, ...],
                           [[cell_id, r0, c0, r1, c1], ...]], ...],
               "access": "ordered" | "asset", "reuse": false}
    response  {"facts": [[asset_id, cell_id, count, sum], ...],
               "opens": int, "reads": int, "hits": int,
               "wall_ms": float, "open_ms": float, "read_ms": float,
               "reduce_ms": float}

``rows`` and ``groups`` are mutually exclusive.  ``groups`` is the factored
wire plan: each group lists the assets sharing one layout and that layout's
cell windows, and is expanded asset-major (every asset of the group over all
of its windows) before processing.  ``facts`` follows the expanded or given
row order, including repeated rows.  ``access="asset"``
groups the *missing* rows by manifest path with a stable sort; ``"ordered"``
keeps request order.  With ``reuse=true`` facts already in the persistent
in-memory cache (keyed by asset and cell) are answered without I/O and only
missing rows are read; computed facts are then cached.  With ``reuse=false``
the cache is neither read nor written.  ``hits`` counts rows answered from the
fact cache.  Up to eight raster datasets are kept open per request in LRU
order and every dataset is closed before the reply is written.

    control   {"reset": true}  -> {"reset": true}   (clears fact cache only)
    control   {"info": true}   -> {"info": {...}}   (worker build manifest)

Errors are reported as ``{"error": "<type>: <message>"}`` and do not stop the
process.  An unsolicited ``ready`` line is never emitted.
"""
from __future__ import annotations

import argparse
import json
import math
import platform
import sys
from collections import OrderedDict
from pathlib import Path
from time import perf_counter
from typing import Dict, List, Optional, Tuple

import h3
import numpy as np
import pyproj
import rasterio
import shapely
from pyproj import Transformer
from rasterio.features import geometry_mask
from rasterio.windows import Window
from shapely.geometry import Polygon

MAX_OPEN = 8
WORKER_VERSION = 1

Row = List[object]
Fact = Tuple[int, float]


def _manifest_assets(path: Path) -> Dict[str, str]:
    """Load the asset-id -> node-local path mapping named by ``--manifest``."""
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ValueError("cannot read manifest %s: %s" % (path, exc))
    if not isinstance(value, dict):
        raise ValueError("manifest must be a JSON object mapping asset IDs to paths")
    base = path.resolve().parent
    assets: Dict[str, str] = {}
    for asset_id, raw in value.items():
        if not isinstance(asset_id, str) or not asset_id:
            raise ValueError("manifest asset IDs must be non-empty strings")
        if not isinstance(raw, str) or not raw:
            raise ValueError("manifest path for %r must be a non-empty string" % asset_id)
        local = Path(raw)
        if not local.is_absolute():
            local = base / local
        assets[asset_id] = str(local.resolve())
    return assets


def _cell_window(cell_id: object, r0: object, c0: object,
                 r1: object, c1: object) -> Tuple[str, int, int, int, int]:
    if not isinstance(cell_id, str):
        raise ValueError("cell_id must be a string")
    try:
        r0, c0, r1, c1 = int(r0), int(c0), int(r1), int(c1)
    except (TypeError, ValueError):
        raise ValueError("window bounds must be integers")
    if r0 < 0 or c0 < 0 or r1 <= r0 or c1 <= c0:
        raise ValueError("window must satisfy 0 <= r0 < r1 and 0 <= c0 < c1")
    return cell_id, r0, c0, r1, c1


def _window(row: Row) -> Tuple[str, str, int, int, int, int]:
    if not isinstance(row, (list, tuple)) or len(row) != 6:
        raise ValueError("each row must be [asset_id, cell_id, r0, c0, r1, c1]")
    asset_id = row[0]
    if not isinstance(asset_id, str):
        raise ValueError("asset_id must be a string")
    return (asset_id,) + _cell_window(*row[1:])


def _grouped_rows(groups: object) -> List[Row]:
    """Expand [[asset_ids, [[cell, r0, c0, r1, c1], ...]], ...] asset-major."""
    if not isinstance(groups, list):
        raise ValueError("groups must be a list")
    rows: List[Row] = []
    for group in groups:
        if not isinstance(group, (list, tuple)) or len(group) != 2:
            raise ValueError("each group must be [asset_ids, windows]")
        asset_ids, raw_windows = group
        if not isinstance(asset_ids, list) or not asset_ids:
            raise ValueError("group asset_ids must be a non-empty list")
        if not isinstance(raw_windows, list):
            raise ValueError("group windows must be a list")
        windows = []
        for raw in raw_windows:
            if not isinstance(raw, (list, tuple)) or len(raw) != 5:
                raise ValueError("each group window must be [cell_id, r0, c0, r1, c1]")
            windows.append(_cell_window(*raw))
        for asset_id in asset_ids:
            if not isinstance(asset_id, str):
                raise ValueError("group asset IDs must be strings")
            for cell_id, r0, c0, r1, c1 in windows:
                rows.append([asset_id, cell_id, r0, c0, r1, c1])
    return rows


def _info(assets: int) -> dict:
    return {
        "worker": "cube_worker.py",
        "version": WORKER_VERSION,
        "python": platform.python_version(),
        "rasterio": rasterio.__version__,
        "gdal": rasterio.__gdal_version__,
        "h3": h3.__version__,
        "numpy": np.__version__,
        "shapely": shapely.__version__,
        "pyproj": pyproj.__version__,
        "max_open": MAX_OPEN,
        "assets": assets,
    }


class Worker:
    def __init__(self, assets: Dict[str, str]):
        self._assets = assets
        self._facts: Dict[Tuple[str, str], Fact] = {}

    # ------------------------------------------------------------------ #
    # one request
    # ------------------------------------------------------------------ #
    def handle(self, request: object) -> dict:
        if not isinstance(request, dict):
            raise ValueError("request must be a JSON object")
        if request.get("reset") is True:
            self._facts.clear()
            return {"reset": True}
        if request.get("info") is True:
            return {"info": _info(len(self._assets))}

        has_rows = "rows" in request
        has_groups = "groups" in request
        if has_rows == has_groups:
            raise ValueError("request must contain exactly one of rows or groups")
        if has_rows:
            raw_rows = request["rows"]
            if not isinstance(raw_rows, list):
                raise ValueError("rows must be a list")
            rows = [_window(row) for row in raw_rows]
        else:
            rows = _grouped_rows(request["groups"])
        access = request.get("access", "ordered")
        if access not in ("ordered", "asset"):
            raise ValueError("access must be 'ordered' or 'asset'")
        reuse = request.get("reuse", False)
        if not isinstance(reuse, bool):
            raise ValueError("reuse must be a boolean")

        started = perf_counter()
        opens = 0
        reads = 0
        hits = 0
        open_ns = 0
        read_ns = 0
        reduce_ns = 0
        handles: "OrderedDict[str, rasterio.DatasetReader]" = OrderedDict()
        transformers: Dict[object, Transformer] = {}
        polygons: Dict[Tuple[str, object], Polygon] = {}

        # Cache hits are decided before any read, so repeated rows are read in
        # the same cases as Cube.stats and only pre-existing facts count.
        missing: List[Row] = []
        for row in rows:
            key = (row[0], row[1])
            if reuse and key in self._facts:
                hits += 1
            else:
                missing.append(row)
        if access == "asset":
            missing.sort(key=lambda row: self._assets[row[0]])

        computed: Dict[Tuple[str, str], Fact] = {}
        try:
            for row in missing:
                asset_id, cell_id, r0, c0, r1, c1 = row
                try:
                    path = self._assets[asset_id]
                except KeyError:
                    raise KeyError("asset %r is not in the manifest" % asset_id)

                ds = handles.get(path)
                if ds is not None:
                    handles.move_to_end(path)
                else:
                    if len(handles) == MAX_OPEN:
                        handles.popitem(last=False)[1].close()
                    mark = perf_counter()
                    ds = rasterio.open(path)
                    open_ns += perf_counter() - mark
                    opens += 1
                    handles[path] = ds

                key = (cell_id, ds.crs)
                polygon = polygons.get(key)
                mark = perf_counter()
                if polygon is None:
                    transformer = transformers.get(ds.crs)
                    if transformer is None:
                        transformer = Transformer.from_crs(
                            "EPSG:4326", ds.crs, always_xy=True)
                        transformers[ds.crs] = transformer
                    lat, lon = zip(*h3.cell_to_boundary(cell_id))
                    x, y = transformer.transform(lon, lat)
                    polygon = Polygon(zip(x, y))
                    polygons[key] = polygon

                win = Window(c0, r0, c1 - c0, r1 - r0)
                array = ds.read(1, window=win, masked=True)
                mask = geometry_mask(
                    [polygon], out_shape=array.shape,
                    transform=ds.window_transform(win),
                    all_touched=False, invert=True)
                if array.mask is not np.ma.nomask:
                    mask &= ~array.mask
                if np.issubdtype(array.dtype, np.floating):
                    mask &= np.isfinite(array.data)
                read_ns += perf_counter() - mark
                reads += 1

                mark = perf_counter()
                count = int(np.count_nonzero(mask))
                total = float(np.sum(array.data, where=mask, dtype=np.float64))
                if not math.isfinite(total):
                    raise OverflowError("native pixel sum is not finite")
                reduce_ns += perf_counter() - mark
                computed[(asset_id, cell_id)] = (count, total)

            if reuse:
                self._facts.update(computed)
        finally:
            for ds in handles.values():
                ds.close()

        if reuse:
            facts = [[row[0], row[1], *self._facts[(row[0], row[1])]] for row in rows]
        else:
            facts = [[row[0], row[1], *computed[(row[0], row[1])]] for row in rows]
        return {
            "facts": facts,
            "opens": opens,
            "reads": reads,
            "hits": hits,
            "wall_ms": (perf_counter() - started) * 1000.0,
            "open_ms": open_ns * 1000.0,
            "read_ms": read_ns * 1000.0,
            "reduce_ms": reduce_ns * 1000.0,
        }


def _error(exc: BaseException) -> dict:
    return {"error": "%s: %s" % (type(exc).__name__, exc)}


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Line-delimited JSON native-window cube fact worker.")
    parser.add_argument("--manifest", required=True, type=Path,
                        help="JSON object mapping asset IDs to node-local paths")
    args = parser.parse_args(argv)
    worker = Worker(_manifest_assets(args.manifest))

    stdin = sys.stdin.buffer
    stdout = sys.stdout.buffer
    for raw in stdin:
        try:
            line = raw.decode("utf-8").strip()
        except UnicodeDecodeError as exc:
            reply = _error(exc)
        else:
            if not line:
                continue
            try:
                request = json.loads(line)
            except ValueError as exc:
                reply = _error(exc)
            else:
                try:
                    reply = worker.handle(request)
                except Exception as exc:  # one bad request must not stop the run
                    reply = _error(exc)
        stdout.write((json.dumps(reply, ensure_ascii=False,
                                 allow_nan=False, separators=(",", ":")) + "\n").encode("utf-8"))
        stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
