"""An append-only, native-pixel H3 × year × variable cube over immutable rasters."""
from __future__ import annotations

from collections import OrderedDict
from contextlib import ExitStack, closing
import json
import math
from pathlib import Path
import sqlite3
from typing import Iterable

import h3
import numpy as np
import rasterio
from rasterio.features import geometry_mask
from rasterio.windows import Window

from .core import Asset
from .cube_geometry import layout_key, layout_windows, prepare_cells
from .inventory import describe
from shapely.geometry import Polygon
from pyproj import Transformer

_SCHEMA = """
CREATE TABLE meta (mode TEXT NOT NULL CHECK (mode IN ('flat','shared')));
PRAGMA user_version=1;
CREATE TABLE cell (id TEXT PRIMARY KEY) WITHOUT ROWID;
CREATE TABLE layout (id INTEGER PRIMARY KEY, signature TEXT UNIQUE NOT NULL);
CREATE TABLE asset (
    id TEXT PRIMARY KEY, year INTEGER NOT NULL, variable TEXT NOT NULL, uri TEXT NOT NULL,
    layout INTEGER NOT NULL REFERENCES layout(id)
) WITHOUT ROWID;
CREATE INDEX asset_dimension ON asset(year, variable, layout);
CREATE TABLE window (
    layout INTEGER NOT NULL REFERENCES layout(id), cell TEXT NOT NULL REFERENCES cell(id),
    r0 INTEGER NOT NULL, c0 INTEGER NOT NULL, r1 INTEGER NOT NULL, c1 INTEGER NOT NULL,
    PRIMARY KEY (layout, cell)
) WITHOUT ROWID;
CREATE TABLE fact (
    asset TEXT NOT NULL REFERENCES asset(id), cell TEXT NOT NULL REFERENCES cell(id),
    valid_count INTEGER NOT NULL, total REAL NOT NULL,
    PRIMARY KEY (asset, cell)
) WITHOUT ROWID;
"""

_PLAN = """
WITH requested_cell AS (SELECT value AS id FROM json_each(?)),
requested_year AS (SELECT value AS year FROM json_each(?)),
requested_variable AS (SELECT value AS variable FROM json_each(?)),
matched AS (
    SELECT w.cell, a.year, a.variable, a.id, a.uri, w.r0, w.c0, w.r1, w.c1
    FROM requested_year AS y CROSS JOIN requested_variable AS v
    JOIN asset AS a ON a.year=y.year AND a.variable=v.variable
    JOIN window AS w ON w.layout=a.layout
    JOIN requested_cell AS c ON c.id=w.cell
)
SELECT c.id, y.year, v.variable, m.id, m.uri, m.r0, m.c0, m.r1, m.c1
FROM requested_cell AS c CROSS JOIN requested_year AS y CROSS JOIN requested_variable AS v
LEFT JOIN matched AS m ON m.cell=c.id AND m.year=y.year AND m.variable=v.variable
ORDER BY c.id, y.year, v.variable, m.id
"""

_POINT = """
SELECT a.id, a.uri, w.r0, w.c0, w.r1, w.c1
FROM asset AS a JOIN window AS w ON w.layout=a.layout
WHERE a.year=? AND a.variable=? AND w.cell=? ORDER BY a.id
"""
_FACTOR_ASSETS = """
SELECT a.id, a.year, a.variable, a.uri, a.layout
FROM json_each(?) AS y CROSS JOIN json_each(?) AS v
JOIN asset AS a ON a.year=y.value AND a.variable=v.value
ORDER BY a.year, a.variable, a.id
"""
_FACTOR_WINDOWS = """
SELECT w.layout, w.cell, w.r0, w.c0, w.r1, w.c1
FROM json_each(?) AS l CROSS JOIN json_each(?) AS c
JOIN window AS w ON w.layout=l.value AND w.cell=c.value
ORDER BY w.layout, w.cell
"""


def _record(cell, year, var, aid=None, uri=None, window=None):
    return dict(cell_id=cell, year=year, variable=var, asset_id=aid, uri=uri, window=window)


def expand_plan(factored: dict) -> list[dict]:
    """Expand a JSON-round-trippable factor plan into stable native-window records."""
    slots = {}
    for aid, year, var, uri, layout in factored["assets"]:
        slots.setdefault((year, var), []).append((aid, uri, layout))
    windows = {(layout, cell): tuple(win) for layout, cell, *win in factored["windows"]}
    rows = []
    for cell in factored["cells"]:
        for year in factored["years"]:
            for var in factored["variables"]:
                before = len(rows)
                for aid, uri, layout in slots.get((year, var), ()):
                    if (win := windows.get((layout, cell))) is not None:
                        rows.append(_record(cell, year, var, aid, uri, win))
                if before == len(rows):
                    rows.append(_record(cell, year, var))
    return rows


