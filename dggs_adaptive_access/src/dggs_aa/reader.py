"""Unified raster reader with counters.

Every method goes through this reader, so open/read call counts, decoded pixel
estimates and wall time are measured identically.  GDAL options are fixed per
run (threads, block cache) and shared by all baselines.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field

import numpy as np
import rasterio
from rasterio.windows import Window

from .core import Asset, WindowT, win_area


@dataclass
class ReadStats:
    open_calls: int = 0
    close_calls: int = 0
    read_calls: int = 0
    pixels_read: int = 0
    bytes_read: int = 0
    open_ms: float = 0.0
    read_ms: float = 0.0
    reconstruct_ms: float = 0.0
    mask_ms: float = 0.0
    plan_ms: float = 0.0

    def add(self, other: "ReadStats") -> None:
        for k in (
            "open_calls",
            "close_calls",
            "read_calls",
            "pixels_read",
            "bytes_read",
        ):
            setattr(self, k, getattr(self, k) + getattr(other, k))
        for k in ("open_ms", "read_ms", "reconstruct_ms", "mask_ms", "plan_ms"):
            setattr(self, k, getattr(self, k) + getattr(other, k))


class Reader:
    def __init__(
        self,
        assets: dict[str, Asset],
        cache_mib: int = 32,
        threads: int = 1,
        reuse_datasets: bool = True,
    ) -> None:
        self.assets = assets
        self.reuse_datasets = reuse_datasets
        self.stats = ReadStats()
        self._ds: dict[str, rasterio.DatasetReader] = {}
        self.env = rasterio.Env(
            GDAL_CACHEMAX=int(cache_mib) * 1024 * 1024,  # Rasterio's integer option uses bytes.
            GDAL_NUM_THREADS=int(threads),
            GDAL_HTTP_MULTIRANGE="YES",
            GDAL_HTTP_MERGE_CONSECUTIVE_RANGES="YES",
            GDAL_DISABLE_READDIR_ON_OPEN="EMPTY_DIR",
        )
        self._env_entered = False

    def __enter__(self) -> "Reader":
        self.env.__enter__()
        self._env_entered = True
        return self

    def __exit__(self, *exc) -> None:
        self.close()
        if self._env_entered:
            self.env.__exit__(*exc)
            self._env_entered = False

    def _open(self, asset: Asset) -> rasterio.DatasetReader:
        t0 = time.perf_counter()
        ds = rasterio.open(asset.uri)
        self.stats.open_calls += 1
        self.stats.open_ms += (time.perf_counter() - t0) * 1e3
        return ds

    def dataset(self, asset: Asset) -> rasterio.DatasetReader:
        if not self.reuse_datasets:
            raise RuntimeError("dataset reuse disabled; use read_fresh")
        ds = self._ds.get(asset.asset_id)
        if ds is None:
            ds = self._open(asset)
            self._ds[asset.asset_id] = ds
        return ds

    def read(self, asset: Asset, window: WindowT, band: int = 1) -> np.ndarray:
        ds = self.dataset(asset)
        return self._read_ds(ds, window, band, asset)

    def read_fresh(self, asset: Asset, window: WindowT, band: int = 1) -> np.ndarray:
        """Independent open -> read -> close (B10 workflow)."""
        ds = self._open(asset)
        try:
            return self._read_ds(ds, window, band, asset)
        finally:
            ds.close()
            self.stats.close_calls += 1

    def _read_ds(self, ds, window: WindowT, band: int, asset: Asset) -> np.ndarray:
        t0 = time.perf_counter()
        arr = ds.read(
            band,
            window=Window(col_off=window[1], row_off=window[0],
                          width=window[3] - window[1], height=window[2] - window[0]),
        )
        dt = (time.perf_counter() - t0) * 1e3
        self.stats.read_ms += dt
        self.stats.read_calls += 1
        self.stats.pixels_read += win_area(window)
        self.stats.bytes_read += win_area(window) * asset.itemsize
        return arr

    def close(self) -> None:
        for ds in self._ds.values():
            try:
                ds.close()
            except Exception:  # pragma: no cover - defensive
                pass
            self.stats.close_calls += 1
        self._ds.clear()
