from __future__ import annotations

import h3
import numpy as np
from rasterio.transform import Affine
from shapely.geometry import Point

from dggs_aa.grid import cell_mask, cell_polygon_projected, polygon_mask, polygon_window


def _pick_cell(asset):
    # centre of the raster -> WGS84 -> an H3 cell that intersects the raster
    tf = Affine(*asset.transform)
    x, y = tf @ (asset.width / 2, asset.height / 2)
    from pyproj import Transformer

    lng, lat = Transformer.from_crs(asset.crs, "EPSG:4326", always_xy=True).transform(x, y)
    return h3.latlng_to_cell(lat, lng, 8)


def test_window_covers_all_masked_pixels(monotonic_asset):
    a = monotonic_asset
    cell = _pick_cell(a)
    poly = cell_polygon_projected(cell, a)
    w = polygon_window(poly, a)
    assert w is not None
    r0, c0, r1, c1 = w
    assert 0 <= r0 < r1 <= a.height and 0 <= c0 < c1 <= a.width

    # full-raster mask restricted to the window must equal the window mask
    full = polygon_mask(poly, a, (0, 0, a.height, a.width))
    sub = cell_mask(cell, a, w)
    assert np.array_equal(full[r0:r1, c0:c1], sub)
    assert sub.sum() > 0


def test_mask_matches_pixel_centre_rule(monotonic_asset):
    a = monotonic_asset
    cell = _pick_cell(a)
    poly = cell_polygon_projected(cell, a)
    w = polygon_window(poly, a)
    mask = cell_mask(cell, a, w)
    tf = Affine(*a.transform)
    mismatches = 0
    for rr in range(w[0], w[2]):
        for cc in range(w[1], w[3]):
            x, y = tf @ (cc + 0.5, rr + 0.5)
            expected = poly.contains(Point(x, y))
            if bool(mask[rr - w[0], cc - w[1]]) != expected:
                mismatches += 1
    assert mismatches == 0


def test_window_is_conservative(monotonic_asset):
    a = monotonic_asset
    cell = _pick_cell(a)
    poly = cell_polygon_projected(cell, a)
    w = polygon_window(poly, a)
    # every polygon vertex must lie inside the (closed) window in pixel coords
    tf = ~Affine(*a.transform)
    for x, y in poly.exterior.coords:
        col, row = tf @ (x, y)
        assert w[0] - 1e-9 <= row <= w[2] + 1e-9
        assert w[1] - 1e-9 <= col <= w[3] + 1e-9


def test_window_clamped_outside(monotonic_asset):
    a = monotonic_asset
    from shapely.geometry import box

    tf = Affine(*a.transform)
    # rectangle ~300 km west of the raster
    x0, y0 = tf @ (-10000, -10000)
    x1, y1 = tf @ (-9000, -9000)
    w = polygon_window(box(min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1)), a)
    assert w is None
