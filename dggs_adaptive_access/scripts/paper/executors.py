"""Native-window executors for the B3/B4/B11/B6/EXACT comparison.

Every read goes through the shared :class:`Reader` so call and pixel counters
match across methods.  A call handles one supplied asset and one band; request
windows are expressed in that asset's native pixel grid.

B6 reads each unique physical block once.  EXACT first coalesces the same
block set into block-aligned rectangles (horizontal maximal runs, fused
vertically only when equal runs are on adjacent rows) and reads each rectangle
once.  Both then scatter intersections from the current read buffer into
pre-allocated result arrays, so no decoded block is retained after its read.
"""
from __future__ import annotations

import time
from collections import defaultdict
from typing import Iterable

import numpy as np

from dggs_aa.blocks import Block, block_window, blocks_of_windows, window_blocks
from dggs_aa.core import Asset, Request, WindowT, win_union
from dggs_aa.reader import Reader

_METHODS = frozenset({"B3", "B4", "B11", "B6", "EXACT"})
_B11_CHUNK = 8

# (req_id, destination rows, destination cols, source rows, source cols)
_Placement = tuple[int, slice, slice, slice, slice]
# (block, request placements with source slices relative to the block)
_ScatterUnit = tuple[WindowT, list[tuple[Block, list[_Placement]]]]


def exact_rectangles(blocks: set[tuple[int, int]]) -> list[tuple[int, int, int, int]]:
    """Coalesce blocks into non-overlapping rectangles on the block grid.

    Coordinates are exclusive end points in block units: ``(br0, bc0, br1,
    bc1)``.  Only horizontal maximal runs are formed; two equal runs are fused
    vertically only when they are on adjacent rows.  No block outside ``blocks``
    is ever added, so gaps and holes remain untouched.
    """
    if not blocks:
        return []

    cols_by_row: dict[int, list[int]] = defaultdict(list)
    for br, bc in blocks:
        cols_by_row[br].append(bc)

    runs_by_row: dict[int, list[tuple[int, int]]] = {}
    for br, cols in cols_by_row.items():
        cols.sort()
        runs: list[tuple[int, int]] = []
        c0 = prev = cols[0]
        for c in cols[1:]:
            if c == prev + 1:
                prev = c
            else:
                runs.append((c0, prev + 1))
                c0 = prev = c
        runs.append((c0, prev + 1))
        runs_by_row[br] = runs

    rectangles: list[tuple[int, int, int, int]] = []
    # (c0, c1) -> [r0, r1] for runs still open in the current row band.
    active: dict[tuple[int, int], list[int]] = {}
    previous_row: int | None = None
    for br in sorted(runs_by_row):
        if previous_row is not None and br != previous_row + 1:
            for (c0, c1), (r0, r1) in active.items():
                rectangles.append((r0, c0, r1, c1))
            active.clear()

        current: set[tuple[int, int]] = set()
        for c0, c1 in runs_by_row[br]:
            key = (c0, c1)
            current.add(key)
            span = active.get(key)
            if span is None:
                active[key] = [br, br + 1]
            else:
                span[1] = br + 1
        for key in list(active):
            if key not in current:
                c0, c1 = key
                r0, r1 = active.pop(key)
                rectangles.append((r0, c0, r1, c1))
        previous_row = br

    for (c0, c1), (r0, r1) in active.items():
        rectangles.append((r0, c0, r1, c1))
    rectangles.sort()
    return rectangles


def _band(requests: list[Request]) -> int:
    if not requests:
        return 1
    band = requests[0].band
    if any(req.band != band for req in requests):
        raise ValueError("requests must share one band for a supplied asset")
    return band


def _placements(
    requests: Iterable[Request], blocks: set[Block], asset: Asset
) -> dict[Block, list[_Placement]]:
    """Map each requested block to the request slices it contributes to."""
    placements: dict[Block, list[_Placement]] = {block: [] for block in blocks}
    for req in requests:
        r0, c0, r1, c1 = req.window
        for block in window_blocks(req.window, asset.block_width, asset.block_height):
            block_placements = placements.get(block)
            if block_placements is None:
                continue
            br0, bc0, br1, bc1 = block_window(block, asset)
            ir0, ic0 = max(r0, br0), max(c0, bc0)
            ir1, ic1 = min(r1, br1), min(c1, bc1)
            if ir1 <= ir0 or ic1 <= ic0:
                continue
            block_placements.append(
                (
                    req.req_id,
                    slice(ir0 - r0, ir1 - r0),
                    slice(ic0 - c0, ic1 - c0),
                    slice(ir0 - br0, ir1 - br0),
                    slice(ic0 - bc0, ic1 - bc0),
                )
            )
    return placements


