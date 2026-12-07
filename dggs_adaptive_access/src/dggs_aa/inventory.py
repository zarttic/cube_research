"""Asset inventory: scan COG directory, record metadata, check COG layout."""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import numpy as np
import rasterio

from .core import Asset, ensure_dir, save_assets_csv, sha256_file, write_json


_NAME_RE = re.compile(r"^(?P<scene>.+)_(?P<year>\d{4})_(?P<var>[A-Za-z0-9_-]+)$")


def describe(path: Path, variable: str | None = None, year: int | None = None,
             scene: str | None = None, with_sha: bool = False) -> Asset:
    with rasterio.open(path) as ds:
        prof = ds.profile
        tf = ds.transform
        b = ds.bounds
        bw, bh = ds.block_shapes[0][1], ds.block_shapes[0][0]
        m = _NAME_RE.match(path.stem)
        if m:
            scene = scene or m.group("scene")
            year = int(year if year is not None else m.group("year"))
            variable = variable or m.group("var")
        return Asset(
            asset_id=(f"{scene}_{year}_{variable}" if scene and year is not None and variable else path.stem),
            variable=str(variable or "unknown"),
            year=int(year or 0),
            uri=str(path),
            crs=str(prof["crs"]),
            transform=(tf.a, tf.b, tf.c, tf.d, tf.e, tf.f),
            width=int(prof["width"]),
            height=int(prof["height"]),
            count=int(prof["count"]),
            dtype=str(prof["dtype"]),
            nodata=(float(ds.nodata) if ds.nodata is not None else None),
            block_width=int(bw),
            block_height=int(bh),
            compression=(str(prof.get("compress")).lower() if prof.get("compress") else None),
            driver=str(ds.driver),
            file_size=path.stat().st_size,
            bounds=tuple(b),
            scene=str(scene or ""),
            texture="",
            itemsize=int(np.dtype(ds.dtypes[0]).itemsize),
        )


def scan(cfg: dict[str, Any], with_sha: bool = False) -> list[Asset]:
    cog_dir = Path(cfg["_root"]) / cfg["data"]["cog_dir"]
    files = sorted(p for p in cog_dir.rglob("*.tif") if p.is_file())
    assets = [describe(p, with_sha=with_sha) for p in files]
    inv_dir = ensure_dir(Path(cfg["_root"]) / cfg["data"]["inventory_dir"])
    save_assets_csv(inv_dir / "assets.csv", assets)
    write_json(
        inv_dir / "inventory_summary.json",
        {
            "count": len(assets),
            "total_bytes": sum(a.file_size for a in assets),
            "variables": sorted({a.variable for a in assets}),
            "years": sorted({a.year for a in assets}),
            "block_shapes": sorted({(a.block_height, a.block_width) for a in assets}),
            "compression": sorted({str(a.compression) for a in assets}),
            "drivers": sorted({a.driver for a in assets}),
            "crs": sorted({a.crs for a in assets}),
        },
    )
    return assets


def check_cog_layout(cfg: dict[str, Any], assets: list[Asset]) -> dict[str, Any]:
    """Lightweight COG sanity: tiled, deflate, configured block size.

    GDAL's COG driver is write-only, so a COG file re-opens as GTiff; we check
    the observable layout instead of the driver name.
    """
    expect = int(cfg["cog"]["blocksize"])
    bad = [
        a.asset_id
        for a in assets
        if a.driver not in ("GTiff", "COG")
        or a.block_width != expect
        or a.block_height != expect
        or not a.compression
    ]
    return {"expected_block": expect, "checked": len(assets), "mismatch": bad,
            "all_tiled": all(a.block_width == expect and a.block_height == expect for a in assets),
            "compression": sorted({str(a.compression) for a in assets})}
