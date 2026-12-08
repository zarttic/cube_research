from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pytest
import rasterio
from rasterio.transform import from_origin
from rasterio.windows import Window

from dggs_aa.blocks import block_window, blocks_of_windows
from dggs_aa.core import Request, win_area, win_union
from dggs_aa.inventory import describe
from dggs_aa.reader import Reader

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "paper"))

from executors import exact_rectangles, execute  # noqa: E402


def _write_banded_cog(path: Path) -> Path:
    """Two-band COG with partial edge blocks and a nodata patch in band 2."""
    width, height, blocksize = 300, 200, 128
    transform = from_origin(500000.0, 5000000.0, 30.0, 30.0)
    rows, cols = np.mgrid[0:height, 0:width]
    bands = np.empty((2, height, width), dtype=np.int32)
    bands[0] = (rows * width + cols).astype(np.int32)
    bands[1] = (1000 + rows * width + cols).astype(np.int32)
    bands[1, 10:20, 10:20] = -1
    with rasterio.open(
        path,
        "w",
        driver="COG",
        width=width,
        height=height,
        count=2,
        dtype="int32",
        crs="EPSG:32652",
        transform=transform,
        nodata=-1,
        BLOCKSIZE=blocksize,
        COMPRESS="DEFLATE",
        OVERVIEWS="NONE",
    ) as ds:
        ds.write(bands)
    return path


def _native(asset, requests):
    with rasterio.open(asset.uri) as ds:
        return {
            req.req_id: ds.read(
                req.band,
                window=Window(
                    col_off=req.window[1],
                    row_off=req.window[0],
                    width=req.window[3] - req.window[1],
                    height=req.window[2] - req.window[0],
                ),
            )
            for req in requests
        }


def _requests(asset, windows, band=1):
    return [
        Request(i, "q", f"cell{i}", asset.asset_id, band, tuple(window))
        for i, window in enumerate(windows)
    ]


def test_exact_rectangles_fuses_rows_but_preserves_holes():
    blocks = {
        (0, 0), (0, 1), (0, 3),
        (1, 0), (1, 1),
        (2, 0), (2, 1), (2, 3),
        (4, 0), (4, 1),
    }
    assert exact_rectangles(blocks) == [
        (0, 0, 3, 2),
        (0, 3, 1, 4),
        (2, 3, 3, 4),
        (4, 0, 5, 2),
    ]
    assert exact_rectangles(set()) == []
    assert exact_rectangles({(2, 3)}) == [(2, 3, 3, 4)]


@pytest.mark.parametrize("method", ["B3", "B4", "B11", "B6", "EXACT"])
def test_execute_methods_match_native_with_overlaps_duplicates_edges_and_nodata(
    tmp_path, method
):
    asset = describe(
        _write_banded_cog(tmp_path / "S2A_2024_B04.tif"),
        variable="B04",
        year=2024,
        scene="S2A",
    )
    windows = [
        (0, 0, 10, 10),
        (5, 5, 140, 140),
        (0, 0, 10, 10),          # duplicate position
        (120, 120, 200, 300),    # partial right/bottom edge
        (199, 299, 200, 300),    # single bottom-right pixel
        (127, 127, 129, 129),    # crosses a block boundary
        (0, 260, 200, 300),      # partial-width edge column
    ]
    requests = _requests(asset, windows, band=2)
    expected = _native(asset, requests)
    assert (expected[1] == asset.nodata).any()

    with Reader({asset.asset_id: asset}, cache_mib=16) as reader:
        actual, planning_ns, reconstruction_ns = execute(method, asset, requests, reader)
        stats = reader.stats

    assert isinstance(planning_ns, int) and planning_ns >= 0
    assert isinstance(reconstruction_ns, int) and reconstruction_ns >= 0
    assert actual.keys() == expected.keys()
    for req_id, want in expected.items():
        assert actual[req_id].dtype == want.dtype
        assert actual[req_id].shape == want.shape
        assert np.array_equal(actual[req_id], want), (method, req_id)
    assert (actual[1] == asset.nodata).any()

    blocks = blocks_of_windows(windows, asset)
    block_pixels = sum(win_area(block_window(block, asset)) for block in blocks)
    if method == "B3":
        expected_calls = len(requests)
        expected_pixels = sum(win_area(req.window) for req in requests)
    elif method == "B4":
        union = requests[0].window
        for req in requests[1:]:
            union = win_union(union, req.window)
        expected_calls = 1
        expected_pixels = win_area(union)
    elif method == "B11":
        order = sorted(requests, key=lambda r: (r.window[0], r.window[1], r.req_id))
        union = order[0].window
        for req in order[1:]:
            union = win_union(union, req.window)
        expected_calls = 1
        expected_pixels = win_area(union)
    elif method == "B6":
        expected_calls = len(blocks)
        expected_pixels = block_pixels
    else:
        expected_calls = len(exact_rectangles(blocks))
        expected_pixels = block_pixels
    assert stats.read_calls == expected_calls
    assert stats.pixels_read == expected_pixels


