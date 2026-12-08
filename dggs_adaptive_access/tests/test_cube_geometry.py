from __future__ import annotations

import math
from dataclasses import replace

import h3
import pytest
from pyproj import CRS, Transformer
from rasterio.transform import Affine
from shapely.geometry import Polygon, box

from dggs_aa.core import Asset
from dggs_aa.cube_geometry import layout_key, layout_windows, prepare_cells


def _asset(transform, width, height, bounds, *, asset_id="a", crs="EPSG:32632", **overrides):
    base = dict(
        asset_id=asset_id,
        variable="NDVI",
        year=2000,
        uri="",
        crs=crs,
        transform=tuple(transform)[:6],
        width=width,
        height=height,
        count=1,
        dtype="int32",
        nodata=None,
        block_width=128,
        block_height=128,
        compression="deflate",
        driver="GTiff",
        file_size=1,
        bounds=tuple(bounds),
        scene="",
        texture="",
        itemsize=4,
    )
    base.update(overrides)
    return Asset(**base)


def _cell_polygon(cell_id, crs):
    ring = h3.cell_to_boundary(cell_id)
    transformer = Transformer.from_crs("EPSG:4326", crs, always_xy=True)
    xs, ys = transformer.transform([p[1] for p in ring], [p[0] for p in ring])
    return xs, ys, Polygon(zip(xs, ys))


def _edge_asset_and_cell():
    """A raster strip covering the left part of a cell but not its centre."""
    cell = h3.latlng_to_cell(48.0, 9.0, 8)
    xs, ys, poly = _cell_polygon(cell, "EPSG:32632")
    minx, miny, maxx, maxy = poly.bounds
    cx, cy = poly.centroid.x, poly.centroid.y

    pixel = 10.0
    left = minx - 600.0
    right = cx - 100.0  # cuts through the cell before its centre
    bottom = miny - 600.0
    top = maxy + 600.0
    width = int(math.ceil((right - left) / pixel))
    height = int(math.ceil((top - bottom) / pixel))
    transform = Affine(pixel, 0.0, left, 0.0, -pixel, top)
    bounds = (left, top - height * pixel, left + width * pixel, top)
    asset = _asset(transform, width, height, bounds)
    return asset, cell, xs, ys, poly, pixel, left, top


def test_edge_cell_center_outside_retains_positive_overlap():
    asset, cell, xs, ys, poly, pixel, left, top = _edge_asset_and_cell()
    cx, cy = poly.centroid.x, poly.centroid.y
    # premise: the cell centre is outside the raster
    assert (cx - left) / pixel > asset.width
    assert 0.0 < (top - cy) / pixel < asset.height

    windows = layout_windows(asset, prepare_cells((cell,)))
    assert len(windows) == 1
    cell_id, (r0, c0, r1, c1) = windows[0]
    assert cell_id == cell
    assert 0 <= r0 < r1 <= asset.height
    assert 0 <= c0 < c1 <= asset.width
    # the overlap reaches the raster's right edge, so the window is clipped
    assert c1 == asset.width

    # the window contains the actual positive-area overlap in pixel coordinates
    inverse = ~Affine(*asset.transform)
    pixel_poly = Polygon([inverse @ (x, y) for x, y in zip(xs, ys)])
    overlap = pixel_poly.intersection(box(0.0, 0.0, float(asset.width), float(asset.height)))
    assert overlap.area > 0.0
    ominx, ominy, omaxx, omaxy = overlap.bounds
    assert c0 <= ominx <= omaxx <= c1
    assert r0 <= ominy <= omaxy <= r1


