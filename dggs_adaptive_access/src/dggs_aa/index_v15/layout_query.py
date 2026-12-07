"""Shared-layout range index for native S2 and H3 cell queries."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable

import numpy as np
from pyroaring import BitMap
from shapely import STRtree

from .adapters.base import GridAdapter


def conservative_cover(adapter: GridAdapter, geometry, level: int) -> list[str]:
    """Cover with a conservative candidate set for planar exact filtering.

    S2's polygon cover follows spherical edges, while the catalog geometry
    uses straight longitude/latitude edges. A padded latitude/longitude
    rectangle also admits cells along those planar edges.
    """
    if adapter.name != "s2" or geometry.is_empty:
        return adapter.cover(geometry, level)
    import s2geometry as s2

    west, south, east, north = geometry.bounds
    if east - west >= 180:
        raise ValueError("Split S2 candidate geometries at the antimeridian before indexing")
    middle = adapter.cell_for_point((west + east) / 2, (south + north) / 2, level)
    pad = max(1e-8, 2 * (adapter.cell_area_km2(middle) ** 0.5) / 111)
    rectangle = s2.S2LatLngRect.FromPointPair(
        s2.S2LatLng.FromDegrees(max(-90, south - pad), west - pad),
        s2.S2LatLng.FromDegrees(min(90, north + pad), east + pad),
    )
    coverer = s2.S2RegionCoverer()
    coverer.set_fixed_level(level)
    coverer.set_max_cells(10 ** 9)
    return [str(int(cell.id())) for cell in coverer.GetCovering(rectangle)]


class CellRanges:
    """Encode logical subtrees as half-open intervals of target-level keys."""

    def __init__(self, adapter: GridAdapter, level: int):
        if adapter.name not in {"h3", "s2"} or not 0 <= level <= adapter.max_level:
            raise ValueError(f"Unsupported range index grid or level: {adapter.name}/{level}")
        self.adapter = adapter
        self.level = level

    def interval(self, cell: str) -> tuple[int, int]:
        level = self.adapter.level(cell)
        if level > self.level:
            cell = self.adapter.parent(cell, self.level)
            level = self.level
        key = self.adapter.sort_key(cell)
        if self.adapter.name == "s2":
            radius = 1 << (2 * (30 - level))
            shift = 2 * (30 - self.level) + 1
            return (key - radius) >> shift, ((key + radius - 1) >> shift) + 1
        prefix = (key & ((1 << 52) - 1)) >> (3 * (15 - level))
        shift = 3 * (self.level - level)
        return prefix << shift, (prefix + 1) << shift

    def merged(self, cells: Iterable[str]) -> list[tuple[int, int]]:
        merged: list[tuple[int, int]] = []
        for start, stop in sorted(self.interval(cell) for cell in cells):
            if not merged or merged[-1][1] < start:
                merged.append((start, stop))
            elif merged[-1][1] < stop:
                merged[-1] = (merged[-1][0], stop)
        return merged


class LayoutRangeIndex:
    """Store each layout cover once and search only eligible layout ranges."""

    def __init__(self, ranges: CellRanges, covers: dict[int, list[str]], n_layouts: int):
        self.ranges = ranges
        self.offsets = np.zeros(n_layouts + 1, dtype=np.int64)
        intervals = []
        for layout in range(n_layouts):
            intervals.extend(ranges.merged(covers.get(layout, ())))
            self.offsets[layout + 1] = len(intervals)
        data = np.asarray(intervals, dtype=np.uint64).reshape(-1, 2)
        self.starts = np.ascontiguousarray(data[:, 0])
        self.stops = np.ascontiguousarray(data[:, 1])
        self.owners = np.repeat(np.arange(n_layouts, dtype=np.uint32), np.diff(self.offsets))

    def index_bytes(self) -> int:
        return sum(array.nbytes for array in (self.offsets, self.starts, self.stops, self.owners))

    def query_union(self, cells: Iterable[str], eligible: BitMap) -> BitMap:
        positions = self._matching_ranges(self.ranges.merged(cells), eligible)
        return BitMap(self.owners[positions].tolist())

    def query_pairs(self, cells: list[str], eligible: BitMap) -> dict[str, BitMap]:
        leaves = set(self.ranges.adapter.expand_to_level(cells, self.ranges.level))
        ordered = sorted((self.ranges.interval(cell)[0], cell) for cell in leaves)
        if not ordered:
            return {}
        keys = np.fromiter((key for key, _ in ordered), dtype=np.uint64, count=len(ordered))
        positions = self._matching_ranges(self.ranges.merged(cells), eligible)
        starts = np.searchsorted(keys, self.starts[positions])
        stops = np.searchsorted(keys, self.stops[positions])
        pairs: dict[str, BitMap] = {}
        for owner, first, last in zip(self.owners[positions].tolist(), starts.tolist(), stops.tolist()):
            for index in range(first, last):
                cell = ordered[index][1]
                if cell not in pairs:
                    pairs[cell] = BitMap()
                pairs[cell].add(owner)
        return pairs

    def _matching_ranges(self, intervals: list[tuple[int, int]], eligible: BitMap) -> np.ndarray:
        if not eligible or not intervals:
            return np.empty(0, dtype=np.intp)
        allowed = np.fromiter(eligible, dtype=np.intp, count=len(eligible))
        lengths = self.offsets[allowed + 1] - self.offsets[allowed]
        n_eligible = int(lengths.sum())
        if n_eligible < len(self.owners) // 2:
            positions = np.repeat(self.offsets[allowed], lengths)
            starts = np.cumsum(lengths) - lengths
            positions += np.arange(n_eligible, dtype=np.intp) - np.repeat(starts, lengths)
        else:
            positions = np.arange(len(self.owners), dtype=np.intp)
        starts, stops = np.asarray(intervals, dtype=np.uint64).T
        # The first query interval whose end is after a posting's start
        # overlaps unless its own start is at or beyond the posting's end.
        next_range = np.searchsorted(stops, self.starts[positions], side="right")
        intersects = (next_range < len(starts)) & (
            starts[np.minimum(next_range, len(starts) - 1)] < self.stops[positions]
        )
        hits = positions[intersects]
        if n_eligible != len(self.owners) and len(positions) == len(self.owners):
            hits = hits[np.isin(self.owners[hits], allowed)]
        return hits


@dataclass(frozen=True)
class LayoutPlanGroup:
    layout: int
    cells: tuple[str, ...]
    asset_rows: tuple[int, ...]


def group_plan(pairs: dict[str, BitMap], asset_index, years, variables) -> list[LayoutPlanGroup]:
    """Build the plan from cell–layout associations and exact asset rows."""
    cells_by_layout: dict[int, list[str]] = {}
    for cell, layouts in sorted(pairs.items()):
        for lid in layouts:
            cells_by_layout.setdefault(lid, []).append(cell)
    eligible_rows = asset_index.expand(BitMap(cells_by_layout), years, variables)
    rows_by_layout: dict[int, list[int]] = {}
    for row in eligible_rows.tolist():
        rows_by_layout.setdefault(int(asset_index.layout_idx[row]), []).append(row)
    return [LayoutPlanGroup(lid, tuple(cells_by_layout[lid]), tuple(rows))
            for lid, rows in sorted(rows_by_layout.items())]


class LayoutFootprints:
    """Exact layout lookup for arbitrary AOIs and a geometry baseline for cells."""

    def __init__(self, footprints):
        self.tree = STRtree(footprints)

    def query(self, geometry, eligible: BitMap) -> BitMap:
        return BitMap(self.tree.query(geometry, predicate="intersects").tolist()) & eligible