def test_execute_exact_reads_only_touched_blocks_and_clamps_edges(make_asset):
    asset = make_asset("s00_2000_NDVI")
    windows = [
        (0, 0, 1, 1),
        (0, 257, 1, 258),
        (300, 10, 301, 11),
        (300, 130, 301, 131),
    ]
    requests = _requests(asset, windows)
    blocks = blocks_of_windows(windows, asset)
    assert exact_rectangles(blocks) == [(0, 0, 1, 1), (0, 2, 1, 3), (2, 0, 3, 2)]
    expected = _native(asset, requests)

    with Reader({asset.asset_id: asset}, cache_mib=16) as reader:
        actual, _, _ = execute("EXACT", asset, requests, reader)
        stats = reader.stats
    assert all(np.array_equal(actual[rid], arr) for rid, arr in expected.items())
    assert stats.read_calls == 3
    assert stats.pixels_read == 4 * 128 * 128  # four blocks; the gap block is skipped

    with Reader({asset.asset_id: asset}, cache_mib=16) as reader:
        actual, _, _ = execute("B6", asset, requests, reader)
        stats = reader.stats
    assert all(np.array_equal(actual[rid], arr) for rid, arr in expected.items())
    assert stats.read_calls == 4
    assert stats.pixels_read == 4 * 128 * 128


def test_execute_b11_uses_stable_sorted_chunks_of_eight(make_asset):
    asset = make_asset("s00_2000_NDVI")
    # Deliberately scrambled rows/columns and ids; two requests share a window.
    spec = [
        (2, (300, 300, 310, 310)),
        (5, (300, 0, 310, 5)),
        (7, (128, 128, 133, 133)),
        (6, (256, 0, 261, 5)),
        (8, (256, 256, 261, 261)),
        (4, (0, 0, 5, 5)),
        (3, (0, 300, 5, 305)),
        (9, (128, 0, 133, 5)),
        (1, (0, 128, 5, 133)),
        (0, (128, 300, 133, 305)),
    ]
    # Sorting by id alone would split row 300 across the two chunks.
    requests = [
        Request(rid, "q", f"cell{rid}", asset.asset_id, 1, window)
        for rid, window in spec
    ]
    expected = _native(asset, requests)
    order = sorted(requests, key=lambda r: (r.window[0], r.window[1], r.req_id))
    expected_windows = []
    for start in range(0, len(order), 8):
        union = order[start].window
        for req in order[start + 1:start + 8]:
            union = win_union(union, req.window)
        expected_windows.append(union)

    with Reader({asset.asset_id: asset}, cache_mib=16) as reader:
        actual, _, _ = execute("B11", asset, requests, reader)
        stats = reader.stats

    assert all(np.array_equal(actual[rid], arr) for rid, arr in expected.items())
    assert stats.read_calls == 2
    assert stats.pixels_read == sum(win_area(window) for window in expected_windows)
