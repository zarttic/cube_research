"""Exact cell -> native pixel window geometry for the logical cube.

Two responsibilities:

* :func:`layout_key` identifies a raster *layout* exactly: canonical CRS
  identity (EPSG when the CRS maps to one, otherwise WKT), the six affine
  coefficients, and the raster shape.  Block shape, dtype and nodata are
  handled by the cube but never change geometry, so they are excluded.
* :func:`prepare_cells` / :func:`layout_windows` map H3 cells to conservative
  half-open pixel windows.  Cell vertices are projected into the asset CRS,
  transformed through the inverse affine, and intersected with the actual
  raster footprint *in pixel coordinates*.  The intersection test therefore
  handles rotated affines and keeps positive-area edge slivers even when the
  cell centre lies outside the raster.

Cells crossing the antimeridian (or spanning more than 180 degrees of
longitude, including polar pentagons) cannot be represented unambiguously in
one projected raster CRS and are rejected instead of mapped incorrectly.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from functools import lru_cache

import h3
from pyproj import CRS, Transformer
from shapely.geometry import Polygon, box

from .core import Asset, WindowT


# A prepared cell only depends on the H3 geometry, never on an asset, so the
# same object is reused by every asset sharing the layout (and by flat and
# shared cube builders alike).
@dataclass(frozen=True, slots=True)
class PreparedCell:
    cell_id: str
    lons: tuple[float, ...]
    lats: tuple[float, ...]


PreparedCells = tuple[PreparedCell, ...]


@lru_cache(maxsize=64)
def _crs_identity(raw_crs: str) -> tuple[tuple[str, object], CRS]:
    """Parse a CRS once per distinct string and return its exact identity.

    pyproj maps equivalent aliases (``EPSG:32633``, proj strings, WKT) to the
    same EPSG code; a CRS without an EPSG code falls back to its normalised
    WKT.  No numeric tolerance is involved.
    """
    crs = CRS.from_user_input(raw_crs)
    epsg = crs.to_epsg()
    if epsg is not None:
        return ("EPSG", epsg), crs
    return ("WKT", crs.to_wkt()), crs


def layout_key(asset: Asset) -> tuple:
    """Exact identity of the raster geometry behind ``asset``.

    Assets with the same key can share one prepared cell -> window mapping.
    Only geometry-defining metadata is included; block shape, dtype and
    nodata are deliberately absent.
    """
    crs_key, _ = _crs_identity(asset.crs)
    a, b, c, d, e, f = (float(v) for v in asset.transform)
    return (crs_key, a, b, c, d, e, f, int(asset.height), int(asset.width))


def prepare_cells(cells: tuple[str, ...]) -> PreparedCells:
    """Precompute H3 vertex coordinates (lon/lat) for a set of cells.

    The result is asset-independent and can be reused across every raster
    layout.  Antimeridian/polar cells are rejected because projecting them
    into a regional CRS would silently produce a wrong window.
    """
    prepared: list[PreparedCell] = []
    for cell_id in cells:
        ring = h3.cell_to_boundary(cell_id)  # (lat, lon) in degrees
        lats = tuple(float(p[0]) for p in ring)
        lons = tuple(float(p[1]) for p in ring)
        span = max(lons) - min(lons)
        if span > 180.0:
            raise ValueError(
                f"H3 cell {cell_id} spans {span:.6f} degrees of longitude; "
                "cells crossing the antimeridian (or polar cells) cannot be "
                "mapped unambiguously to a single projected raster CRS"
            )
        prepared.append(PreparedCell(cell_id, lons, lats))
    return tuple(prepared)


def layout_windows(
    asset: Asset, prepared: PreparedCells
) -> list[tuple[str, WindowT]]:
    """Map prepared H3 cells to clipped half-open pixel windows for ``asset``.

    The cell polygon is projected with ``always_xy``, moved into pixel space
    with the exact inverse affine (rotation included), and intersected with
    the raster footprint ``[0, width] x [0, height]``.  Intersections with
    zero area (mere edge/corner touches) are skipped; any positive-area
    overlap is retained and rounded out to integer half-open bounds, even if
    the cell centre is outside the raster.
    """
    if not prepared:
        return []
    _, crs = _crs_identity(asset.crs)
    transformer = Transformer.from_crs("EPSG:4326", crs, always_xy=True)

    a, b, c, d, e, f = (float(v) for v in asset.transform)
    det = a * e - b * d
    if abs(det) < 1e-12:
        raise ValueError(f"non-invertible transform for {asset.asset_id}")

    width = int(asset.width)
    height = int(asset.height)
    if width <= 0 or height <= 0:
        return []
    footprint = box(0.0, 0.0, float(width), float(height))

    windows: list[tuple[str, WindowT]] = []
    for cell in prepared:
        xs, ys = transformer.transform(cell.lons, cell.lats)
        pixel_xs = []
        pixel_ys = []
        for x, y in zip(xs, ys):
            dx = x - c
            dy = y - f
            pixel_xs.append((e * dx - b * dy) / det)
            pixel_ys.append((-d * dx + a * dy) / det)
        # Cheap rejection first: a polygon cannot overlap the viewport with
        # positive area if its pixel bbox does not.
        if (max(pixel_xs) <= 0.0 or min(pixel_xs) >= width
                or max(pixel_ys) <= 0.0 or min(pixel_ys) >= height):
            continue
        pixel_poly = Polygon(zip(pixel_xs, pixel_ys))
        overlap = pixel_poly.intersection(footprint)
        if overlap.is_empty or overlap.area <= 0.0:
            continue

        minx, miny, maxx, maxy = overlap.bounds
        r0 = max(0, math.floor(miny))
        c0 = max(0, math.floor(minx))
        r1 = min(height, math.ceil(maxy))
        c1 = min(width, math.ceil(maxx))
        if r1 <= r0 or c1 <= c0:
            continue
        windows.append((cell.cell_id, (r0, c0, r1, c1)))
    return windows
