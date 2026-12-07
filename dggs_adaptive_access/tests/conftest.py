from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest
import rasterio
from rasterio.transform import from_origin


def write_cog(path: Path, width: int = 640, height: int = 640, blocksize: int = 128,
              origin=(500000.0, 5000000.0), pixel: float = 30.0, texture: str = "gradient",
              seed: int = 0, nodata=-1) -> Path:
    transform = from_origin(origin[0], origin[1], pixel, pixel)
    rr = np.arange(height, dtype=np.int64)[:, None]
    cc = np.arange(width, dtype=np.int64)[None, :]
    if texture == "gradient":
        arr = ((rr * width + cc) % (2**31 - 1)).astype("int32")
    elif texture == "constant":
        arr = np.full((height, width), 42, dtype="int32")
    else:
        arr = np.random.default_rng(seed).integers(1, 2**31 - 1, size=(height, width), dtype=np.int32)
    with rasterio.open(
        path, "w", driver="COG", width=width, height=height, count=1, dtype="int32",
        crs="EPSG:32652", transform=transform, nodata=nodata,
        BLOCKSIZE=blocksize, COMPRESS="DEFLATE", OVERVIEWS="NONE",
    ) as ds:
        ds.write(arr, 1)
    return path


@pytest.fixture()
def monotonic_asset(tmp_path):
    from dggs_aa.inventory import describe

    p = write_cog(tmp_path / "mono_2000_NDVI.tif")
    return describe(p, variable="NDVI", year=2000, scene="mono")


@pytest.fixture()
def make_asset(tmp_path):
    from dggs_aa.inventory import describe

    def _make(name="s00_2000_NDVI", width=640, height=640, blocksize=128, texture="gradient", seed=0):
        p = write_cog(tmp_path / f"{name}.tif", width=width, height=height,
                      blocksize=blocksize, texture=texture, seed=seed)
        scene, year, var = name.split("_")
        return describe(p, variable=var, year=int(year), scene=scene)
    return _make


@pytest.fixture()
def mini_cfg():
    return {
        "seed": 1,
        "cog": {"blocksize": 128, "compression": "DEFLATE"},
        "grid": {"system": "h3", "resolution": 8},
        "execution": {
            "methods": ["B0", "B10", "B3", "B4", "B11", "B5", "B6", "Ours"],
            "threads": 1, "memory_budget_mib": 64, "gdal_cache_mib": 16,
            "repeats": 1, "b11_k": 4, "b5_ratio": 1.25, "drop_page_cache": False,
            "cache_mode": "warm",
        },
        "output": {"root": "results"},
        "_root": ".",
    }
