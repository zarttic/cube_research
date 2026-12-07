"""Compare Parquet sizes for equivalent shared-layout and per-asset window maps."""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from hashlib import file_digest
import json
from pathlib import Path
import platform
from tempfile import TemporaryDirectory

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq


WINDOW = ("r0", "c0", "r1", "c1")
KEYS = ("layout_id", "cell_id")
ROW_GROUP = 65_536
SCHEMA = pa.schema([
    ("owner", pa.uint32()), ("cell", pa.uint64()), *((c, pa.int32()) for c in WINDOW),
])


def sha256(path):
    with path.open("rb") as source:
        return file_digest(source, "sha256").hexdigest()


def write_map(path, groups, counts):
    """Use fixed row group boundaries regardless of the number of owners."""
    queued = []
    pending = 0
    owner = 0
    with pq.ParquetWriter(path, SCHEMA, compression="zstd") as writer:
        for cells, coordinates, replicas in zip(groups, counts[0], counts[1], strict=True):
            size = len(cells)
            for _ in range(replicas):
                offset = 0
                while offset < size:
                    length = min(ROW_GROUP - pending, size - offset)
                    stop = offset + length
                    columns = [np.full(length, owner, dtype=np.uint32), cells[offset:stop]]
                    columns.extend(column[offset:stop] for column in coordinates)
                    queued.append(pa.RecordBatch.from_arrays(columns, schema=SCHEMA))
                    pending += length
                    offset = stop
                    if pending == ROW_GROUP:
                        writer.write_table(pa.Table.from_batches(queued, schema=SCHEMA), row_group_size=ROW_GROUP)
                        queued.clear()
                        pending = 0
                owner += 1
        if queued:
            writer.write_table(pa.Table.from_batches(queued, schema=SCHEMA), row_group_size=ROW_GROUP)
    result = pq.ParquetFile(path)
    assert result.schema_arrow == SCHEMA
    return {"rows": result.metadata.num_rows, "bytes": path.stat().st_size,
            "row_groups": result.metadata.num_row_groups, "owners": owner}


def compare(root, work):
    assets_path = root / "assets.csv"
    layouts_path = root / "layouts.parquet"
    windows_path = root / "cell_layout_r8.parquet"
    assets = pd.read_csv(assets_path, usecols=["asset_id", "scene"])
    if assets["asset_id"].duplicated().any():
        raise ValueError(f"{root}: duplicate asset IDs")
    layouts = pd.read_parquet(layouts_path)
    canonical = {}
    aliases = {}
    aliases_by_layout = defaultdict(list)
    for row in layouts.sort_values("layout_id").itertuples(index=False):
        geometry = (row.crs, tuple(row.affine), row.width, row.height)
        owner = canonical.setdefault(geometry, row.layout_id)
        aliases[row.layout_id] = owner
        aliases_by_layout[owner].append(row.layout_id)
    if not set(assets.scene).issubset(aliases):
        raise ValueError(f"{root}: unknown asset layout")
    asset_counts = Counter(aliases[lid] for lid in assets.scene)
    windows = pd.read_parquet(windows_path, columns=[*KEYS, *WINDOW])
    if windows.duplicated(list(KEYS)).any() or not set(windows.layout_id).issubset(aliases):
        raise ValueError(f"{root}: duplicate window key or unknown window layout")
    windows_by_layout = {
        lid: table.set_index("cell_id").loc[:, list(WINDOW)].sort_index()
        for lid, table in windows.groupby("layout_id", sort=False)
    }
    empty = windows.set_index("cell_id").loc[:, list(WINDOW)].iloc[0:0]
    groups = []
    coordinates = []
    replicas = []
    for owner, layout_aliases in sorted(aliases_by_layout.items()):
        table = windows_by_layout.get(owner, empty)
        if any(not table.equals(windows_by_layout.get(alias, empty)) for alias in layout_aliases):
            raise ValueError(f"{root}: layout {owner} aliases have unequal native windows")
        groups.append(np.asarray([int(cell, 16) for cell in table.index], dtype=np.uint64))
        coordinates.append([table[col].to_numpy(dtype=np.int32) for col in WINDOW])
        replicas.append(asset_counts[owner])
    shared = write_map(work / "shared.parquet", groups, (coordinates, [1] * len(groups)))
    expanded = write_map(work / "expanded.parquet", groups, (coordinates, replicas))
    old_counts = windows["layout_id"].value_counts()
    expected = sum(int(old_counts.get(lid, 0)) for lid in assets["scene"])
    assert expanded["rows"] == expected
    assert shared["rows"] == sum(map(len, groups))
    return {
        "dataset": root.name, "assets": len(assets), "catalog_layouts": len(layouts),
        "canonical_layouts": len(groups), "shared": shared, "expanded": expanded,
        "unchanged_legacy_window_rows": len(windows),
        "inputs": {p.name: {"bytes": p.stat().st_size, "sha256": sha256(p)}
                   for p in (assets_path, layouts_path, windows_path)},
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("datasets", nargs="+", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    with TemporaryDirectory(prefix="dggs-window-storage-") as tmp:
        cases = [compare(dataset, Path(tmp)) for dataset in args.datasets]
    payload = {
        "host": platform.node(), "python": platform.python_version(), "pyarrow": pa.__version__,
        "compression": "zstd", "row_group_rows": ROW_GROUP, "cases": cases,
    }
    with args.out.open("x", encoding="utf-8") as out:
        json.dump(payload, out, indent=2)
        out.write("\n")
    print(json.dumps(cases, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
