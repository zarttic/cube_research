"""Frozen paper workloads: native H3 windows and controlled block regimes.

All request windows are native-pixel windows in the asset's own CRS.  For H3
draws the exact pixel-centre cell mask is attached; the controlled block
regimes use fully-contained rectangular windows and no mask.  Geometry, masks
and eligibility are generated here, outside the timed executor path.

Design constants (also reported in the paper run manifest):
  * H3 scenarios: compact, scattered, repeated
  * H3 n: 8, 32, 128 unique cells; 3 independent draws per (scenario, res, n)
  * H3 resolutions: 8, 9
  * H3 eligible area: a centred 4096 x 4096 native-pixel AOI; a cell is
    eligible only when its centre and its full conservative native window lie
    inside that AOI.
  * Repeated adds floor(unique_n / 5) exact duplicate requests.
  * Controlled: contiguous 4x4 blocks vs 16 separated blocks, 4 equal-size
    in-block rectangles per block -> 64 requests, 16 unique blocks and 64
    block touches in both footprints.  Request order cycles all 16 blocks for
    each of the four in-block offsets, so a repeated block touch returns only
    after 16 intervening requests.
  * Synthetic: two identical 4096 x 4096 uint16 EPSG:32652 COGs, 10 m pixels,
    DEFLATE, 256- and 512-pixel blocks, nodata 0, same deterministic texture
    and the same 256 x 256 nodata patch in the bottom-left corner.
"""
from __future__ import annotations

import hashlib
import math
import os
import random
from pathlib import Path
from typing import Iterable, Iterator

import h3
import numpy as np
import rasterio
from pyproj import Transformer
from rasterio.transform import Affine
from rasterio.windows import Window
from shapely.geometry import Polygon

from dggs_aa.core import Asset, Request, WindowT, win_area
from dggs_aa.grid import cell_mask


# --------------------------------------------------------------------------- #
# frozen generator parameters
# --------------------------------------------------------------------------- #
_H3_SCENARIOS = ("compact", "scattered", "repeated")
_H3_SIZES = (8, 32, 128)
_H3_RESOLUTIONS = (8, 9)
_DRAWS = 3
_REPEAT_FRACTION = 5          # one exact duplicate per five unique cells
_AOI_PIXELS = 4096
_SEED_TAG = "dggs-aa-paper-workloads-v1"
_BASE_SEED = 20261208

_SYNTH_SIZE = 4096
_SYNTH_PIXEL = 10.0
_SYNTH_CRS = "EPSG:32652"
_SYNTH_ORIGIN = (500000.0, 5000000.0)
_SYNTH_BLOCKS = (256, 512)
_SYNTH_NODATA = 0
_SYNTH_NODATA_R0, _SYNTH_NODATA_R1 = 3840, 4096
_SYNTH_NODATA_C0, _SYNTH_NODATA_C1 = 0, 256


# --------------------------------------------------------------------------- #
# small deterministic helpers
# --------------------------------------------------------------------------- #
def _rng(*parts: object) -> random.Random:
    token = "|".join(str(p) for p in parts)
    digest = hashlib.sha256(
        f"{_SEED_TAG}|{_BASE_SEED}|{token}".encode("utf-8")
    ).digest()
    return random.Random(int.from_bytes(digest[:8], "big"))


def _aoi_window(asset: Asset, size: int = _AOI_PIXELS) -> WindowT:
    """Centred square native-pixel AOI, clipped to a smaller raster."""
    h = min(int(size), int(asset.height))
    w = min(int(size), int(asset.width))
    r0 = (int(asset.height) - h) // 2
    c0 = (int(asset.width) - w) // 2
    return (r0, c0, r0 + h, c0 + w)


def _pixel_of(transform: tuple[float, ...], x: float, y: float) -> tuple[float, float]:
    a, b, c, d, e, f = transform
    det = a * e - b * d
    if abs(det) < 1e-12:
        raise ValueError("non-invertible raster transform")
    dx, dy = x - c, y - f
    return (-d * dx + a * dy) / det, (e * dx - b * dy) / det


def _world_of(transform: tuple[float, ...], row: float, col: float) -> tuple[float, float]:
    a, b, c, d, e, f = transform
    return a * col + b * row + c, d * col + e * row + f


