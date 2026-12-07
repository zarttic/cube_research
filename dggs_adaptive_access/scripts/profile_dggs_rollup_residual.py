"""Verify DGGS roll-up corrections on the native pixel grid of frozen D2 COGs."""

import argparse
from hashlib import sha256
import json
from pathlib import Path

import numpy as np
import rasterio
from rasterio.features import rasterize
from rasterio.windows import Window, from_bounds
import shapely

from sandcube.geo import project_geometry

from dggs_aa.index_v15.adapters import make_adapter
from profile_cog_tiles import DEFAULT_ASSETS, fixtures


THRESHOLD = 1e-9
LEVELS = {"h3": (6, 7, 8), "s2": (12, 13, 14), "rhealpix": (8, 9)}


def exact_pixel_weights(geom, transform, rows, cols, shape):
    a, _, c, _, e, f = tuple(transform)[:6]
    x0, x1 = c + a * cols, c + a * (cols + 1)
    y0, y1 = f + e * rows, f + e * (rows + 1)
    pixels = shapely.box(np.minimum(x0, x1), np.minimum(y0, y1),
                         np.maximum(x0, x1), np.maximum(y0, y1))
    out = np.zeros(shape)
    out[rows, cols] = shapely.area(shapely.intersection(pixels, geom)) / abs(a * e)
    return out


def signed_weights(parent, children, transform, shape):
    def raster_weights(geom):
        if geom.is_empty or geom.area == 0:
            return np.zeros(shape)
        mask = rasterize([(geom, 1)], out_shape=shape, transform=transform,
                         all_touched=True, dtype="uint8")
        rows, cols = np.nonzero(mask)
        return exact_pixel_weights(geom, transform, rows, cols, shape)

    union = children[0]
    overlap = np.zeros(shape)
    for child in children[1:]:
        overlap += raster_weights(union.intersection(child))
        union = union.union(child)
    return raster_weights(parent.difference(union)) - raster_weights(union.difference(parent)) - overlap


def weighted_stats(weights, values, valid):
    effective = weights[valid]
    return np.array([effective.sum(), np.dot(effective, values[valid])])


def tile_count(support, window, block_shape):
    rows, cols = np.nonzero(support)
    bh, bw = block_shape
    return len(set(zip((rows + int(window.row_off)) // bh,
                       (cols + int(window.col_off)) // bw)))


def measure(src, adapter, parent_cell):
    child_cells = sorted(adapter.children(parent_cell))
    parent, *children = [project_geometry(adapter.cell_polygon(cell), "EPSG:4326", str(src.crs))
                         for cell in (parent_cell, *child_cells)]
    children_union = shapely.union_all(children)
    bounds = parent.union(children_union).bounds
    extent = from_bounds(*bounds, transform=src.transform)
    r0 = max(0, int(np.floor(extent.row_off)))
    c0 = max(0, int(np.floor(extent.col_off)))
    r1 = min(src.height, int(np.ceil(extent.row_off + extent.height)))
    c1 = min(src.width, int(np.ceil(extent.col_off + extent.width)))
    window = Window(c0, r0, c1 - c0, r1 - r0)
    affine = src.window_transform(window)
    values = src.read(1, window=window).astype("float64")
    valid = (src.read_masks(1, window=window) != 0) & np.isfinite(values)
    rows, cols = np.indices(values.shape)
    parent_weights = exact_pixel_weights(parent, affine, rows.ravel(), cols.ravel(), values.shape)
    child_stats = sum(
        weighted_stats(exact_pixel_weights(child, affine, rows.ravel(), cols.ravel(), values.shape),
                       values, valid) for child in children
    )
    delta = signed_weights(parent, children, affine, values.shape)
    direct = weighted_stats(parent_weights, values, valid)
    corrected = child_stats + weighted_stats(delta, values, valid)
    supported = parent_weights > THRESHOLD
    residual = np.abs(delta) > THRESHOLD
    return {
        "grid": adapter.name, "parent": parent_cell, "resolution": adapter.level(parent_cell),
        "parent_area_km2": float(parent.area / 1e6), "children": child_cells,
        "window": list(window.flatten()), "parent_pixels": int(supported.sum()), "residual_pixels": int(residual.sum()),
        "parent_covered_tiles": tile_count(supported, window, src.block_shapes[0]),
        "residual_tiles": tile_count(residual, window, src.block_shapes[0]),
        "positive_residual_pixels": int((delta > THRESHOLD).sum()),
        "negative_residual_pixels": int((delta < -THRESHOLD).sum()),
        "residual_weight_ratio_pct": float(100 * np.abs(delta).sum() / parent_weights.sum()),
        "direct": direct.tolist(), "children_only": child_stats.tolist(), "corrected": corrected.tolist(),
        "children_valid_area_error_pct": float(100 * abs(child_stats[0] - direct[0]) / direct[0])
        if direct[0] else None,
        "correct": bool(np.allclose(direct, corrected, rtol=1e-9, atol=1e-8)),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    content = args.manifest.read_bytes()
    frozen = next(query for query in json.loads(content)["queries"] if query["id"] == "n10-1-0")
    h3_adapter = make_adapter("h3")
    anchor = h3_adapter.cell_polygon(frozen["cells"][0]).centroid
    adapters = {grid: make_adapter(grid) for grid in LEVELS}
    result = {"manifest_sha256": sha256(content).hexdigest(), "query": frozen["id"],
              "anchor": [anchor.x, anchor.y], "geometry": "adapter polygon vertices projected to native CRS",
              "grid_config": {grid: adapter.config() for grid, adapter in adapters.items()},
              "weight_tolerance": THRESHOLD, "cases": []}
    for asset, _ in fixtures(content, frozen["id"], DEFAULT_ASSETS):
        with rasterio.open(asset.uri) as src:
            for grid, adapter in adapters.items():
                for level in LEVELS[grid]:
                    parent = adapter.cell_for_point(anchor.x, anchor.y, level)
                    case = measure(src, adapter, parent)
                    result["cases"].append({"asset": asset.asset_id, "block": src.block_shapes[0], **case})
                    print(asset.asset_id, grid, level, case["parent_pixels"], case["residual_pixels"],
                          case["parent_covered_tiles"], case["residual_tiles"], case["correct"], flush=True)
    with args.out.open("x", encoding="utf-8") as file:
        json.dump(result, file, indent=2)
    if not all(row["correct"] for row in result["cases"]):
        raise ValueError(f"Residual roll-up differs from direct native pixel intersections. See {args.out}")


if __name__ == "__main__":
    main()
