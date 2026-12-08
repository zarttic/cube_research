#!/usr/bin/env python3
"""Freeze the two paper input manifests for the staged cube experiment.

The script is intentionally standalone: it only needs the research package's
Python environment (``numpy``, ``rasterio``, ``h3``, ``pyproj``) and reads the
remote package read-only.  It never writes on the remote host.  Run it through
stdin and redirect the JSON to the worktree, for example::

    ssh 10.136.1.13 '$HOME/projects/cube_research/dggs_adaptive_access/.venv/bin/python - --dataset landsat' \
        < dggs_adaptive_access/scripts/freeze_cube.py \
        > paper/inputs/landsat.json

    ssh 10.136.1.13 '$HOME/projects/cube_research/dggs_adaptive_access/.venv/bin/python - --dataset mock' \
        < dggs_adaptive_access/scripts/freeze_cube.py \
        > paper/inputs/mock.json

Selection is frozen, not sampled at run time:

* ``landsat`` uses Landsat D2 (``data/real_v14/D2``): 27 base assets, six
  ``same`` assets on exact base layouts and six ``new`` assets on layouts that
  are absent from base.  Base contains a complete two-date exact-layout pair
  (121032/2021), so layout reuse across time and variable is exercised before
  any append.
* ``mock`` uses one region of D0_M (``data/cog_v14/D0_M/r00``): 36 base
  assets (three scenes x four variables x three years), eight ``same`` assets
  on the existing s11 layout, and eight ``new`` assets on the two new s01/s21
  layouts.

All paths in the manifest are relative to the remote package root.  H3 cells
are selected around each group's representative centroid from actual raster
metadata.  A cell is kept only when every selected asset of that group reaches
``--min-valid`` valid-pixel fraction on the native window.  One registered
cell outside every footprint is added for the missing-data probe.

The manifest keeps the requested core schema and adds ``source``, ``rules`` and
a canonical ``sha256`` for provenance.  Every asset carries its file ``sha256``.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import os
import sys
from collections import defaultdict
from contextlib import ExitStack

import h3
import numpy as np
import rasterio
from pyproj import Transformer
from rasterio.windows import Window

DEFAULT_ROOT = os.path.join(
    os.path.expanduser("~"), "projects", "cube_research", "dggs_adaptive_access"
)
OUTSIDE_LATLNG = (0.0, 0.0)

# Landsat D2 scenes.  Each scene contributes exactly three assets (Albedo,
# NDVI, TGSI).  The explicit lists make the freeze auditable; assertions below
# verify the exact-layout relationships that give the phases their meaning.
LANDSAT_BASE_SCENES = [
    # Complete two-date exact-layout pair: 121032 2021-08-08 and 2021-08-24.
    "LC08_L2SP_121032_20210808_02_T1",
    "LC08_L2SP_121032_20210824_02_T1",
    # One scene of each remaining exact-layout pair used by the append stage.
    "LC08_L2SP_120032_20180825_02_T1",
    "LC08_L2SP_121031_20190819_02_T1",
    # Single valid scenes in base regions.
    "LC08_L2SP_120032_20180809_02_T1",
    "LC08_L2SP_121031_20180816_02_T1",
    "LC08_L2SP_121032_20180816_02_T1",
    "LC08_L2SP_119032_20200722_02_T1",
    "LC08_L2SP_119032_20200807_02_T1",
]
LANDSAT_SAME_SCENES = [
    # Exact-layout partners of two base scenes (same geometry, later date).
    "LC08_L2SP_120032_20190812_02_T2",
    "LC08_L2SP_121031_20210723_02_T1",
]
LANDSAT_NEW_SCENES = [
    # Valid 2021 layouts that do not occur in base (new spatial coverage).
    "LE07_L2SP_119031_20210717_02_T1",
    "LE07_L2SP_122030_20210807_02_T1",
]
D2_EXACT_PAIRS = [
    ("LC08_L2SP_121032_20210808_02_T1", "LC08_L2SP_121032_20210824_02_T1"),
    ("LC08_L2SP_120032_20180825_02_T1", "LC08_L2SP_120032_20190812_02_T2"),
    ("LC08_L2SP_121031_20190819_02_T1", "LC08_L2SP_121031_20210723_02_T1"),
]
LANDSAT_VARIABLES = ("Albedo", "NDVI", "TGSI")
LANDSAT_PROBE_REGIONS = ("119032", "121031", "119031")

MOCK_REGION = "r00"
MOCK_BASE_SCENES = ("s00", "s11", "s22")
MOCK_BASE_YEARS = (2000, 2001, 2002)
MOCK_SAME_SCENE = "s11"
MOCK_SAME_YEARS = (2003, 2004)
MOCK_NEW_SCENES = ("s01", "s21")
MOCK_NEW_YEAR = 2005
MOCK_VARIABLES = ("Albedo", "Desertification", "NDVI", "TGSI")
MOCK_PROBE_SCENES = ("s00", "s11", "s01")


def sha256_file(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _mask_fraction(array: np.ma.MaskedArray) -> float:
    mask = ~array.mask if array.mask is not np.ma.nomask else np.ones(array.shape, dtype=bool)
    if np.issubdtype(array.dtype, np.floating):
        mask &= np.isfinite(array.data)
    return float(mask.mean())


def center_validity(dataset: rasterio.DatasetReader) -> float:
    """Valid fraction of a small central window, used only to pick the anchor."""
    side = min(256, dataset.width, dataset.height)
    if side <= 0:
        return 0.0
    window = Window(
        max(0, dataset.width // 2 - side // 2),
        max(0, dataset.height // 2 - side // 2),
        side,
        side,
    )
    return _mask_fraction(dataset.read(1, window=window, masked=True))


def _cell_bbox(dataset: rasterio.DatasetReader, cell: str):
    """Full cell bounding box in pixel coordinates, plus its area in pixels."""
    lat, lon = zip(*h3.cell_to_boundary(cell))
    transformer = Transformer.from_crs("EPSG:4326", dataset.crs, always_xy=True)
    xs, ys = transformer.transform(lon, lat)
    inverse = ~dataset.transform
    cols = []
    rows = []
    for x, y in zip(xs, ys):
        col, row = inverse * (x, y)
        cols.append(col)
        rows.append(row)
    c0 = int(math.floor(min(cols)))
    c1 = int(math.ceil(max(cols)))
    r0 = int(math.floor(min(rows)))
    r1 = int(math.ceil(max(rows)))
    area = max(1, (c1 - c0) * (r1 - r0))
    return c0, r0, c1, r1, area


def cell_valid_fraction(dataset: rasterio.DatasetReader, cell: str) -> float:
    """Valid native pixels of a cell divided by the full cell-pixel bbox area."""
    c0, r0, c1, r1, area = _cell_bbox(dataset, cell)
    cc0 = max(0, c0)
    rr0 = max(0, r0)
    cc1 = min(dataset.width, c1)
    rr1 = min(dataset.height, r1)
    if cc1 <= cc0 or rr1 <= rr0:
        return 0.0
    array = dataset.read(
        1, window=Window(cc0, rr0, cc1 - cc0, rr1 - rr0), masked=True
    )
    mask = ~array.mask if array.mask is not np.ma.nomask else np.ones(array.shape, dtype=bool)
    if np.issubdtype(array.dtype, np.floating):
        mask &= np.isfinite(array.data)
    return float(np.count_nonzero(mask) / area)


def pick_group_cells(assets, per_group: int, min_valid: float, used: set[str]):
    """Choose cells around the group's most central valid asset.

    ``assets`` is a list of ``dict`` with ``uri``.  Returns the selected cells
    ordered by descending worst-case valid fraction, then distance to the
    group centroid.
    """
    anchor = None
    with ExitStack() as stack:
        handles = [stack.enter_context(rasterio.open(asset["uri"])) for asset in assets]
        for dataset in handles:
            score = center_validity(dataset)
            if anchor is None or score > anchor[0] or (
                score == anchor[0] and dataset.name < anchor[1].name
            ):
                anchor = (score, dataset)
        if anchor is None or anchor[0] <= 0.0:
            raise RuntimeError("group has no valid central window")
        dataset = anchor[1]
        x, y = dataset.transform * (dataset.width / 2.0, dataset.height / 2.0)
        lon, lat = Transformer.from_crs(
            dataset.crs, "EPSG:4326", always_xy=True
        ).transform(x, y)
        center = h3.latlng_to_cell(lat, lon, 8)
        candidates = sorted(h3.grid_disk(center, 4))
        scored = []
        for cell in candidates:
            if cell in used:
                continue
            fractions = [cell_valid_fraction(handle, cell) for handle in handles]
            worst = min(fractions)
            if worst < min_valid:
                continue
            clat, clon = h3.cell_to_latlng(cell)
            distance = h3.great_circle_distance((lat, lon), (clat, clon), unit="km")
            scored.append((-worst, distance, cell))
        scored.sort()
        selected = [cell for _worst, _distance, cell in scored[:per_group]]
    if len(selected) < per_group:
        raise RuntimeError(
            f"only {len(selected)} cells reached valid fraction {min_valid} "
            f"(need {per_group})"
        )
    used.update(selected)
    return selected


def _asset_record(uri: str, root: str, phase: str, variable: str, year: int, index: dict):
    rel = os.path.relpath(uri, root)
    asset_id = os.path.splitext(os.path.basename(uri))[0]
    if asset_id in index:
        raise RuntimeError(f"duplicate asset id: {asset_id}")
    record = {
        "id": asset_id,
        "path": rel,
        "year": int(year),
        "variable": variable,
        "phase": phase,
        "sha256": sha256_file(uri),
    }
    index[asset_id] = record
    return record


def _layout(dataset: rasterio.DatasetReader):
    return (dataset.crs.to_string(), tuple(dataset.transform)[:6], dataset.width, dataset.height)


def _finish(dataset, assets, cells, probe_cells, years, variables, source, rules) -> dict:
    manifest = {
        "dataset": dataset,
        "assets": assets,
        "cells": cells,
        "probe_cells": probe_cells,
        "years": years,
        "variables": variables,
        "source": source,
        "rules": rules,
    }
    canonical = json.dumps(
        manifest, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    manifest["sha256"] = hashlib.sha256(canonical).hexdigest()
    return manifest


def build_landsat(root: str, per_group: int, min_valid: float) -> dict:
    dataset_dir = "data/real_v14/D2"
    catalog = os.path.join(root, dataset_dir, "assets.csv")
    rows = list(csv.DictReader(open(catalog, encoding="utf-8")))
    by_scene = defaultdict(list)
    for row in rows:
        by_scene[row["scene"]].append(row)

    def scene_rows(scene: str):
        found = by_scene.get(scene, [])
        variables = sorted(row["variable"] for row in found)
        if variables != sorted(LANDSAT_VARIABLES):
            raise RuntimeError(f"{scene}: expected {LANDSAT_VARIABLES}, got {variables}")
        return found

    layouts = {}
    for scene in LANDSAT_BASE_SCENES + LANDSAT_SAME_SCENES + LANDSAT_NEW_SCENES:
        scene_layouts = set()
        for row in scene_rows(scene):
            with rasterio.open(row["uri"]) as dataset:
                scene_layouts.add(_layout(dataset))
        if len(scene_layouts) != 1:
            raise RuntimeError(f"{scene}: variables do not share one exact layout")
        layouts[scene] = next(iter(scene_layouts))

    for first, second in D2_EXACT_PAIRS:
        if layouts[first] != layouts[second]:
            raise RuntimeError(f"layout mismatch for frozen pair: {first} / {second}")
    base_layouts = {layouts[scene] for scene in LANDSAT_BASE_SCENES}
    for scene in LANDSAT_NEW_SCENES:
        if layouts[scene] in base_layouts:
            raise RuntimeError(f"{scene}: new layout also occurs in base")
    for scene in LANDSAT_SAME_SCENES:
        if layouts[scene] not in base_layouts:
            raise RuntimeError(f"{scene}: same layout does not occur in base")

    index: dict[str, dict] = {}
    assets = []
    groups = defaultdict(list)
    for phase, scenes in (
        ("base", LANDSAT_BASE_SCENES),
        ("same", LANDSAT_SAME_SCENES),
        ("new", LANDSAT_NEW_SCENES),
    ):
        for scene in scenes:
            for row in scene_rows(scene):
                uri = row["uri"]
                record = _asset_record(
                    uri, root, phase, row["variable"], int(row["year"]), index
                )
                assets.append(record)
                groups[row["scene"].split("_")[2]].append({"uri": uri})

    assets.sort(key=lambda item: (("base", "same", "new").index(item["phase"]), item["id"]))
    used: set[str] = set()
    group_cells = {}
    for region in sorted(groups):
        group_cells[region] = pick_group_cells(
            groups[region], per_group, min_valid, used
        )
    outside = h3.latlng_to_cell(*OUTSIDE_LATLNG, 8)
    if outside in used:
        raise RuntimeError("outside cell unexpectedly selected")
    cells = sorted(used | {outside})
    probes = []
    for region in LANDSAT_PROBE_REGIONS:
        probes.append(group_cells[region][0])
    probes.append(outside)

    years = sorted({item["year"] for item in assets})
    variables = sorted({item["variable"] for item in assets})
    source = {
        "package_root": "$HOME/projects/cube_research/dggs_adaptive_access",
        "host": "10.136.1.13",
        "kind": "landsat",
        "dataset_dir": dataset_dir,
        "catalog": f"{dataset_dir}/assets.csv",
        "path_base": "remote package root",
        "geometry": "raster profile; exact layout = CRS + affine + shape",
        "generator": "dggs_adaptive_access/scripts/freeze_cube.py",
    }
    rules = {
        "base": "27 assets: complete exact-layout pair 121032/2021, one scene of 120032/2019 and 121031/2021 pairs, five single valid scenes; all layouts carry all three variables",
        "same": "6 assets: exact-layout partners of 120032/2018 and 121031/2019; new date on an existing layout",
        "new": "6 assets: two valid 2021 layouts absent from base (119031, 122030)",
        "cells": f"6 H3 r8 cells per region near the valid centroid; >= {min_valid} valid fraction for every selected asset in the region; one outside cell registered for missing",
        "probe_cells": "first accepted cell of 119032 (base), 121031 (same), 119031 (new), plus the outside cell",
        "years": "union of selected asset years; phases are visible on the same full query domain",
    }
    return _finish(dataset_dir, assets, cells, probes, years, variables, source, rules)


def build_mock(root: str, per_group: int, min_valid: float) -> dict:
    dataset_dir = f"data/cog_v14/D0_M/{MOCK_REGION}"
    index: dict[str, dict] = {}
    assets = []
    groups = defaultdict(list)
    scene_layouts = defaultdict(set)

    def add(scene: str, year: int, phase: str):
        for variable in MOCK_VARIABLES:
            name = f"{scene}_{year}_{variable}.tif"
            uri = os.path.join(root, dataset_dir, name)
            if not os.path.isfile(uri):
                raise FileNotFoundError(uri)
            record = _asset_record(uri, root, phase, variable, year, index)
            assets.append(record)
            groups[scene].append({"uri": uri})
            with rasterio.open(uri) as dataset:
                scene_layouts[scene].add(_layout(dataset))

    for scene in MOCK_BASE_SCENES:
        for year in MOCK_BASE_YEARS:
            add(scene, year, "base")
    for year in MOCK_SAME_YEARS:
        add(MOCK_SAME_SCENE, year, "same")
    for scene in MOCK_NEW_SCENES:
        add(scene, MOCK_NEW_YEAR, "new")

    for scene, layouts in scene_layouts.items():
        if len(layouts) != 1:
            raise RuntimeError(f"{scene}: years/variables do not share one exact layout")
    base_layouts = {next(iter(scene_layouts[s])) for s in MOCK_BASE_SCENES}
    if next(iter(scene_layouts[MOCK_SAME_SCENE])) not in base_layouts:
        raise RuntimeError("same scene layout is absent from base")
    for scene in MOCK_NEW_SCENES:
        if next(iter(scene_layouts[scene])) in base_layouts:
            raise RuntimeError(f"{scene}: new layout also occurs in base")

    assets.sort(key=lambda item: (("base", "same", "new").index(item["phase"]), item["id"]))
    used: set[str] = set()
    group_cells = {}
    for scene in sorted(groups):
        group_cells[scene] = pick_group_cells(
            groups[scene], per_group, min_valid, used
        )
    outside = h3.latlng_to_cell(*OUTSIDE_LATLNG, 8)
    if outside in used:
        raise RuntimeError("outside cell unexpectedly selected")
    cells = sorted(used | {outside})
    probes = [group_cells[scene][0] for scene in MOCK_PROBE_SCENES] + [outside]

    years = sorted({item["year"] for item in assets})
    variables = sorted({item["variable"] for item in assets})
    source = {
        "package_root": "$HOME/projects/cube_research/dggs_adaptive_access",
        "host": "10.136.1.13",
        "kind": "mock",
        "dataset_dir": "data/cog_v14/D0_M",
        "catalog": f"{dataset_dir}/*_{{year}}_{{variable}}.tif",
        "path_base": "remote package root",
        "geometry": "raster profile; exact layout = CRS + affine + shape",
        "generator": "dggs_adaptive_access/scripts/freeze_cube.py",
    }
    rules = {
        "base": "36 assets: scenes s00, s11, s22 x four variables x years 2000-2002; each scene has one exact layout repeated across time and variable",
        "same": "8 assets: scene s11 x four variables x years 2003-2004 on the existing s11 layout",
        "new": "8 assets: scenes s01, s21 x four variables x year 2005; both layouts are absent from base",
        "cells": f"6 H3 r8 cells per selected scene near the valid centroid; >= {min_valid} valid fraction for every selected asset of the scene; one outside cell registered for missing",
        "probe_cells": "first accepted cell of s00 (base), s11 (same), s01 (new), plus the outside cell",
        "years": "2000-2005 union; every stage queries the same full domain",
    }
    return _finish(dataset_dir, assets, cells, probes, years, variables, source, rules)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", choices=("landsat", "mock"), required=True)
    parser.add_argument("--root", default=DEFAULT_ROOT)
    parser.add_argument("--per-group-cells", type=int, default=6)
    parser.add_argument("--min-valid", type=float, default=0.6)
    parser.add_argument("--out", help="optional output path; stdout when omitted")
    args = parser.parse_args()
    if not (0.0 < args.min_valid <= 1.0):
        parser.error("--min-valid must be in (0, 1]")
    if args.per_group_cells < 1:
        parser.error("--per-group-cells must be positive")

    root = os.path.abspath(os.path.expanduser(args.root))
    builder = build_landsat if args.dataset == "landsat" else build_mock
    manifest = builder(root, args.per_group_cells, args.min_valid)
    text = json.dumps(manifest, indent=2, ensure_ascii=False) + "\n"
    if args.out:
        with open(args.out, "w", encoding="utf-8") as stream:
            stream.write(text)
    else:
        sys.stdout.write(text)


if __name__ == "__main__":
    main()
