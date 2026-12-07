from __future__ import annotations

import numpy as np

from dggs_aa.core import Request
from dggs_aa.grid import valid_mask
from dggs_aa.grid import cell_mask, cell_polygon_projected, polygon_window
from dggs_aa.methods import run_method
from dggs_aa.planner import CostModel


def _req(rid, cell, asset, w):
    return Request(rid, "q", cell, asset.asset_id, 1, w,
                   mask=cell_mask(cell, asset, w), requested_valid_pixels=int(cell_mask(cell, asset, w).sum()))


def test_duplicate_requests_are_preserved(make_asset, mini_cfg):
    a = make_asset("s00_2000_NDVI")
    assets = {a.asset_id: a}
    from dggs_aa.grid import aoi_cells  # noqa: F401
    import h3
    from pyproj import Transformer
    from rasterio.transform import Affine
    tf = Affine(*a.transform)
    x, y = tf * (a.width / 2, a.height / 2)
    lng, lat = Transformer.from_crs(a.crs, "EPSG:4326", always_xy=True).transform(x, y)
    cell = h3.latlng_to_cell(lat, lng, 8)
    w = polygon_window(cell_polygon_projected(cell, a), a)
    reqs = [_req(0, cell, a, w), _req(1, cell, a, w)]
    out = run_method("B3", reqs, assets, CostModel(), mini_cfg)
    assert set(out.arrays) == {0, 1}
    assert np.array_equal(out.arrays[0], out.arrays[1])


def test_empty_query_all_methods(make_asset, mini_cfg):
    a = make_asset("s00_2000_NDVI")
    assets = {a.asset_id: a}
    for m in ["B3", "B6", "Ours"]:
        out = run_method(m, [], assets, CostModel(), mini_cfg)
        assert out.arrays == {}
        assert out.stats.read_calls == 0


def test_cross_scene_windows_differ(make_asset):
    a0 = make_asset("s00_2000_NDVI", width=640, height=640)
    a1 = make_asset("s01_2000_NDVI", width=640, height=640)
    # second asset has same fixture origin; shift a copy's origin by editing transform
    from dggs_aa.core import Asset
    d = a1.to_row(); tf = list(a1.transform); tf[2] += 1000; tf[5] -= 1000; d["transform"] = tuple(tf)
    a2 = Asset.from_row(d)
    import h3
    from pyproj import Transformer
    from rasterio.transform import Affine
    tf0 = Affine(*a0.transform); x, y = tf0 * (320, 320)
    lng, lat = Transformer.from_crs(a0.crs, "EPSG:4326", always_xy=True).transform(x, y)
    cell = h3.latlng_to_cell(lat, lng, 8)
    w0 = polygon_window(cell_polygon_projected(cell, a0), a0)
    w2 = polygon_window(cell_polygon_projected(cell, a2), a2)
    assert w0 is not None and w2 is not None
    assert w0 != w2


def test_nodata_is_not_treated_as_valid(make_asset):
    a = make_asset("s00_2000_NDVI", texture="noise", seed=2)
    from dggs_aa.grid import polygon_mask
    from rasterio.transform import Affine
    w = (0, 0, 40, 40)
    poly = cell_polygon_projected  # not used; use full raster rectangle below
    from shapely.geometry import box
    tf = Affine(*a.transform)
    x0, y0 = tf * (0, 0); x1, y1 = tf * (40, 40)
    m = polygon_mask(box(min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1)), a, w)
    arr = np.full((40, 40), -1, dtype="int32")
    vm = valid_mask(m, arr, -1)
    assert vm.sum() == 0
