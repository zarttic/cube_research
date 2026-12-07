"""Core data types, paths, timing and small IO helpers.

Kept dependency-light on purpose: the pilot must run on both compute nodes
without a scheduler.  All persistent artefacts are JSON/CSV/Parquet.
"""
from __future__ import annotations

import csv
import hashlib
import json
import os
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Iterable

import numpy as np
from rasterio.windows import Window


# --------------------------------------------------------------------------- #
# paths / config
# --------------------------------------------------------------------------- #
def project_root() -> Path:
    return Path(__file__).resolve().parents[2]


def resolve(path: str | Path | None, root: Path | None = None) -> Path | None:
    if path is None:
        return None
    p = Path(path)
    return p if p.is_absolute() else (root or project_root()) / p


def load_config(path: str | Path) -> dict[str, Any]:
    import yaml

    with open(path, "r", encoding="utf-8") as fh:
        cfg = yaml.safe_load(fh)
    cfg["_config_path"] = str(Path(path).resolve())
    cfg["_root"] = str(project_root())
    return cfg


def ensure_dir(p: Path) -> Path:
    p.mkdir(parents=True, exist_ok=True)
    return p


def write_json(path: str | Path, obj: Any) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "w", encoding="utf-8") as fh:
        json.dump(obj, fh, ensure_ascii=False, indent=2, default=_json_default)


def read_json(path: str | Path, default: Any = None) -> Any:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except FileNotFoundError:
        return default


def _json_default(o: Any) -> Any:
    if isinstance(o, (np.integer,)):
        return int(o)
    if isinstance(o, (np.floating,)):
        return float(o)
    if isinstance(o, np.ndarray):
        return o.tolist()
    if isinstance(o, Path):
        return str(o)
    raise TypeError(type(o))


def sha256_file(path: str | Path, chunk: int = 1 << 20) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            b = fh.read(chunk)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def sha256_json(obj: Any) -> str:
    return hashlib.sha256(
        json.dumps(obj, sort_keys=True, default=_json_default).encode()
    ).hexdigest()


# --------------------------------------------------------------------------- #
# windows
# --------------------------------------------------------------------------- #
WindowT = tuple[int, int, int, int]  # r0, c0, r1, c1 (half open)


def win_area(w: WindowT) -> int:
    return max(0, w[2] - w[0]) * max(0, w[3] - w[1])


def win_union(a: WindowT, b: WindowT) -> WindowT:
    return (min(a[0], b[0]), min(a[1], b[1]), max(a[2], b[2]), max(a[3], b[3]))


def win_intersects(a: WindowT, b: WindowT) -> bool:
    return a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]


def win_intersection(a: WindowT, b: WindowT) -> WindowT | None:
    r0, c0 = max(a[0], b[0]), max(a[1], b[1])
    r1, c1 = min(a[2], b[2]), min(a[3], b[3])
    if r1 <= r0 or c1 <= c0:
        return None
    return (r0, c0, r1, c1)


def to_rasterio_window(w: WindowT) -> Window:
    return Window(col_off=w[1], row_off=w[0], width=w[3] - w[1], height=w[2] - w[0])


def clamp_window(w: WindowT, height: int, width: int) -> WindowT:
    r0 = max(0, min(int(w[0]), height))
    c0 = max(0, min(int(w[1]), width))
    r1 = max(r0, min(int(w[2]), height))
    c1 = max(c0, min(int(w[3]), width))
    return (r0, c0, r1, c1)


# --------------------------------------------------------------------------- #
# timing / process IO
# --------------------------------------------------------------------------- #
class Stopwatch:
    def __init__(self) -> None:
        self.t0 = time.perf_counter_ns()
        self.last = self.t0

    def lap_ms(self) -> float:
        now = time.perf_counter_ns()
        dt = (now - self.last) / 1e6
        self.last = now
        return dt

    def ms(self) -> float:
        return (time.perf_counter_ns() - self.t0) / 1e6


def proc_io() -> dict[str, int]:
    """Per-process IO counters from /proc (Linux only)."""
    out = {"rchar": 0, "wchar": 0, "read_bytes": 0, "write_bytes": 0}
    try:
        with open("/proc/self/io", "r", encoding="ascii") as fh:
            for line in fh:
                k, v = line.split(":")
                if k in out:
                    out[k] = int(v)
    except OSError:
        pass
    return out


def io_delta(before: dict[str, int], after: dict[str, int]) -> dict[str, int]:
    return {k: after.get(k, 0) - before.get(k, 0) for k in before}


def peak_rss_bytes() -> int:
    import resource

    return int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss) * 1024


def drop_page_cache_for(paths: Iterable[str]) -> int:
    """Ask the kernel to evict page cache for specific files.

    Scoped to files we own (POSIX_FADV_DONTNEED); never touches system-wide
    drop_caches.  Returns the number of files successfully advised.
    """
    advised = 0
    for p in paths:
        try:
            fd = os.open(p, os.O_RDONLY)
        except OSError:
            continue
        try:
            os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
            advised += 1
        except (AttributeError, OSError):
            pass
        finally:
            os.close(fd)
    return advised


# --------------------------------------------------------------------------- #
# data types
# --------------------------------------------------------------------------- #
@dataclass
class Asset:
    asset_id: str
    variable: str
    year: int
    uri: str
    crs: str
    transform: tuple[float, float, float, float, float, float]
    width: int
    height: int
    count: int
    dtype: str
    nodata: float | None
    block_width: int
    block_height: int
    compression: str | None
    driver: str
    file_size: int
    bounds: tuple[float, float, float, float]
    scene: str = ""
    texture: str = ""
    itemsize: int = 4

    def to_row(self) -> dict[str, Any]:
        d = asdict(self)
        d["transform"] = ",".join(f"{v:.12g}" for v in self.transform)
        d["bounds"] = ",".join(f"{v:.6f}" for v in self.bounds)
        return d

    @classmethod
    def from_row(cls, row: dict[str, Any]) -> "Asset":
        d = dict(row)
        tf = d["transform"]
        if isinstance(tf, str):
            d["transform"] = tuple(float(v) for v in tf.split(","))
        bd = d["bounds"]
        if isinstance(bd, str):
            d["bounds"] = tuple(float(v) for v in bd.split(","))
        for k in ("year", "width", "height", "count", "block_width", "block_height", "file_size", "itemsize"):
            if d.get(k) is not None:
                d[k] = int(d[k])
        for k in ("nodata",):
            if d.get(k) in ("", "None", None):
                d[k] = None
            else:
                d[k] = float(d[k])
        return cls(**{k: d[k] for k in cls.__dataclass_fields__ if k in d})


@dataclass
class Request:
    req_id: int
    query_id: str
    cell_id: str
    asset_id: str
    band: int
    window: WindowT
    mask: np.ndarray | None = None
    requested_valid_pixels: int = 0

    def key(self) -> tuple:
        return (self.asset_id, self.band, self.window)


@dataclass
class Group:
    asset_id: str
    band: int
    requests: list[Request] = field(default_factory=list)


ASSET_COLUMNS = list(Asset.__dataclass_fields__.keys())


def save_assets_csv(path: str | Path, assets: list[Asset]) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    rows = [a.to_row() for a in assets]
    with open(p, "w", newline="", encoding="utf-8") as fh:
        wr = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
        wr.writeheader()
        wr.writerows(rows)


def load_assets_csv(path: str | Path) -> list[Asset]:
    with open(path, "r", encoding="utf-8") as fh:
        return [Asset.from_row(r) for r in csv.DictReader(fh)]