class Cube:
    """Persistent catalog. Covered cells are fixed at creation; assets are append-only."""

    def __init__(self, db: sqlite3.Connection):
        self._db = db
        self._db.execute("PRAGMA foreign_keys=ON")
        if db.execute("PRAGMA user_version").fetchone()[0] != 1:
            raise ValueError("unsupported cube schema or statistics rule version")
        self._db.execute("PRAGMA synchronous=FULL")
        self.mode, = db.execute("SELECT mode FROM meta").fetchone()
        self._cells = frozenset(row[0] for row in db.execute("SELECT id FROM cell"))
        self._prepared = None

    @classmethod
    def create(cls, path: Path, cells: Iterable[str], *, mode: str = "shared") -> Cube:
        ids = tuple(sorted({c.lower() for c in cells}))
        if not ids or not all(h3.is_valid_cell(c) for c in ids):
            raise ValueError("cube requires at least one valid H3 cell")
        if mode not in ("flat", "shared"):
            raise ValueError(f"unknown cube mode: {mode}")
        prepared = prepare_cells(ids)
        path = Path(path)
        path.touch(exist_ok=False)
        db = sqlite3.connect(path)
        try:
            db.executescript(_SCHEMA)
            with db:
                db.execute("INSERT INTO meta VALUES (?)", (mode,))
                db.executemany("INSERT INTO cell VALUES (?)", ((c,) for c in ids))
            cube = cls(db)
            cube._prepared = prepared
            return cube
        except BaseException:
            db.close()
            path.unlink()
            raise

    @classmethod
    def open(cls, path: Path) -> Cube:
        db = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=rw", uri=True)
        try:
            return cls(db)
        except BaseException:
            db.close()
            raise

    def __enter__(self) -> Cube:
        return self

    def __exit__(self, *_exc) -> None:
        self._db.close()

    def append(self, assets: Iterable[Asset]) -> dict[str, int]:
        """Atomically add asset records and mappings for new layout owners."""
        db = self._db
        inserted = dict(assets=0, layouts=0, windows=0)
        layouts = {}
        with db:
            db.execute("BEGIN IMMEDIATE")
            for asset in assets:
                if asset.count != 1:
                    raise ValueError(f"{asset.asset_id}: expected a single-band asset")
                key = layout_key(asset) if self.mode == "shared" else asset.asset_id
                owner = layouts.get(key)
                if owner is None:
                    signature = json.dumps(key, separators=(",", ":"), allow_nan=False)
                    row = db.execute("SELECT id FROM layout WHERE signature=?", (signature,)).fetchone()
                    if row is None:
                        owner = db.execute("INSERT INTO layout(signature) VALUES(?)", (signature,)).lastrowid
                        if self._prepared is None:
                            self._prepared = prepare_cells(tuple(sorted(self._cells)))
                        windows = layout_windows(asset, self._prepared)
                        db.executemany("INSERT INTO window VALUES(?,?,?,?,?,?)",
                                       ((owner, cell, *win) for cell, win in windows))
                        inserted["layouts"] += 1
                        inserted["windows"] += len(windows)
                    else:
                        owner = row[0]
                    layouts[key] = owner
                db.execute("INSERT INTO asset VALUES(?,?,?,?,?)",
                           (asset.asset_id, asset.year, asset.variable, asset.uri, owner))
                inserted["assets"] += 1
        return inserted

    def counts(self) -> dict[str, int]:
        return {label: self._db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                for label, table in (("assets", "asset"), ("layouts", "layout"),
                                     ("windows", "window"), ("cells", "cell"))}

    def _axes(self, cells, years, variables):
        ids = sorted({c.lower() for c in cells})
        outside = set(ids) - self._cells
        if outside:
            raise ValueError(f"cells not registered in cube: {', '.join(sorted(outside))}")
        return ids, sorted(set(years)), sorted(set(variables))

    def plan(self, cells: Iterable[str], years: Iterable[int], variables: Iterable[str], *,
             lookup: str = "batch") -> list[dict]:
        axes = self._axes(cells, years, variables)
        if lookup == "batch":
            return [_record(cell, year, var, aid, uri, None if aid is None else (r0, c0, r1, c1))
                    for cell, year, var, aid, uri, r0, c0, r1, c1 in
                    self._db.execute(_PLAN, tuple(map(json.dumps, axes)))]
        if lookup != "points":
            raise ValueError(f"unknown lookup: {lookup}")
        rows = []
        for cell in axes[0]:
            for year in axes[1]:
                for var in axes[2]:
                    before = len(rows)
                    rows.extend(_record(cell, year, var, aid, uri, (r0, c0, r1, c1))
                                for aid, uri, r0, c0, r1, c1 in
                                self._db.execute(_POINT, (year, var, cell)))
                    if len(rows) == before:
                        rows.append(_record(cell, year, var))
        return rows

    def factor_plan(self, cells: Iterable[str], years: Iterable[int], variables: Iterable[str]) -> dict:
        """Encode assets and layout-owned windows separately, without expanding the product."""
        ids, ys, vs = self._axes(cells, years, variables)
        db = self._db
        # Both reads see the same catalog even if another connection appends assets.
        with db:
            db.execute("BEGIN")
            assets = db.execute(_FACTOR_ASSETS, (json.dumps(ys), json.dumps(vs))).fetchall()
            layouts = sorted({r[4] for r in assets})
            windows = db.execute(_FACTOR_WINDOWS, (json.dumps(layouts), json.dumps(ids))).fetchall()
        covered = {r[0] for r in windows}
        return dict(cells=ids, years=ys, variables=vs,
                    assets=[r for r in assets if r[4] in covered], windows=windows)

    def read(self, cells: Iterable[str], years: Iterable[int], variables: Iterable[str]):
        """Yield plan record, native array and validity mask without resampling."""
        return self._read_plan(self.plan(cells, years, variables))

    def _read_plan(self, plan):
        handles = OrderedDict()
        polygons = {}
        transformers = {}
        with ExitStack() as stack:
            self.last_io = {"opens": 0, "reads": 0}
            def close_all():
                for ds in handles.values():
                    ds.close()
            stack.callback(close_all)
            for row in plan:
                uri = row["uri"]
                if uri is None:
                    yield row, None, None
                    continue
                if uri in handles:
                    handles.move_to_end(uri)
                else:
                    if len(handles) == 8:
                        handles.popitem(last=False)[1].close()
                    handles[uri] = rasterio.open(uri)
                    self.last_io["opens"] += 1
                ds = handles[uri]
                key = row["cell_id"], ds.crs
                polygon = polygons.get(key)
                if polygon is None:
                    if ds.crs not in transformers:
                        transformers[ds.crs] = Transformer.from_crs("EPSG:4326", ds.crs, always_xy=True)
                    lat, lon = zip(*h3.cell_to_boundary(key[0]))
                    x, y = transformers[ds.crs].transform(lon, lat)
                    polygon = polygons[key] = Polygon(zip(x, y))
                r0, c0, r1, c1 = row["window"]
                win = Window(c0, r0, c1 - c0, r1 - r0)
                array = ds.read(1, window=win, masked=True)
                self.last_io["reads"] += 1
                mask = geometry_mask([polygon], out_shape=array.shape, transform=ds.window_transform(win),
                                     all_touched=False, invert=True)
                if array.mask is not np.ma.nomask:
                    mask &= ~array.mask
                if np.issubdtype(array.dtype, np.floating):
                    mask &= np.isfinite(array.data)
                yield row, array.data, mask

    def stats(self, cells: Iterable[str], years: Iterable[int], variables: Iterable[str], *,
              reuse: bool = False, lookup: str = "batch", access: str = "asset") -> list[dict]:
        """Materialize native-pixel facts by immutable asset ID and registered cell."""
        plan = self.plan(cells, years, variables, lookup=lookup)
        cached = {}
        if reuse:
            targets = {(r["asset_id"], r["cell_id"]) for r in plan if r["asset_id"] is not None}
            if targets:
                cached = {(aid, cell): (count, total) for aid, cell, count, total in self._db.execute(
                    "SELECT f.asset, f.cell, f.valid_count, f.total FROM json_each(?) AS j "
                    "JOIN fact AS f ON f.asset=json_extract(j.value, '$[0]') "
                    "AND f.cell=json_extract(j.value, '$[1]')", (json.dumps(sorted(targets)),))}
        missing = (r for r in plan if r["asset_id"] is not None
                   and (r["asset_id"], r["cell_id"]) not in cached)
        if access == "asset":
            missing = sorted(missing, key=lambda r: r["uri"])
        elif access != "ordered":
            raise ValueError(f"unknown access mode: {access}")
        computed = {}
        with closing(self._read_plan(missing)) as reads:
            for row, array, mask in reads:
                count = int(np.count_nonzero(mask))
                total = float(np.sum(array, where=mask, dtype=np.float64))
                if not math.isfinite(total):
                    raise OverflowError("native pixel sum is not finite")
                computed[row["asset_id"], row["cell_id"]] = count, total
        if reuse and computed:
            with self._db:
                self._db.executemany("INSERT INTO fact VALUES(?,?,?,?) ON CONFLICT DO NOTHING",
                                     ((aid, cell, count, total)
                                      for (aid, cell), (count, total) in computed.items()))
        cached.update(computed)
        rows = []
        for row in plan:
            count, total = cached.get((row["asset_id"], row["cell_id"]), (None, None))
            rows.append(dict(row, valid_count=count, sum=total, mean=total / count if count else None))
        return rows

    def clear_stats(self) -> None:
        with self._db:
            self._db.execute("DELETE FROM fact")

    def stat_cache_counts(self) -> int:
        return self._db.execute("SELECT COUNT(*) FROM fact").fetchone()[0]


def assets_from_manifest(path: Path) -> Iterable[Asset]:
    """Discover native metadata from assets explicitly listed in a JSON manifest."""
    for item in json.loads(path.read_text(encoding="utf-8"))["assets"]:
        uri = (path.parent / item["path"]).resolve(strict=True)
        asset = describe(uri, variable=item["variable"], year=int(item["year"]))
        asset.asset_id = item["id"]
        yield asset