def _raw_polygon_window(poly: Polygon, asset: Asset) -> WindowT:
    """Conservative integer window without clipping to the raster."""
    minx, miny, maxx, maxy = poly.bounds
    a, b, c, d, e, f = asset.transform
    det = a * e - b * d
    if abs(det) < 1e-12:
        raise ValueError(f"non-invertible transform for {asset.asset_id}")
    cols: list[float] = []
    rows: list[float] = []
    for x, y in ((minx, miny), (maxx, miny), (maxx, maxy), (minx, maxy)):
        dx, dy = x - c, y - f
        cols.append((e * dx - b * dy) / det)
        rows.append((-d * dx + a * dy) / det)
    return (
        int(math.floor(min(rows))),
        int(math.floor(min(cols))),
        int(math.ceil(max(rows))),
        int(math.ceil(max(cols))),
    )


def _aoi_lonlat_polygon(asset: Asset, aoi: WindowT) -> Polygon:
    """Approximate the pixel AOI in lon/lat with corners and edge midpoints.

    A projected rectangle maps to slightly curved lon/lat edges.  Sampling the
    midpoint of each edge keeps H3 polygon selection from dropping interior
    boundary cells; the exact native-window test below still does the bounding.
    """
    r0, c0, r1, c1 = aoi
    rm, cm = (r0 + r1) / 2.0, (c0 + c1) / 2.0
    pixels = [
        (r0, c0), (r0, cm), (r0, c1),
        (rm, c1), (r1, c1), (r1, cm),
        (r1, c0), (rm, c0), (r0, c0),
    ]
    tr = Transformer.from_crs(asset.crs, "EPSG:4326", always_xy=True)
    lonlat = []
    for row, col in pixels:
        x, y = _world_of(asset.transform, row, col)
        lon, lat = tr.transform(x, y)
        lonlat.append((lon, lat))
    return Polygon(lonlat)


# (crs, transform, width, height, res, aoi) -> ((cell, window, centre_row, centre_col), ...)
_ELIGIBLE_CACHE: dict[tuple, tuple[tuple[str, WindowT, float, float], ...]] = {}


def _eligible_cells(asset: Asset, res: int) -> tuple[tuple[str, WindowT, float, float], ...]:
    """H3 cells whose centre and full native window lie inside the centred AOI."""
    aoi = _aoi_window(asset)
    key = (asset.crs, tuple(asset.transform), asset.width, asset.height, int(res), aoi)
    cached = _ELIGIBLE_CACHE.get(key)
    if cached is not None:
        return cached

    aoi_poly = _aoi_lonlat_polygon(asset, aoi)
    h3shape = h3.geo_to_h3shape(
        {"type": "Polygon", "coordinates": [list(aoi_poly.exterior.coords)]}
    )
    cells = sorted(h3.polygon_to_cells(h3shape, int(res)))

    # Project every cell boundary and centre in two vectorised Transformer calls.
    rings = [h3.cell_to_boundary(c) for c in cells]
    lons = [p[1] for ring in rings for p in ring]
    lats = [p[0] for ring in rings for p in ring]
    centres = [h3.cell_to_latlng(c) for c in cells]
    cen_lons = [p[1] for p in centres]
    cen_lats = [p[0] for p in centres]

    fwd = Transformer.from_crs("EPSG:4326", asset.crs, always_xy=True)
    xs, ys = fwd.transform(lons, lats)
    cx, cy = fwd.transform(cen_lons, cen_lats)

    r0a, c0a, r1a, c1a = aoi
    out: list[tuple[str, WindowT, float, float]] = []
    offset = 0
    for i, (cell, ring) in enumerate(zip(cells, rings)):
        n = len(ring)
        vx = xs[offset:offset + n]
        vy = ys[offset:offset + n]
        offset += n
        window = _raw_polygon_window(
            Polygon(zip(vx, vy)), asset
        )
        row, col = _pixel_of(asset.transform, cx[i], cy[i])
        wr0, wc0, wr1, wc1 = window
        if wr1 <= wr0 or wc1 <= wc0:
            continue
        if not (r0a <= row < r1a and c0a <= col < c1a):
            continue
        if wr0 < r0a or wc0 < c0a or wr1 > r1a or wc1 > c1a:
            continue
        out.append((cell, window, row, col))

    result = tuple(out)
    _ELIGIBLE_CACHE[key] = result
    return result


def _compact_cells(
    seed: str,
    eligible: dict[str, tuple[WindowT, float, float]],
    size: int,
) -> list[str]:
    """Nearest-first H3 grid disk around one seed, restricted to eligibility."""
    chosen = [seed]
    seen = {seed}
    radius = 1
    while len(chosen) < size and radius <= 40:
        ring = [
            c for c in h3.grid_disk(seed, radius)
            if c in eligible and c not in seen
        ]
        ring.sort(key=lambda c: (h3.grid_distance(seed, c), c))
        for c in ring:
            if c not in seen:
                seen.add(c)
                chosen.append(c)
                if len(chosen) >= size:
                    break
        radius += 1
    return chosen[:size]


