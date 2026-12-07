"""Independent oracles for V1.4 (geometry, window and pixel level).

These functions do not call the production DGGS mapping cache.  They are used
to validate index results and to spot-check access plans.
"""
from __future__ import annotations

import math
from typing import Any

import numpy as np
import shapely
from pyproj import Transformer
from shapely.geometry import Polygon, box

from ..core import WindowT, clamp_window


def cell_polygon_ll(cell_id: str) -> Polygon:
    import h3

    ring = h3.cell_to_boundary(cell_id)  # (lat, lng)
    return Polygon([(lng, lat) for lat, lng in ring])


def _densify_ring(ring: list[tuple[float, float]], points_per_edge: int = 4):
    out: list[tuple[float, float]] = []
    n = len(ring)
    for i in range(n):
        x0, y0 = ring[i]
        x1, y1 = ring[(i + 1) % n]
        for k in range(points_per_edge):
            t = k / points_per_edge
            out.append((x0 + (x1 - x0) * t, y0 + (y1 - y0) * t))
    return out


def independent_window(cell_id: str, layout: dict[str, Any],
                       transformer: Transformer | None = None) -> WindowT | None:
    """Conservative native window computed straight from geometry.

    The cell ring is densified in lon/lat, every vertex is transformed into the
    layout CRS, and the window is the floor/ceil of the projected envelope in
    pixel coordinates.  This differs from ``grid.polygon_window`` (which uses
    the projected polygon bounds) mainly through the densification, so it is a
    real cross-check rather than a copy.
    """
    import h3

    ring = h3.cell_to_boundary(cell_id)
    dense = _densify_ring([(lng, lat) for lat, lng in ring], 4)
    tr = transformer or Transformer.from_crs("EPSG:4326", layout["crs"], always_xy=True)
    xs, ys = tr.transform([p[0] for p in dense], [p[1] for p in dense])
    a, b, c, d, e, f = layout["affine"]
    det = a * e - b * d
    if abs(det) < 1e-12:
        return None
    cols, rows = [], []
    for x, y in zip(xs, ys):
        dx, dy = x - c, y - f
        cols.append((e * dx - b * dy) / det)
        rows.append((-d * dx + a * dy) / det)
    w = (int(math.floor(min(rows))), int(math.floor(min(cols))),
         int(math.ceil(max(rows))), int(math.ceil(max(cols))))
    w = clamp_window(w, int(layout["height"]), int(layout["width"]))
    if w[2] <= w[0] or w[3] <= w[1]:
        return None
    return w


def independent_mask(cell_id: str, layout: dict[str, Any], window: WindowT) -> np.ndarray:
    """Pixel-centre mask computed with vectorised point-in-polygon.

    The production path rasterises the cell polygon; this path transforms every
    pixel centre and evaluates ``shapely.contains_xy``.  Used only for oracle
    samples because it is O(pixels).
    """
    import h3

    poly = cell_polygon_ll(cell_id)
    a, b, c, d, e, f = layout["affine"]
    r0, c0, r1, c1 = window
    rows = np.arange(r0, r1, dtype=np.float64)[:, None] + 0.5
    cols = np.arange(c0, c1, dtype=np.float64)[None, :] + 0.5
    xs = a * cols + b * rows + c
    ys = d * cols + e * rows + f
    tr = Transformer.from_crs(layout["crs"], "EPSG:4326", always_xy=True)
    lons, lats = tr.transform(xs, np.broadcast_to(ys, xs.shape))
    return shapely.contains_xy(poly, lons, lats)


def window_covers(outer: WindowT, inner: WindowT) -> bool:
    return (outer[0] <= inner[0] and outer[1] <= inner[1]
            and outer[2] >= inner[2] and outer[3] >= inner[3])


def asset_oracle(footprints: list[Polygon], query_geom, years: np.ndarray,
                 variables: np.ndarray, year_set, var_set) -> np.ndarray:
    """Full scan with exact geometry; no index structure, no precomputed map."""
    ymask = np.isin(years, list(year_set))
    vmask = np.isin(variables, list(var_set))
    cand = np.flatnonzero(ymask & vmask)
    hits = []
    for i in cand:
        if query_geom.intersects(footprints[i]):
            hits.append(i)
    return np.asarray(hits, dtype=np.int64)
