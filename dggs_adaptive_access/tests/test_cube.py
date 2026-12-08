"""Contract tests for the persistent native-pixel DGGS cube.

Every raster here is a real (tiny) COG and every cell is a real H3 resolution-8
cell derived from the raster centre.  Assertions only touch the public cube
surface: ``create``/``open``, ``append``, ``counts``, ``plan``, ``read`` and
``stats``.  No campaign output or production state is involved.
"""
from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path

import h3
import numpy as np
import pytest
import rasterio
from pyproj import Transformer
from rasterio.transform import from_origin
from rasterio.windows import Window

from dggs_aa.cube import Cube
from dggs_aa.grid import cell_mask
from dggs_aa.inventory import describe

ORIGIN = (500000.0, 5000000.0)
PIXEL = 30.0
SIZE = 256
BLOCK = 128
PLAN_KEYS = {"cell_id", "year", "variable", "asset_id", "uri", "window"}
STAT_KEYS = PLAN_KEYS | {"valid_count", "sum", "mean"}


# --------------------------------------------------------------------------- #
# tiny real-COG helpers
# --------------------------------------------------------------------------- #
def _write_cog(
    tmp_path: Path,
    name: str,
    *,
    origin: tuple[float, float] = ORIGIN,
    width: int = SIZE,
    height: int = SIZE,
    pixel: float = PIXEL,
    blocksize: int = BLOCK,
    nodata: float | None = -1,
    base: int = 1000,
    patches: tuple[tuple[int, int, int, int, int], ...] = (),
) -> Path:
    """Write a deterministic COG and return its path.

    Pixel values grow with ``row * width + col`` so distinct rasters are
    distinguishable; ``patches`` overwrite rectangles with explicit values
    (used for nodata holes).
    """
    arr = (
        base
        + np.arange(height, dtype=np.int64)[:, None] * width
        + np.arange(width, dtype=np.int64)[None, :]
    ).astype("int32")
    for r0, c0, r1, c1, value in patches:
        arr[r0:r1, c0:c1] = value
    path = Path(tmp_path) / f"{name}.tif"
    with rasterio.open(
        path,
        "w",
        driver="COG",
        width=width,
        height=height,
        count=1,
        dtype="int32",
        crs="EPSG:32652",
        transform=from_origin(origin[0], origin[1], pixel, pixel),
        nodata=nodata,
        BLOCKSIZE=blocksize,
        COMPRESS="DEFLATE",
        OVERVIEWS="NONE",
    ) as ds:
        ds.write(arr, 1)
    return path


def _asset(path: Path, variable: str, year: int, scene: str):
    return describe(path, variable=variable, year=int(year), scene=scene)


def _cells(
    *,
    origin: tuple[float, float] = ORIGIN,
    pixel: float = PIXEL,
    width: int = SIZE,
    height: int = SIZE,
    ring: int = 1,
) -> tuple[list[str], str]:
    """Fixed H3 r8 coverage: the centre cell plus its ``ring`` neighbours."""
    tf = from_origin(origin[0], origin[1], pixel, pixel)
    x, y = tf @ (width / 2.0, height / 2.0)
    lng, lat = Transformer.from_crs("EPSG:32652", "EPSG:4326", always_xy=True).transform(x, y)
    center = h3.latlng_to_cell(lat, lng, 8)
    return sorted(h3.grid_disk(center, ring)), center


def _read_window(uri: str, window: tuple[int, int, int, int]) -> np.ndarray:
    r0, c0, r1, c1 = window
    with rasterio.open(uri) as ds:
        return ds.read(1, window=Window(c0, r0, c1 - c0, r1 - r0))