def test_rotated_footprint_rejects_world_bbox_false_positive():
    cell = h3.latlng_to_cell(48.0, 9.0, 8)
    xs, ys, poly = _cell_polygon(cell, "EPSG:32632")
    minx, miny, maxx, maxy = poly.bounds
    cx, cy = poly.centroid.x, poly.centroid.y

    # 2 km x 2 km raster rotated by 30 degrees, offset diagonally from the cell
    # so the world AABBs overlap while the actual rotated footprint does not.
    theta = 30.0
    pixel = 10.0
    width = height = 200
    axes = Affine.rotation(theta) @ Affine.scale(pixel, -pixel)
    centre_pixel = axes @ (width / 2.0, height / 2.0)
    offset = 1200.0
    origin = (cx + offset - centre_pixel[0], cy + offset - centre_pixel[1])
    transform = Affine.translation(*origin) @ axes

    corners = [transform @ (0, 0), transform @ (width, 0),
               transform @ (width, height), transform @ (0, height)]
    footprint = Polygon(corners)

    # premise: world bounding boxes overlap ...
    assert footprint.bounds[0] < maxx and footprint.bounds[2] > minx
    assert footprint.bounds[1] < maxy and footprint.bounds[3] > miny
    # ... but the real footprints do not.
    assert poly.intersection(footprint).area == 0.0

    # A bbox-only mapper would still produce a window: after the inverse
    # affine the cell's world AABB pokes into the pixel viewport.
    inverse = ~transform
    bbox_pixels = [inverse @ (x, y) for x, y in
                   ((minx, miny), (maxx, miny), (maxx, maxy), (minx, maxy))]
    assert max(px for px, _ in bbox_pixels) > 0.0
    assert min(py for _, py in bbox_pixels) < height
    assert max(py for _, py in bbox_pixels) > 0.0

    asset = _asset(transform, width, height, footprint.bounds, asset_id="rotated")
    assert layout_windows(asset, prepare_cells((cell,))) == []


def test_half_pixel_shift_changes_layout_key_and_window():
    asset, cell, _xs, _ys, _poly, pixel, left, top = _edge_asset_and_cell()
    shifted = replace(
        asset,
        asset_id="shifted",
        transform=(asset.transform[0], asset.transform[1], left + pixel * 0.5,
                   asset.transform[3], asset.transform[4], top - pixel * 0.5),
    )
    assert layout_key(asset) != layout_key(shifted)

    prepared = prepare_cells((cell,))
    before = layout_windows(asset, prepared)
    after = layout_windows(shifted, prepared)
    assert before and after
    assert before != after


def test_layout_key_coalesces_metadata_variants_but_not_geometry():
    asset, _cell, _xs, _ys, _poly, _pixel, _left, _top = _edge_asset_and_cell()
    wkt = CRS.from_epsg(32632).to_wkt()
    same_crs = replace(asset, asset_id="wkt", crs=wkt)
    other_blocks = replace(
        asset,
        asset_id="big-blocks",
        block_width=512,
        block_height=512,
        dtype="float32",
        nodata=-9999.0,
        compression=None,
        count=3,
        itemsize=8,
    )
    assert layout_key(asset) == layout_key(same_crs)
    assert layout_key(asset) == layout_key(other_blocks)

    groups: dict[tuple, list[Asset]] = {}
    for item in (asset, same_crs, other_blocks):
        groups.setdefault(layout_key(item), []).append(item)
    assert len(groups) == 1
    assert sum(len(items) for items in groups.values()) == 3

    # geometry-defining values are compared exactly (no rounding)
    tiny_shift = replace(
        asset,
        transform=(asset.transform[0], asset.transform[1],
                   math.nextafter(asset.transform[2], math.inf),
                   *asset.transform[3:]),
    )
    assert layout_key(asset) != layout_key(tiny_shift)
    assert layout_key(asset) != layout_key(replace(asset, height=asset.height + 1))
    assert layout_key(asset) != layout_key(replace(asset, width=asset.width + 1))


def test_prepare_cells_rejects_antimeridian_cells():
    cell = h3.latlng_to_cell(0.0, 179.9999, 4)
    lons = [p[1] for p in h3.cell_to_boundary(cell)]
    assert max(lons) - min(lons) > 180.0
    with pytest.raises(ValueError, match="antimeridian"):
        prepare_cells((cell,))