def _distinct_cells(draws: list[tuple[str, ...]]) -> bool:
    return len({tuple(sorted(d)) for d in draws}) == len(draws)


# masks depend only on geometry; the two synthetic assets share it
_MASK_CACHE: dict[tuple, np.ndarray] = {}


def _mask_for(asset: Asset, cell: str, window: WindowT) -> np.ndarray:
    key = (asset.crs, tuple(asset.transform), cell, window)
    mask = _MASK_CACHE.get(key)
    if mask is None:
        mask = cell_mask(cell, asset, window)
        _MASK_CACHE[key] = mask
    return mask


def _requests_from_cells(
    asset: Asset,
    query_id: str,
    cells: Iterable[tuple[str, WindowT]],
    duplicate_fraction: int = 0,
    rng: random.Random | None = None,
) -> list[Request]:
    items: list[tuple[str, WindowT, np.ndarray, int]] = []
    for cell, window in cells:
        mask = _mask_for(asset, cell, window)
        items.append((cell, window, mask, int(mask.sum())))
    if duplicate_fraction and rng is not None and items:
        k = len(items) // duplicate_fraction
        if k:
            for cell, window, mask, valid in rng.sample(items, k):
                items.append((cell, window, mask, valid))
    # Stable order independent of H3 traversal details.
    items.sort(key=lambda item: (item[1], item[0]))
    requests: list[Request] = []
    for req_id, (cell, window, mask, valid) in enumerate(items):
        requests.append(
            Request(
                req_id=req_id,
                query_id=query_id,
                cell_id=cell,
                asset_id=asset.asset_id,
                band=1,
                window=window,
                mask=mask,
                requested_valid_pixels=valid,
            )
        )
    return requests


# --------------------------------------------------------------------------- #
# H3 workloads
# --------------------------------------------------------------------------- #
def h3_workloads(
    asset: Asset, *, scenarios: tuple[str, ...] = _H3_SCENARIOS,
    sizes: tuple[int, ...] = _H3_SIZES, resolutions: tuple[int, ...] = _H3_RESOLUTIONS,
) -> Iterator[tuple[str, int, str, int, list[Request]]]:
    """Yield (scenario, resolution, query_id, draw, requests) for one asset.

    The same geometry/seed rule is used for both synthetic block layouts, so
    their H3 cells, windows and masks are identical; the real Sentinel asset
    uses its own centred 4096-pixel AOI on the full native grid.
    """
    for scenario in scenarios:
        for res in resolutions:
            eligible = _eligible_cells(asset, res)
            if not eligible:
                raise RuntimeError(f"no eligible H3 r{res} cells in {asset.asset_id}")
            by_cell = {cell: (window, row, col) for cell, window, row, col in eligible}
            aoi = _aoi_window(asset)
            ar0, ac0, ar1, ac1 = aoi
            qr0 = ar0 + (ar1 - ar0) // 4
            qr1 = ar0 + 3 * (ar1 - ar0) // 4
            qc0 = ac0 + (ac1 - ac0) // 4
            qc1 = ac0 + 3 * (ac1 - ac0) // 4
            central = [
                cell for cell, _, row, col in eligible
                if qr0 <= row < qr1 and qc0 <= col < qc1
            ]

            for n in sizes:
                if len(eligible) < n:
                    raise RuntimeError(
                        f"{asset.asset_id}: only {len(eligible)} eligible r{res} cells, need {n}"
                    )
                if scenario == "compact" and len(central) < n:
                    raise RuntimeError(
                        f"{asset.asset_id}: central r{res} pool too small for compact n={n}"
                    )

                accepted: list[tuple[str, ...]] = []
                for draw in range(_DRAWS):
                    for attempt in range(32):
                        rng = _rng("h3", scenario, res, n, draw, attempt)
                        if scenario == "compact":
                            seed = central[rng.randrange(len(central))]
                            chosen = _compact_cells(seed, by_cell, n)
                            if len(chosen) < n:
                                seen = set(chosen)
                                rest = [c for c in central if c not in seen]
                                chosen += rng.sample(rest, n - len(chosen))
                        else:
                            chosen = rng.sample([c for c, _, _, _ in eligible], n)
                        signature = tuple(sorted(chosen))
                        if signature not in accepted:
                            accepted.append(signature)
                            break
                    else:  # pragma: no cover - astronomically unlikely
                        raise RuntimeError("could not produce distinct H3 draws")

                    cells = [(c, by_cell[c][0]) for c in chosen]
                    query_id = f"h3_{scenario}_r{res}_n{n}_d{draw}"
                    requests = _requests_from_cells(
                        asset,
                        query_id,
                        cells,
                        duplicate_fraction=_REPEAT_FRACTION if scenario == "repeated" else 0,
                        rng=rng,
                    )
                    yield scenario, res, query_id, draw, requests


