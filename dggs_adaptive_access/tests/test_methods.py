from __future__ import annotations

import h3
import numpy as np
from pyproj import Transformer
from rasterio.transform import Affine

from dggs_aa.core import Request
from dggs_aa.grid import cell_mask, cell_polygon_projected, polygon_window
from dggs_aa.methods import run_method
from dggs_aa.planner import CostModel


def _requests_for(assets, n_cells=5):
    a = assets[0]
    tf = Affine(*a.transform)
    x, y = tf @ (a.width / 2, a.height / 2)
    lng, lat = Transformer.from_crs(a.crs, "EPSG:4326", always_xy=True).transform(x, y)
    seed = h3.latlng_to_cell(lat, lng, 8)
    cells = sorted(h3.grid_disk(seed, 1))[:n_cells]
    reqs = []
    rid = 0
    for i, cell in enumerate(cells):
        asset = assets[i % len(assets)]
        w = polygon_window(cell_polygon_projected(cell, asset), asset)
        if w is None:
            continue
        reqs.append(Request(rid, "q", cell, asset.asset_id, 1, w,
                            mask=cell_mask(cell, asset, w), requested_valid_pixels=0))
        rid += 1
    return reqs


def test_all_methods_match_independent_reader(make_asset, mini_cfg):
    a0 = make_asset("s00_2000_NDVI")
    a1 = make_asset("s01_2000_NDVI", texture="noise", seed=3)
    assets = {a.asset_id: a for a in (a0, a1)}
    reqs = _requests_for([a0, a1])
    assert len(reqs) >= 3

    model = CostModel()
    ref = run_method("B3", reqs, assets, model, mini_cfg)
    assert len(ref.arrays) == len(reqs)
    for method in ["B0", "B10", "B3", "B4", "B11", "B5", "B6", "Ours"]:
        out = run_method(method, reqs, assets, model, mini_cfg)
        assert len(out.arrays) == len(reqs), method
        for r in reqs:
            assert np.array_equal(out.arrays[r.req_id], ref.arrays[r.req_id]), (method, r.req_id)
            assert out.arrays[r.req_id].shape == (
                r.window[2] - r.window[0], r.window[3] - r.window[1])
        assert out.extra["required_unique_blocks"] >= 1


def test_methods_do_not_mutate_requests(make_asset, mini_cfg):
    a = make_asset("s00_2000_NDVI")
    assets = {a.asset_id: a}
    reqs = _requests_for([a])
    windows = [r.window for r in reqs]
    run_method("Ours", reqs, assets, CostModel(), mini_cfg)
    assert windows == [r.window for r in reqs]