def _allocate(requests: Iterable[Request], asset: Asset) -> dict[int, np.ndarray]:
    dtype = np.dtype(asset.dtype)
    return {
        req.req_id: np.empty(
            (req.window[2] - req.window[0], req.window[3] - req.window[1]),
            dtype=dtype,
        )
        for req in requests
    }


def _scatter_units(
    units: Iterable[_ScatterUnit],
    requests: list[Request],
    asset: Asset,
    reader: Reader,
    band: int,
) -> tuple[dict[int, np.ndarray], int]:
    """Read each unit once and copy its request intersections into outputs.

    The returned nanosecond count covers allocation and scattering only; reads
    stay in the reader's own ``read_ms`` counter.
    """
    started = time.perf_counter_ns()
    out = _allocate(requests, asset)
    reconstruct_ns = time.perf_counter_ns() - started
    block_width, block_height = asset.block_width, asset.block_height
    for window, blocks in units:
        buffer = reader.read(asset, window, band=band)
        started = time.perf_counter_ns()
        for (br, bc), placements in blocks:
            row_shift = br * block_height - window[0]
            col_shift = bc * block_width - window[1]
            for req_id, dst_rows, dst_cols, src_rows, src_cols in placements:
                out[req_id][dst_rows, dst_cols] = buffer[
                    src_rows.start + row_shift:src_rows.stop + row_shift,
                    src_cols.start + col_shift:src_cols.stop + col_shift,
                ]
        reconstruct_ns += time.perf_counter_ns() - started
    return out, reconstruct_ns


def execute(
    method: str, asset: Asset, requests: list[Request], reader: Reader
) -> tuple[dict[int, np.ndarray], int, int]:
    """Execute ``method`` and return (arrays by req_id, planning_ns, reconstruct_ns)."""
    if method not in _METHODS:
        raise ValueError(f"unknown method: {method}")

    t_plan = time.perf_counter_ns()
    band = _band(requests)
    block_width, block_height = asset.block_width, asset.block_height
    units: list[_ScatterUnit] | None = None
    batches: list[tuple[WindowT, list[Request]]] | None = None
    bounding: WindowT | None = None

    if method == "B4" and requests:
        bounding = requests[0].window
        for req in requests[1:]:
            bounding = win_union(bounding, req.window)
    elif method == "B11":
        order = sorted(
            requests, key=lambda req: (req.window[0], req.window[1], req.req_id)
        )
        batches = []
        for start in range(0, len(order), _B11_CHUNK):
            chunk = order[start:start + _B11_CHUNK]
            window = chunk[0].window
            for req in chunk[1:]:
                window = win_union(window, req.window)
            batches.append((window, chunk))
    elif method in ("B6", "EXACT"):
        blocks = blocks_of_windows((req.window for req in requests), asset) if requests else set()
        per_block = _placements(requests, blocks, asset)
        if method == "B6":
            units = [
                (block_window(block, asset), [(block, per_block[block])])
                for block in sorted(blocks)
            ]
        else:
            units = []
            for br0, bc0, br1, bc1 in exact_rectangles(blocks):
                window = (
                    br0 * block_height,
                    bc0 * block_width,
                    min(br1 * block_height, asset.height),
                    min(bc1 * block_width, asset.width),
                )
                rect_blocks = [
                    ((br, bc), per_block[(br, bc)])
                    for br in range(br0, br1)
                    for bc in range(bc0, bc1)
                ]
                units.append((window, rect_blocks))

    planning_ns = time.perf_counter_ns() - t_plan
    reconstruction_ns = 0

    if method == "B3":
        # The reused dataset returns the requested window directly; no copy.
        out = {req.req_id: reader.read(asset, req.window, band=req.band)
               for req in requests}
    elif method == "B4":
        out = {}
        if requests and bounding is not None:
            buffer = reader.read(asset, bounding, band=band)
            started = time.perf_counter_ns()
            if len(requests) == 1:
                out[requests[0].req_id] = buffer.copy()
            else:
                for req in requests:
                    r0, c0, r1, c1 = req.window
                    out[req.req_id] = buffer[
                        r0 - bounding[0]:r1 - bounding[0],
                        c0 - bounding[1]:c1 - bounding[1],
                    ].copy()
            reconstruction_ns = time.perf_counter_ns() - started
    elif method == "B11":
        out = {}
        assert batches is not None
        for window, chunk in batches:
            buffer = reader.read(asset, window, band=band)
            started = time.perf_counter_ns()
            for req in chunk:
                r0, c0, r1, c1 = req.window
                out[req.req_id] = buffer[
                    r0 - window[0]:r1 - window[0],
                    c0 - window[1]:c1 - window[1],
                ].copy()
            reconstruction_ns += time.perf_counter_ns() - started
    else:
        assert units is not None
        out, reconstruction_ns = _scatter_units(units, requests, asset, reader, band)

    return out, planning_ns, reconstruction_ns