def _sha(path: str | Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _snapshot(cube: Cube, cells, years, variables) -> dict:
    reads = [
        (
            dict(row),
            None if arr is None else arr.copy(),
            None if mask is None else mask.copy(),
        )
        for row, arr, mask in cube.read(cells, years, variables)
    ]
    return {
        "counts": cube.counts(),
        "plan": cube.plan(cells, years, variables),
        "reads": reads,
        "stats": cube.stats(cells, years, variables),
    }


def _assert_queries_equal(left: dict, right: dict) -> None:
    """Same plan/read/stats semantics, ignoring mode-specific catalog counts."""
    assert left["plan"] == right["plan"]
    assert left["stats"] == right["stats"]
    assert len(left["reads"]) == len(right["reads"])
    for (lrow, larr, lmask), (rrow, rarr, rmask) in zip(left["reads"], right["reads"]):
        assert lrow == rrow
        assert (larr is None) == (rarr is None)
        assert (lmask is None) == (rmask is None)
        if larr is not None:
            assert np.array_equal(larr, rarr)
        if lmask is not None:
            assert np.array_equal(lmask, rmask)


def _by_key(cube: Cube, cells, years, variables) -> dict[tuple, tuple]:
    out = {}
    for row, arr, mask in cube.read(cells, years, variables):
        key = (row["cell_id"], row["year"], row["variable"], row["asset_id"])
        assert key not in out
        out[key] = (row, arr, mask)
    return out


# --------------------------------------------------------------------------- #
# catalog lifecycle
# --------------------------------------------------------------------------- #
def test_create_reopen_keeps_fixed_cells_and_missing_rows(tmp_path):
    cells, center = _cells()
    ndvi = _asset(_write_cog(tmp_path, "s00_2000_NDVI"), "NDVI", 2000, "s00")
    evi = _asset(_write_cog(tmp_path, "s00_2000_EVI", base=5000), "EVI", 2000, "s00")
    path = tmp_path / "cube.sqlite"

    with Cube.create(path, cells) as cube:
        assert cube.append([ndvi, evi]) == {
            "assets": 2,
            "layouts": 1,
            "windows": len(cells),
        }
        assert cube.counts() == {
            "assets": 2,
            "layouts": 1,
            "windows": len(cells),
            "cells": len(cells),
        }
        rows = cube.plan([center], [2000], ["NDVI"])
        assert len(rows) == 1
        row = rows[0]
        assert set(row) == PLAN_KEYS
        assert row["cell_id"] == center
        assert row["year"] == 2000
        assert row["variable"] == "NDVI"
        assert row["asset_id"] == "s00_2000_NDVI"
        assert row["uri"] == ndvi.uri
        r0, c0, r1, c1 = row["window"]
        assert 0 <= r0 < r1 <= SIZE and 0 <= c0 < c1 <= SIZE

        # A registered cell with no asset for that dimension still gets a row.
        assert cube.plan([center], [1999], ["NDVI"]) == [
            {
                "cell_id": center,
                "year": 1999,
                "variable": "NDVI",
                "asset_id": None,
                "uri": None,
                "window": None,
            }
        ]
        saved = _snapshot(cube, [center], [2000], ["NDVI", "EVI"])

    with Cube.open(path) as reopened:
        assert reopened.counts()["cells"] == len(cells)
        restored = _snapshot(reopened, [center], [2000], ["NDVI", "EVI"])
        assert restored["counts"] == saved["counts"]
        _assert_queries_equal(saved, restored)


# --------------------------------------------------------------------------- #
# flat vs shared storage, before and after reopen
# --------------------------------------------------------------------------- #
def test_flat_and_shared_are_equivalent_after_reopen(tmp_path):
    cells, center = _cells()
    first = _asset(_write_cog(tmp_path, "s00_2000_NDVI", base=1000), "NDVI", 2000, "s00")
    overlap = _asset(_write_cog(tmp_path, "s01_2000_NDVI", base=9000), "NDVI", 2000, "s01")

    snapshots = {}
    counts = {}
    paths = {}
    for mode in ("flat", "shared"):
        path = tmp_path / f"{mode}.sqlite"
        paths[mode] = path
        with Cube.create(path, cells, mode=mode) as cube:
            cube.append([first, overlap])
            counts[mode] = cube.counts()
            snapshots[mode] = _snapshot(cube, [center], [2000], ["NDVI"])

    # Same pixels and same query rows; only the mapping ownership differs.
    assert counts["flat"]["assets"] == counts["shared"]["assets"] == 2
    assert counts["flat"]["cells"] == counts["shared"]["cells"] == len(cells)
    assert counts["flat"]["layouts"] == 2
    assert counts["shared"]["layouts"] == 1
    assert counts["flat"]["windows"] == 2 * len(cells)
    assert counts["shared"]["windows"] == len(cells)

    _assert_queries_equal(snapshots["flat"], snapshots["shared"])
    assert len(snapshots["flat"]["plan"]) == 2

    for mode in ("flat", "shared"):
        with Cube.open(paths[mode]) as reopened:
            restored = _snapshot(reopened, [center], [2000], ["NDVI"])
            assert restored["counts"] == counts[mode]
            _assert_queries_equal(snapshots[mode], restored)


# --------------------------------------------------------------------------- #
# cross-time / multi-variable query with overlap and a missing combination
# --------------------------------------------------------------------------- #
def test_cross_time_multivariable_read_with_missing_and_overlap(tmp_path):
    cells, center = _cells()
    year_2000 = _asset(_write_cog(tmp_path, "s00_2000_NDVI", base=1000), "NDVI", 2000, "s00")
    year_2000_other = _asset(
        _write_cog(tmp_path, "s01_2000_NDVI", base=9000), "NDVI", 2000, "s01"
    )
    year_2001 = _asset(_write_cog(tmp_path, "s00_2001_NDVI", base=3000), "NDVI", 2001, "s00")
    evi = _asset(_write_cog(tmp_path, "s00_2000_EVI", base=5000), "EVI", 2000, "s00")
    path = tmp_path / "cube.sqlite"

    with Cube.create(path, cells) as cube:
        cube.append([year_2000, year_2000_other, year_2001, evi])
        years = [2000, 2001]
        variables = ["NDVI", "EVI"]
        rows = cube.plan([center], years, variables)

        assert len(rows) == 5
        assert all(set(row) == PLAN_KEYS for row in rows)
        present = {
            (row["year"], row["variable"], row["asset_id"])
            for row in rows
            if row["asset_id"] is not None
        }
        assert present == {
            (2000, "NDVI", "s00_2000_NDVI"),
            (2000, "NDVI", "s01_2000_NDVI"),
            (2000, "EVI", "s00_2000_EVI"),
            (2001, "NDVI", "s00_2001_NDVI"),
        }
        present_order = [
            (row["year"], row["variable"], row["asset_id"])
            for row in rows
            if row["asset_id"] is not None
        ]
        assert present_order == sorted(present_order)

        missing = [row for row in rows if row["asset_id"] is None]
        assert len(missing) == 1
        miss = missing[0]
        assert (miss["cell_id"], miss["year"], miss["variable"]) == (center, 2001, "EVI")
        assert miss["uri"] is None and miss["window"] is None

        records = _by_key(cube, [center], years, variables)
        assert len(records) == 5
        miss_row, miss_arr, miss_mask = records[(center, 2001, "EVI", None)]
        assert miss_row == miss
        assert miss_arr is None and miss_mask is None

        # Every present row carries the raw band-1 native window and a mask.
        for row in rows:
            if row["asset_id"] is None:
                continue
            rec, arr, mask = records[
                (row["cell_id"], row["year"], row["variable"], row["asset_id"])
            ]
            assert rec["window"] == row["window"]
            assert arr is not None and mask is not None
            assert arr.dtype == np.dtype("int32")
            assert mask.dtype == np.dtype(bool)
            expected_shape = (
                row["window"][2] - row["window"][0],
                row["window"][3] - row["window"][1],
            )
            assert arr.shape == expected_shape
            assert mask.shape == expected_shape
            assert np.array_equal(arr, _read_window(row["uri"], row["window"]))

        # Two assets for the same cell/year/variable are both returned; the
        # shared layout means they use the same native window but their own
        # source pixels.
        _, arr_a, mask_a = records[(center, 2000, "NDVI", "s00_2000_NDVI")]
        _, arr_b, mask_b = records[(center, 2000, "NDVI", "s01_2000_NDVI")]
        win_a = records[(center, 2000, "NDVI", "s00_2000_NDVI")][0]["window"]
        win_b = records[(center, 2000, "NDVI", "s01_2000_NDVI")][0]["window"]
        assert win_a == win_b
        assert not np.array_equal(arr_a, arr_b)
        assert np.array_equal(mask_a, mask_b)

        stats = cube.stats([center], years, variables)
        assert [s["year"] for s in stats] == [2000, 2000, 2000, 2001, 2001]
        assert all(set(s) == STAT_KEYS for s in stats)
        for stat in stats:
            if stat["asset_id"] is None:
                assert stat["valid_count"] is None
                assert stat["sum"] is None
                assert stat["mean"] is None
                continue
            _, arr, mask = records[
                (stat["cell_id"], stat["year"], stat["variable"], stat["asset_id"])
            ]
            assert stat["valid_count"] == int(mask.sum())
            assert stat["valid_count"] > 0
            assert stat["sum"] == pytest.approx(float(arr[mask].sum()))
            assert stat["mean"] == pytest.approx(float(arr[mask].mean()))


# --------------------------------------------------------------------------- #
# raw array and geometry ∩ native-valid mask
# --------------------------------------------------------------------------- #
def test_read_returns_raw_pixels_and_geometry_valid_mask(tmp_path):
    cells, center = _cells()
    # 4x4 nodata hole near the raster centre, inside the centre cell window.
    hole = (126, 126, 130, 130)
    asset = _asset(
        _write_cog(tmp_path, "s00_2000_NDVI", patches=(hole + (-1,),)), "NDVI", 2000, "s00"
    )
    path = tmp_path / "cube.sqlite"

    with Cube.create(path, cells) as cube:
        cube.append([asset])
        row = cube.plan([center], [2000], ["NDVI"])[0]
        reads = list(cube.read([center], [2000], ["NDVI"]))
        assert len(reads) == 1
        rec, arr, mask = reads[0]
        assert rec == row

        window = row["window"]
        r0, c0, r1, c1 = window
        assert arr is not None and mask is not None
        assert arr.shape == mask.shape == (r1 - r0, c1 - c0)

        # Raw band 1, unmodified: nodata is still present in the array.
        direct = _read_window(asset.uri, window)
        assert np.array_equal(arr, direct)
        assert np.any(arr == -1)

        geometry = cell_mask(center, asset, window)
        assert geometry.dtype == np.dtype(bool)
        assert geometry.shape == arr.shape
        expected = geometry & (arr != -1)
        assert np.array_equal(mask, expected)
        assert mask.dtype == np.dtype(bool)

        # The nodata hole is inside this window and is excluded from the mask.
        hr0, hc0 = max(hole[0], r0), max(hole[1], c0)
        hr1, hc1 = min(hole[2], r1), min(hole[3], c1)
        assert hr1 > hr0 and hc1 > hc0
        assert np.all(arr[hr0 - r0 : hr1 - r0, hc0 - c0 : hc1 - c0] == -1)
        assert not mask[hr0 - r0 : hr1 - r0, hc0 - c0 : hc1 - c0].any()
        assert 0 < int(mask.sum()) < int(geometry.sum())


# --------------------------------------------------------------------------- #
# layout identity: block size and nodata do not split a shared layout
# --------------------------------------------------------------------------- #
def test_same_grid_different_blocks_and_nodata_share_shared_layout(tmp_path):
    cells, center = _cells()
    same_grid = _asset(
        _write_cog(tmp_path, "s00_2000_NDVI", blocksize=128, base=1000), "NDVI", 2000, "s00"
    )
    # Same affine grid but different block size and nodata; -1 is valid here.
    other = _asset(
        _write_cog(
            tmp_path,
            "s00_2001_NDVI",
            blocksize=256,
            base=7000,
            nodata=-9999,
            patches=((122, 126, 126, 130, -1), (126, 126, 130, 130, -9999)),
        ),
        "NDVI",
        2001,
        "s00",
    )
    assert same_grid.transform == other.transform
    assert same_grid.block_width != other.block_width
    assert same_grid.nodata != other.nodata

    shared_path = tmp_path / "shared.sqlite"
    with Cube.create(shared_path, cells) as cube:
        assert cube.append([same_grid]) == {
            "assets": 1,
            "layouts": 1,
            "windows": len(cells),
        }
        assert cube.append([other]) == {"assets": 1, "layouts": 0, "windows": 0}
        assert cube.counts() == {
            "assets": 2,
            "layouts": 1,
            "windows": len(cells),
            "cells": len(cells),
        }

        rows = cube.plan([center], [2000, 2001], ["NDVI"])
        assert len(rows) == 2
        windows = [row["window"] for row in rows]
        assert windows[0] == windows[1]
        by_year = {row["year"]: row for row in rows}
        assert by_year[2000]["asset_id"] == "s00_2000_NDVI"
        assert by_year[2001]["asset_id"] == "s00_2001_NDVI"

        records = _by_key(cube, [center], [2000, 2001], ["NDVI"])
        _, arr_2000, mask_2000 = records[(center, 2000, "NDVI", "s00_2000_NDVI")]
        _, arr_2001, mask_2001 = records[(center, 2001, "NDVI", "s00_2001_NDVI")]
        window = by_year[2000]["window"]
        geometry = cell_mask(center, same_grid, window)

        # Same window; each asset applies its own native nodata rule.
        assert np.array_equal(mask_2000, geometry)
        assert np.array_equal(mask_2001, geometry & (arr_2001 != -9999))
        assert np.any(geometry & (arr_2001 == -1))
        assert np.any(geometry & (arr_2001 == -9999))
        assert not np.array_equal(arr_2000, arr_2001)
        assert np.array_equal(arr_2000, _read_window(same_grid.uri, window))
        assert np.array_equal(arr_2001, _read_window(other.uri, window))

    flat_path = tmp_path / "flat.sqlite"
    with Cube.create(flat_path, cells, mode="flat") as cube:
        assert cube.append([same_grid, other]) == {
            "assets": 2,
            "layouts": 2,
            "windows": 2 * len(cells),
        }
        rows = cube.plan([center], [2000, 2001], ["NDVI"])
        assert len(rows) == 2
        assert rows[0]["window"] == rows[1]["window"]


# --------------------------------------------------------------------------- #
# shifted grid: new layout with the same number of new windows
# --------------------------------------------------------------------------- #
def test_shifted_grid_append_adds_layout_and_new_windows(tmp_path):
    cells, center = _cells()
    base = _asset(_write_cog(tmp_path, "s00_2000_NDVI", base=1000), "NDVI", 2000, "s00")
    shifted = _asset(
        _write_cog(
            tmp_path,
            "s00_2001_NDVI",
            origin=(ORIGIN[0] + 300.0, ORIGIN[1] + 300.0),
            base=2000,
        ),
        "NDVI",
        2001,
        "s00",
    )
    path = tmp_path / "cube.sqlite"

    with Cube.create(path, cells) as cube:
        cube.append([base])
        before = cube.counts()
        assert before["windows"] == len(cells)
        sha_base, sha_shifted = _sha(base.uri), _sha(shifted.uri)

        inserted = cube.append([shifted])
        assert inserted["assets"] == 1
        assert inserted["layouts"] == 1
        # The shifted grid maps the same fixed cells, one new window each.
        assert inserted["windows"] == before["windows"]

        after = cube.counts()
        assert after["layouts"] == before["layouts"] + 1
        assert after["windows"] == 2 * before["windows"]

        rows = cube.plan([center], [2000, 2001], ["NDVI"])
        assert len(rows) == 2
        win_base = next(row["window"] for row in rows if row["year"] == 2000)
        win_shift = next(row["window"] for row in rows if row["year"] == 2001)
        assert win_base != win_shift
        # 300 m / 30 m = 10 px: east shifts columns -10, north shifts rows +10.
        assert (
            win_shift[0] - win_base[0],
            win_shift[1] - win_base[1],
            win_shift[2] - win_base[2],
            win_shift[3] - win_base[3],
        ) == (10, -10, 10, -10)
        assert (win_base[2] - win_base[0], win_base[3] - win_base[1]) == (
            win_shift[2] - win_shift[0],
            win_shift[3] - win_shift[1],
        )

        records = _by_key(cube, [center], [2000, 2001], ["NDVI"])
        _, arr_shift, mask_shift = records[(center, 2001, "NDVI", "s00_2001_NDVI")]
        assert np.array_equal(arr_shift, _read_window(shifted.uri, win_shift))
        assert np.array_equal(mask_shift, cell_mask(center, shifted, win_shift))
        assert np.array_equal(
            records[(center, 2000, "NDVI", "s00_2000_NDVI")][1],
            _read_window(base.uri, win_base),
        )

        # Appending and reading must never rewrite source COGs.
        assert _sha(base.uri) == sha_base
        assert _sha(shifted.uri) == sha_shifted
        reopened_rows = rows

    with Cube.open(path) as reopened:
        assert reopened.counts() == after
        assert reopened.plan([center], [2000, 2001], ["NDVI"]) == reopened_rows


# --------------------------------------------------------------------------- #
# transactional append: duplicate id rolls back the whole batch
# --------------------------------------------------------------------------- #
def test_duplicate_asset_append_rolls_back_entire_batch(tmp_path):
    cells, center = _cells()
    existing = _asset(_write_cog(tmp_path, "s00_2000_NDVI", base=1000), "NDVI", 2000, "s00")
    # A genuinely new geometry: committing it would insert a layout and its windows.
    new_asset = _asset(
        _write_cog(
            tmp_path,
            "s00_2001_EVI",
            base=3000,
            origin=(ORIGIN[0] + 300.0, ORIGIN[1] + 300.0),
        ),
        "EVI",
        2001,
        "s00",
    )
    path = tmp_path / "cube.sqlite"

    with Cube.create(path, cells) as cube:
        cube.append([existing])
        before = cube.counts()
        rows_before = cube.plan([center], [2000], ["NDVI"])
        arr_before = list(cube.read([center], [2000], ["NDVI"]))[0][1].copy()

        # New asset is inserted first, then the duplicate id violates uniqueness.
        with pytest.raises(sqlite3.IntegrityError):
            cube.append([new_asset, existing])

        assert cube.counts() == before
        assert cube.plan([center], [2000], ["NDVI"]) == rows_before
        orphan_rows = cube.plan([center], [2001], ["EVI"])
        assert orphan_rows == [
            {
                "cell_id": center,
                "year": 2001,
                "variable": "EVI",
                "asset_id": None,
                "uri": None,
                "window": None,
            }
        ]
        orphan_row, orphan_arr, orphan_mask = list(
            cube.read([center], [2001], ["EVI"])
        )[0]
        assert orphan_row == orphan_rows[0]
        assert orphan_arr is None and orphan_mask is None
        assert np.array_equal(
            list(cube.read([center], [2000], ["NDVI"]))[0][1], arr_before
        )

        # Rollback leaves the catalog usable; the same asset now commits alone,
        # including the layout/windows that the failed batch had to undo.
        inserted = cube.append([new_asset])
        assert inserted == {"assets": 1, "layouts": 1, "windows": before["windows"]}
        after = cube.counts()
        assert after["assets"] == before["assets"] + 1
        assert after["layouts"] == before["layouts"] + 1
        assert after["windows"] == before["windows"] + inserted["windows"]
        assert after["cells"] == before["cells"]

        committed = cube.plan([center], [2001], ["EVI"])[0]
        assert committed["asset_id"] == "s00_2001_EVI"
        assert committed["uri"] == new_asset.uri
        assert committed["window"] is not None


# --------------------------------------------------------------------------- #
# statistics: partial nodata vs present-but-empty vs missing
# --------------------------------------------------------------------------- #
def test_stats_distinguish_partial_nodata_empty_and_missing(tmp_path):
    cells, center = _cells()
    partial = _asset(
        _write_cog(
            tmp_path,
            "s00_2000_NDVI",
            patches=((126, 126, 130, 130, -1),),
        ),
        "NDVI",
        2000,
        "s00",
    )
    empty = _asset(
        _write_cog(
            tmp_path,
            "s00_2001_NDVI",
            base=0,
            patches=((0, 0, SIZE, SIZE, -1),),
        ),
        "NDVI",
        2001,
        "s00",
    )
    path = tmp_path / "cube.sqlite"

    with Cube.create(path, cells) as cube:
        cube.append([partial, empty])
        years = [2000, 2001, 2002]
        plan = cube.plan([center], years, ["NDVI"])
        stats = cube.stats([center], years, ["NDVI"])

        assert len(plan) == len(stats) == 3
        assert [s["year"] for s in stats] == years
        assert all(set(s) == STAT_KEYS for s in stats)
        for stat, planned in zip(stats, plan):
            for key in PLAN_KEYS:
                assert stat[key] == planned[key]

        records = _by_key(cube, [center], years, ["NDVI"])

        # Present asset with a nodata hole: statistics only over masked pixels.
        stat_2000 = stats[0]
        _, arr_2000, mask_2000 = records[(center, 2000, "NDVI", "s00_2000_NDVI")]
        assert stat_2000["asset_id"] == "s00_2000_NDVI"
        assert stat_2000["window"] is not None
        assert stat_2000["valid_count"] == int(mask_2000.sum()) > 0
        assert stat_2000["sum"] == pytest.approx(float(arr_2000[mask_2000].sum()))
        assert stat_2000["mean"] == pytest.approx(float(arr_2000[mask_2000].mean()))

        # Present asset whose whole footprint is nodata is not the same as missing.
        stat_2001 = stats[1]
        _, arr_2001, mask_2001 = records[(center, 2001, "NDVI", "s00_2001_NDVI")]
        assert stat_2001["asset_id"] == "s00_2001_NDVI"
        assert stat_2001["uri"] is not None
        assert stat_2001["window"] is not None
        assert arr_2001 is not None and mask_2001 is not None
        assert not mask_2001.any()
        assert stat_2001["valid_count"] == 0
        assert stat_2001["sum"] == 0
        assert stat_2001["mean"] is None

        # Missing year: every value field is None, including the mask statistics.
        stat_2002 = stats[2]
        assert stat_2002["asset_id"] is None
        assert stat_2002["uri"] is None
        assert stat_2002["window"] is None
        assert stat_2002["valid_count"] is None
        assert stat_2002["sum"] is None
        assert stat_2002["mean"] is None
        missing_row, missing_arr, missing_mask = records[(center, 2002, "NDVI", None)]
        assert missing_row == plan[2]
        assert missing_arr is None and missing_mask is None