# --------------------------------------------------------------------------- #
# controlled synthetic block regimes
# --------------------------------------------------------------------------- #
def _axis_positions(n: int, shifted: bool) -> list[int]:
    """Four non-adjacent block indices for the separated footprint."""
    stride = max(2, n // 4)
    while 3 * stride > n - 1 and stride > 1:
        stride -= 1
    base = [i * stride for i in range(4)]
    if shifted and base[-1] + 1 <= n - 1:
        base = [p + 1 for p in base]
    return base


def _contiguous_blocks(nbr: int, nbc: int, draw: int) -> list[tuple[int, int]]:
    max_r = nbr - 4
    max_c = nbc - 4
    sr = (draw * max_r) // 2
    sc = (draw * max_c) // 2
    return [(sr + r, sc + c) for r in range(4) for c in range(4)]


def _separated_blocks(nbr: int, nbc: int, draw: int) -> list[tuple[int, int]]:
    rows = _axis_positions(nbr, shifted=(draw == 2))
    cols = _axis_positions(nbc, shifted=(draw == 1))
    return [(r, c) for r in rows for c in cols]


def _controlled_requests(
    asset: Asset,
    query_id: str,
    blocks: list[tuple[int, int]],
) -> list[Request]:
    bh = int(asset.block_height)
    bw = int(asset.block_width)
    half_h, half_w = bh // 2, bw // 2
    if half_h <= 0 or half_w <= 0:
        raise ValueError("controlled workloads need blocks of at least 2x2")
    offsets = (
        (0, 0),
        (0, half_w),
        (half_h, 0),
        (half_h, half_w),
    )
    ordered = sorted(blocks)  # row-major, stable across footprints
    requests: list[Request] = []
    req_id = 0
    # Offset-major / block-minor: a block is revisited only after 15 others.
    for offset, (dr, dc) in enumerate(offsets):
        for br, bc in ordered:
            window = (
                br * bh + dr,
                bc * bw + dc,
                br * bh + dr + half_h,
                bc * bw + dc + half_w,
            )
            requests.append(
                Request(
                    req_id=req_id,
                    query_id=query_id,
                    cell_id=f"ctrl_r{br}c{bc}o{offset}",
                    asset_id=asset.asset_id,
                    band=1,
                    window=window,
                    mask=None,
                    requested_valid_pixels=0,
                )
            )
            req_id += 1
    return requests


def controlled_workloads(asset: Asset) -> Iterator[tuple[str, int, str, int, list[Request]]]:
    """Yield controlled (scenario, 0, query_id, draw, requests) cases.

    Both footprints have 64 requests over 16 unique blocks and 64 block
    touches.  Each request lies entirely inside one block and uses a
    (block/2) x (block/2) window, identical for all requests of that layout.
    """
    bh, bw = int(asset.block_height), int(asset.block_width)
    nbr = int(asset.height) // bh
    nbc = int(asset.width) // bw
    if nbr < 4 or nbc < 4:
        raise ValueError(
            f"{asset.asset_id}: controlled workloads need at least a 4x4 block grid"
        )
    for scenario, builder in (
        ("contiguous", _contiguous_blocks),
        ("separated", _separated_blocks),
    ):
        for draw in range(_DRAWS):
            blocks = builder(nbr, nbc, draw)
            if len(set(blocks)) != 16:
                raise RuntimeError(f"{scenario} draw {draw} did not produce 16 blocks")
            query_id = f"controlled_{scenario}_b{bw}_d{draw}"
            yield scenario, 0, query_id, draw, _controlled_requests(
                asset, query_id, blocks
            )


# --------------------------------------------------------------------------- #
# synthetic COGs and oracle
# --------------------------------------------------------------------------- #
def _synthetic_chunk(r0: int, r1: int, width: int) -> np.ndarray:
    """Deterministic integral texture; valid pixels are 1..60000, nodata is 0."""
    rows = np.arange(r0, r1, dtype=np.uint64)[:, None]
    cols = np.arange(width, dtype=np.uint64)[None, :]
    key = (
        ((rows >> 2) * np.uint64(73856093))
        ^ ((cols >> 2) * np.uint64(19349663))
        ^ (rows * np.uint64(31) + cols * np.uint64(17))
    )
    values = ((key * np.uint64(2654435761)) >> np.uint64(8)) % np.uint64(60000) + 1
    out = values.astype(np.uint16)
    pr0 = max(r0, _SYNTH_NODATA_R0)
    pr1 = min(r1, _SYNTH_NODATA_R1)
    if pr0 < pr1:
        out[pr0 - r0:pr1 - r0, _SYNTH_NODATA_C0:_SYNTH_NODATA_C1] = _SYNTH_NODATA
    return out


def _write_synthetic(path: Path, block_size: int) -> None:
    transform = Affine(
        _SYNTH_PIXEL, 0.0, _SYNTH_ORIGIN[0],
        0.0, -_SYNTH_PIXEL, _SYNTH_ORIGIN[1],
    )
    profile = {
        "driver": "COG",
        "width": _SYNTH_SIZE,
        "height": _SYNTH_SIZE,
        "count": 1,
        "dtype": "uint16",
        "crs": _SYNTH_CRS,
        "transform": transform,
        "nodata": _SYNTH_NODATA,
        "blocksize": int(block_size),
        "compress": "deflate",
        "predictor": 2,
        "BIGTIFF": "IF_SAFER",
    }
    tmp = path.with_name(f".{path.stem}.{os.getpid()}.tmp.tif")
    try:
        with rasterio.open(tmp, "w", **profile) as ds:
            for r0 in range(0, _SYNTH_SIZE, 512):
                r1 = min(r0 + 512, _SYNTH_SIZE)
                ds.write(
                    _synthetic_chunk(r0, r1, _SYNTH_SIZE),
                    1,
                    window=Window(0, r0, _SYNTH_SIZE, r1 - r0),
                )
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()


def make_synthetic(directory: Path) -> list[Asset]:
    """Write the two identical-pixel synthetic COG layouts and return assets."""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    assets: list[Asset] = []
    for block_size in _SYNTH_BLOCKS:
        path = directory / f"sys_4096_10m_utm52n_b{block_size}.tif"
        _write_synthetic(path, block_size)
        assets.append(load_asset(path, f"synthetic_b{block_size}"))
    return assets


def load_asset(path: Path, asset_id: str) -> Asset:
    """Describe one native single-band raster as an Asset."""
    path = Path(path)
    with rasterio.open(path) as ds:
        profile = ds.profile
        tf = ds.transform
        bounds = ds.bounds
        bh, bw = ds.block_shapes[0]
        itemsize = int(np.dtype(ds.dtypes[0]).itemsize)
        nodata = float(ds.nodata) if ds.nodata is not None else None
        compression = profile.get("compress")
        return Asset(
            asset_id=str(asset_id),
            variable=str(asset_id),
            year=0,
            uri=str(path),
            crs=str(profile["crs"]),
            transform=(tf.a, tf.b, tf.c, tf.d, tf.e, tf.f),
            width=int(profile["width"]),
            height=int(profile["height"]),
            count=int(profile["count"]),
            dtype=str(profile["dtype"]),
            nodata=nodata,
            block_width=int(bw),
            block_height=int(bh),
            compression=(str(compression).lower() if compression else None),
            driver=str(ds.driver),
            file_size=path.stat().st_size,
            bounds=(float(bounds.left), float(bounds.bottom),
                    float(bounds.right), float(bounds.top)),
            scene="",
            texture="",
            itemsize=itemsize,
        )


def oracle(asset: Asset, requests: Iterable[Request]) -> dict[int, np.ndarray]:
    """Read every requested native window directly with rasterio.

    This deliberately bypasses the tested Reader/executor path.  Raw values,
    including GDAL nodata values, are returned unchanged.
    """
    out: dict[int, np.ndarray] = {}
    cache: dict[tuple[int, WindowT], np.ndarray] = {}
    with rasterio.open(asset.uri) as ds:
        for req in requests:
            key = (int(req.band), req.window)
            arr = cache.get(key)
            if arr is None:
                r0, c0, r1, c1 = req.window
                arr = ds.read(
                    int(req.band),
                    window=Window(c0, r0, c1 - c0, r1 - r0),
                )
                cache[key] = arr
            out[int(req.req_id)] = arr
    return out
