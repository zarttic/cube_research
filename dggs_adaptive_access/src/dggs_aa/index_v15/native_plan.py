"""Join a fixed-level DGGS window catalog to native raster assets."""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from pathlib import Path

import pandas as pd
from pyroaring import BitMap

from ..core import WindowT, load_assets_csv
from .layout_query import CellRanges, LayoutRangeIndex, group_plan
from .temporal import AssetIndex


@dataclass(frozen=True)
class NativePlanGroup:
    layout: str
    windows: tuple[tuple[int, str, WindowT], ...]
    assets: tuple[str, ...]


class NativeWindowIndex:
    """Indexes the declared coverage of a precomputed native-window table."""

    def __init__(self, dataset: Path, adapter, level: int):
        layouts = pd.read_parquet(dataset / "layouts.parquet")
        canonical = {}
        self.aliases: dict[str, str] = {}
        affines = {}
        for row in layouts.sort_values("layout_id").itertuples(index=False):
            affine = tuple(float(value) for value in row.affine)
            key = (row.crs, affine, row.width, row.height)
            self.aliases[row.layout_id] = canonical.setdefault(key, row.layout_id)
            affines[row.layout_id] = affine
        self.layout_ids = sorted(canonical.values())
        positions = {lid: position for position, lid in enumerate(self.layout_ids)}
        self.assets = {}
        records = []
        for asset in load_assets_csv(dataset / "assets.csv"):
            shared_id = self.aliases[asset.scene]
            self.assets[asset.asset_id] = replace(asset, scene=shared_id, transform=affines[asset.scene])
            records.append((asset.asset_id, shared_id, asset.year, asset.variable))
        self.catalog = AssetIndex(pd.DataFrame(records, columns=["asset_id", "layout_id", "year", "variable"]),
                                  self.layout_ids)
        self.adapter = adapter
        self.level = level
        self.windows: dict[tuple[int, str], WindowT] = {}
        cells_by_layout = defaultdict(set)
        table = pd.read_parquet(dataset / f"cell_layout_r{level}.parquet")
        alias_counts = Counter(self.aliases.values())
        duplicates = {name for name, shared in self.aliases.items() if alias_counts[shared] > 1}
        alias_cells = defaultdict(set)
        for row in table.itertuples(index=False):
            lid = positions[self.aliases[row.layout_id]]
            window = (row.r0, row.c0, row.r1, row.c1)
            if self.windows.setdefault((lid, row.cell_id), window) != window:
                raise ValueError(f"Shared layouts disagree on the window for {row.cell_id}")
            cells_by_layout[lid].add(row.cell_id)
            if row.layout_id in duplicates:
                alias_cells[row.layout_id].add(row.cell_id)
        for name in duplicates:
            lid = positions[self.aliases[name]]
            if alias_cells[name] != cells_by_layout[lid]:
                raise ValueError(f"Shared layout {name} has a different native-window coverage")
        # Each source cell is already at the window table's level. The range
        # builder coalesces consecutive leaf keys without enumerating parents.
        self.spatial = LayoutRangeIndex(CellRanges(adapter, level), cells_by_layout, len(self.layout_ids))

    def query(self, cells, years, variables):
        """Return layout associations and flattened input order with multiplicity."""
        native_order = self.adapter.expand_to_level(cells, self.level)
        positions = defaultdict(list)
        for position, cell in enumerate(native_order):
            positions[cell].append(position)
        eligible = self.catalog.layout_bitmap(years, variables)
        pairs = self.spatial.query_pairs(list(positions), eligible)
        return pairs, positions

    def factorize(self, pairs, positions, years, variables):
        for group in group_plan(pairs, self.catalog, years, variables):
            windows = [
                (position, cell, self.windows[group.layout, cell])
                for cell in group.cells for position in positions[cell]
            ]
            asset_ids = tuple(self.catalog.asset_ids(list(group.asset_rows)))
            yield NativePlanGroup(self.layout_ids[group.layout], tuple(sorted(windows)), asset_ids)

    def flat(self, pairs, positions, years, variables):
        """Emit requests in asset and input order without forming a group plan."""
        cells_by_layout = defaultdict(list)
        for cell, layouts in pairs.items():
            for lid in layouts:
                cells_by_layout[lid].extend((position, cell) for position in positions[cell])
        for spatial in cells_by_layout.values():
            spatial.sort()
        rows = self.catalog.expand(BitMap(cells_by_layout), years, variables)
        assets = sorted(zip(self.catalog.asset_ids(rows), self.catalog.layout_idx[rows].tolist()))
        for asset, layout in assets:
            for position, cell in cells_by_layout[layout]:
                yield asset, position, cell, self.windows[layout, cell]
