"""PostgreSQL catalog for products, immutable slices, scopes and cell facts.

Facts are additive states, not precomputed means: ``sum_value_weight`` and
``weight_sum`` in native projected pixel units. A published mean is always
derived by division at read time. Cells without any valid pixel are stored with
``state='empty'`` so "no data" is distinguishable from "not computed".
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from .errors import CubeError

METHOD_VERSION = "cell_fact_v1_native_area"
SCHEMA_VERSION = 1


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def digest_json(obj: Any) -> str:
    return hashlib.sha256(
        json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str).encode()
    ).hexdigest()


def fast_digest(path: str | Path) -> str:
    """Cheap content identity: size, mtime and both file ends.

    Full SHA-256 is available with ``full_digest``; the default is fast enough
    for a catalog of hundreds of multi-hundred-MB scenes.
    """

    p = Path(path)
    stat = p.stat()
    h = hashlib.sha256()
    h.update(f"{stat.st_size}|{stat.st_mtime_ns}".encode())
    with p.open("rb") as stream:
        h.update(stream.read(64 * 1024))
        if stat.st_size > 64 * 1024:
            stream.seek(max(0, stat.st_size - 64 * 1024))
            h.update(stream.read(64 * 1024))
    return "fast:" + h.hexdigest()


def full_digest(path: str | Path, chunk: int = 4 * 1024 * 1024) -> str:
    h = hashlib.sha256()
    with Path(path).open("rb") as stream:
        while True:
            block = stream.read(chunk)
            if not block:
                break
            h.update(block)
    return "sha256:" + h.hexdigest()


class CubeCatalog:
    def __init__(self, database_url: str | None = None) -> None:
        database_url = database_url or os.environ.get("SANDCUBE_DATABASE_URL")
        if not database_url:
            raise RuntimeError("Set SANDCUBE_DATABASE_URL to the PostgreSQL catalog.")
        self._lock = threading.RLock()
        self._pool = ConnectionPool(database_url, kwargs={"row_factory": dict_row},
                                    min_size=0, max_size=8, timeout=10, open=True,
                                    check=ConnectionPool.check_connection)
        try:
            self._init()
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        self._pool.close()

    @contextmanager
    def connect(self):
        with self._pool.connection() as db:
            yield db

    def _init(self) -> None:
        with self.connect() as db:
            db.execute("SELECT pg_advisory_xact_lock(hashtextextended(current_schema(), 0))")
            db.execute(
                """
                CREATE TABLE IF NOT EXISTS meta (
                    key TEXT PRIMARY KEY, value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS products (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    variable TEXT NOT NULL,
                    kind TEXT NOT NULL CHECK(kind IN ('continuous','categorical')),
                    spec_json TEXT NOT NULL,
                    classes_json TEXT,
                    unit TEXT,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS layouts (
                    id TEXT PRIMARY KEY,
                    crs TEXT NOT NULL,
                    affine_json TEXT NOT NULL,
                    width INTEGER NOT NULL,
                    height INTEGER NOT NULL,
                    block_width INTEGER NOT NULL,
                    block_height INTEGER NOT NULL,
                    itemsize INTEGER NOT NULL,
                    bbox_json TEXT NOT NULL,
                    footprint_wkb BYTEA NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS slices (
                    id TEXT PRIMARY KEY,
                    product_id TEXT NOT NULL REFERENCES products(id) ON DELETE CASCADE,
                    period TEXT,
                    acquired_at TEXT,
                    uri TEXT NOT NULL,
                    layout_id TEXT NOT NULL REFERENCES layouts(id),
                    band_map_json TEXT NOT NULL,
                    digest TEXT NOT NULL,
                    meta_json TEXT NOT NULL,
                    worker TEXT,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS slices_product_period
                    ON slices(product_id, period);
                CREATE TABLE IF NOT EXISTS scopes (
                    id TEXT PRIMARY KEY,
                    digest TEXT NOT NULL,
                    geometry_wkb BYTEA NOT NULL,
                    bbox_json TEXT NOT NULL,
                    area_m2 DOUBLE PRECISION NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS windows (
                    layout_id TEXT NOT NULL,
                    cell_id TEXT NOT NULL,
                    resolution INTEGER NOT NULL,
                    r0 INTEGER NOT NULL, c0 INTEGER NOT NULL,
                    r1 INTEGER NOT NULL, c1 INTEGER NOT NULL,
                    pad_px INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY(layout_id, cell_id)
                );
                CREATE TABLE IF NOT EXISTS facts (
                    product_id TEXT NOT NULL,
                    slice_id TEXT NOT NULL,
                    variable TEXT NOT NULL,
                    period TEXT,
                    cell_id TEXT NOT NULL,
                    resolution INTEGER NOT NULL,
                    scope_id TEXT NOT NULL,
                    method_version TEXT NOT NULL,
                    state TEXT NOT NULL,
                    total_area_m2 DOUBLE PRECISION NOT NULL,
                    valid_area_m2 DOUBLE PRECISION NOT NULL,
                    weight_sum DOUBLE PRECISION NOT NULL,
                    sum_value_weight DOUBLE PRECISION,
                    pixel_count INTEGER NOT NULL,
                    class_area_json TEXT,
                    min_value DOUBLE PRECISION,
                    max_value DOUBLE PRECISION,
                    geometry_area_m2 DOUBLE PRECISION NOT NULL,
                    coverage_error DOUBLE PRECISION NOT NULL,
                    run_id TEXT,
                    worker TEXT,
                    computed_at TEXT NOT NULL,
                    PRIMARY KEY(product_id, slice_id, cell_id, scope_id, method_version)
                );
                CREATE INDEX IF NOT EXISTS facts_cell
                    ON facts(product_id, cell_id, scope_id);
                CREATE TABLE IF NOT EXISTS runs (
                    id TEXT PRIMARY KEY,
                    kind TEXT NOT NULL,
                    status TEXT NOT NULL,
                    request_json TEXT NOT NULL,
                    stats_json TEXT,
                    error TEXT,
                    created_at TEXT NOT NULL,
                    finished_at TEXT
                );
                """
            )
            db.execute(
                "INSERT INTO meta(key,value) VALUES('schema_version',%s) ON CONFLICT (key) DO NOTHING",
                (str(SCHEMA_VERSION),),
            )
            row = db.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
            if row["value"] != str(SCHEMA_VERSION):
                raise RuntimeError(f'Unsupported catalog schema version: {row["value"]}')

    @staticmethod
    def _lock_record(db, table: str, key: str) -> None:
        db.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (f"{table}:{key}",))

    # ---------------------------------------------------------------- products
    def put_product(self, *, product_id: str, name: str, variable: str, kind: str,
                    spec: dict, classes: list[dict] | None, unit: str | None) -> None:
        if kind not in ("continuous", "categorical"):
            raise CubeError("产品类型必须是 continuous 或 categorical。", code="CUBE_BAD_PRODUCT")
        with self._lock, self.connect() as db:
            self._lock_record(db, "products", product_id)
            row = db.execute("SELECT id, spec_json, kind, variable FROM products WHERE id=%s",
                             (product_id,)).fetchone()
            if row is not None:
                if json.loads(row["spec_json"]) != spec or row["kind"] != kind or row["variable"] != variable:
                    raise CubeError(
                        f"产品 {product_id} 已存在且定义不同；请使用新的产品 ID。",
                        status=409, code="CUBE_PRODUCT_CONFLICT",
                    )
                return
            db.execute(
                "INSERT INTO products(id,name,variable,kind,spec_json,classes_json,unit,created_at)"
                " VALUES(%s,%s,%s,%s,%s,%s,%s,%s)",
                (product_id, name, variable, kind,
                 json.dumps(spec, ensure_ascii=False, sort_keys=True),
                 json.dumps(classes, ensure_ascii=False) if classes is not None else None,
                 unit, now_iso()),
            )

    def get_product(self, product_id: str) -> dict | None:
        with self.connect() as db:
            row = db.execute("SELECT * FROM products WHERE id=%s", (product_id,)).fetchone()
        return self._product_row(row) if row else None

    def list_products(self) -> list[dict]:
        with self.connect() as db:
            rows = db.execute("SELECT * FROM products ORDER BY id").fetchall()
        return [self._product_row(row) for row in rows]

    @staticmethod
    def _product_row(row: dict) -> dict:
        return {
            "id": row["id"], "name": row["name"], "variable": row["variable"],
            "kind": row["kind"], "spec": json.loads(row["spec_json"]),
            "classes": json.loads(row["classes_json"]) if row["classes_json"] else None,
            "unit": row["unit"], "createdAt": row["created_at"],
        }

    # ----------------------------------------------------------------- layouts
    def put_layout(self, *, layout_id: str, crs: str, affine: Iterable[float],
                   width: int, height: int, block_width: int, block_height: int,
                   itemsize: int, bbox: Iterable[float], footprint_wkb: bytes) -> None:
        with self._lock, self.connect() as db:
            db.execute(
                "INSERT INTO layouts(id,crs,affine_json,width,height,block_width,block_height,"
                "itemsize,bbox_json,footprint_wkb,created_at) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)"
                " ON CONFLICT (id) DO NOTHING",
                (layout_id, crs, json.dumps([float(v) for v in affine]),
                 int(width), int(height), int(block_width), int(block_height), int(itemsize),
                 json.dumps([float(v) for v in bbox]), bytes(footprint_wkb), now_iso()),
            )

    def get_layout(self, layout_id: str) -> dict | None:
        with self.connect() as db:
            row = db.execute("SELECT * FROM layouts WHERE id=%s", (layout_id,)).fetchone()
        if row is None:
            return None
        return {
            "id": row["id"], "crs": row["crs"], "affine": tuple(json.loads(row["affine_json"])),
            "width": row["width"], "height": row["height"],
            "blockWidth": row["block_width"], "blockHeight": row["block_height"],
            "itemsize": row["itemsize"], "bbox": json.loads(row["bbox_json"]),
            "footprintWkb": bytes(row["footprint_wkb"]),
        }

    # ------------------------------------------------------------------ slices
    def put_slice(self, *, slice_id: str, product_id: str, period: str | None,
                  acquired_at: str | None, uri: str, layout_id: str, band_map: dict,
                  digest: str, meta: dict, worker: str | None = None,
                  replace: bool = False) -> str:
        with self._lock, self.connect() as db:
            self._lock_record(db, "slices", slice_id)
            row = db.execute("SELECT product_id, digest, worker, uri FROM slices WHERE id=%s",
                             (slice_id,)).fetchone()
            if row is not None:
                if row["product_id"] != product_id:
                    raise CubeError(
                        f"切片 {slice_id} 已属于产品 {row['product_id']}。",
                        status=409, code="CUBE_SLICE_CONFLICT",
                    )
                if row["digest"] == digest:
                    if row["worker"] != worker or row["uri"] != uri:
                        db.execute("UPDATE slices SET worker=%s, uri=%s WHERE id=%s",
                                   (worker, uri, slice_id))
                        if row["worker"] != worker:
                            db.execute("UPDATE facts SET worker=%s WHERE product_id=%s AND slice_id=%s",
                                       (worker, product_id, slice_id))
                        return "updated"
                    return "unchanged"
                if not replace:
                    raise CubeError(
                        f"切片 {slice_id} 内容已变化；确认后使用 replace=true 重新登记。",
                        status=409, code="CUBE_SLICE_CHANGED",
                    )
                db.execute("DELETE FROM facts WHERE product_id=%s AND slice_id=%s", (product_id, slice_id))
                db.execute("DELETE FROM slices WHERE id=%s", (slice_id,))
            db.execute(
                "INSERT INTO slices(id,product_id,period,acquired_at,uri,layout_id,"
                "band_map_json,digest,meta_json,worker,created_at)"
                " VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (slice_id, product_id, period, acquired_at, uri, layout_id,
                 json.dumps(band_map, ensure_ascii=False, sort_keys=True), digest,
                 json.dumps(meta, ensure_ascii=False), worker, now_iso()),
            )
            return "inserted" if row is None else "replaced"

    def get_slice(self, slice_id: str) -> dict | None:
        with self.connect() as db:
            row = db.execute("SELECT * FROM slices WHERE id=%s", (slice_id,)).fetchone()
        return self._slice_row(row) if row else None

    def list_slices(self, product_id: str, periods: Iterable[str] | None = None,
                    slice_ids: Iterable[str] | None = None) -> list[dict]:
        query = "SELECT * FROM slices WHERE product_id=%s"
        args: list[Any] = [product_id]
        if slice_ids is not None:
            ids = list(slice_ids)
            if not ids:
                return []
            query += f" AND id IN ({','.join('%s' for _ in ids)})"
            args.extend(ids)
        elif periods:
            values = list(periods)
            query += f" AND period IN ({','.join('%s' for _ in values)})"
            args.extend(values)
        query += " ORDER BY COALESCE(acquired_at, period, id), id"
        with self.connect() as db:
            rows = db.execute(query, args).fetchall()
        return [self._slice_row(row) for row in rows]

    @staticmethod
    def _slice_row(row: dict) -> dict:
        return {
            "id": row["id"], "productId": row["product_id"], "period": row["period"],
            "acquiredAt": row["acquired_at"], "uri": row["uri"], "layoutId": row["layout_id"],
            "bandMap": json.loads(row["band_map_json"]), "digest": row["digest"],
            "meta": json.loads(row["meta_json"]), "worker": row["worker"],
            "createdAt": row["created_at"],
        }

    # ------------------------------------------------------------------ scopes
    def put_scope(self, *, scope_id: str, digest: str, geometry_wkb: bytes,
                  bbox: Iterable[float], area_m2: float, replace: bool = False) -> str:
        with self._lock, self.connect() as db:
            self._lock_record(db, "scopes", scope_id)
            row = db.execute("SELECT digest FROM scopes WHERE id=%s", (scope_id,)).fetchone()
            if row is not None:
                if row["digest"] == digest:
                    return "unchanged"
                if not replace:
                    raise CubeError(
                        f"范围 {scope_id} 已存在且几何不同；请使用新的范围 ID。",
                        status=409, code="CUBE_SCOPE_CONFLICT",
                    )
                db.execute("DELETE FROM facts WHERE scope_id=%s", (scope_id,))
                db.execute("DELETE FROM scopes WHERE id=%s", (scope_id,))
            db.execute(
                "INSERT INTO scopes(id,digest,geometry_wkb,bbox_json,area_m2,created_at)"
                " VALUES(%s,%s,%s,%s,%s,%s)",
                (scope_id, digest, bytes(geometry_wkb),
                 json.dumps([float(v) for v in bbox]), float(area_m2), now_iso()),
            )
            return "inserted" if row is None else "replaced"

    def get_scope(self, scope_id: str) -> dict | None:
        with self.connect() as db:
            row = db.execute("SELECT * FROM scopes WHERE id=%s", (scope_id,)).fetchone()
        if row is None:
            return None
        return {
            "id": row["id"], "digest": row["digest"],
            "geometryWkb": bytes(row["geometry_wkb"]),
            "bbox": json.loads(row["bbox_json"]), "areaM2": row["area_m2"],
        }

    # ----------------------------------------------------------------- windows
    def get_window(self, layout_id: str, cell_id: str) -> tuple[int, int, int, int] | None:
        with self.connect() as db:
            row = db.execute(
                "SELECT r0,c0,r1,c1 FROM windows WHERE layout_id=%s AND cell_id=%s",
                (layout_id, cell_id),
            ).fetchone()
        return (row["r0"], row["c0"], row["r1"], row["c1"]) if row else None

    def put_window(self, layout_id: str, cell_id: str, resolution: int,
                   window: tuple[int, int, int, int], pad_px: int) -> None:
        with self._lock, self.connect() as db:
            db.execute(
                "INSERT INTO windows(layout_id,cell_id,resolution,r0,c0,r1,c1,pad_px,created_at)"
                " VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s)"
                " ON CONFLICT (layout_id,cell_id) DO UPDATE SET resolution=EXCLUDED.resolution,"
                "r0=EXCLUDED.r0,c0=EXCLUDED.c0,r1=EXCLUDED.r1,c1=EXCLUDED.c1,"
                "pad_px=EXCLUDED.pad_px,created_at=EXCLUDED.created_at",
                (layout_id, cell_id, int(resolution), *[int(v) for v in window], int(pad_px), now_iso()),
            )

    def window_count(self) -> int:
        with self.connect() as db:
            return int(db.execute("SELECT count(*) AS n FROM windows").fetchone()["n"])

    # ------------------------------------------------------------------- facts
    def publish_facts(self, facts: list[dict], run: dict) -> None:
        rows = [
            (fact["productId"], fact["sliceId"], fact["variable"], fact.get("period"),
             fact["cellId"], fact["resolution"], fact["scopeId"], METHOD_VERSION, fact["state"],
             fact["totalAreaM2"], fact["validAreaM2"], fact["weightSum"],
             fact.get("sumValueWeight"), fact["pixelCount"],
             json.dumps(fact["classAreaM2"], ensure_ascii=False) if fact.get("classAreaM2") is not None else None,
             fact.get("minValue"), fact.get("maxValue"), fact["geometryAreaM2"], fact["coverageError"],
             fact["runId"], fact.get("worker"), fact["computedAt"])
            for fact in facts
        ]
        rows.sort(key=lambda row: (row[0], row[1], row[4], row[6]))
        with self._lock, self.connect() as db, db.cursor() as cursor:
            cursor.executemany(
                "INSERT INTO facts(product_id,slice_id,variable,period,cell_id,resolution,"
                "scope_id,method_version,state,total_area_m2,valid_area_m2,weight_sum,"
                "sum_value_weight,pixel_count,class_area_json,min_value,max_value,"
                "geometry_area_m2,coverage_error,run_id,worker,computed_at)"
                " VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)"
                " ON CONFLICT (product_id,slice_id,cell_id,scope_id,method_version) DO UPDATE SET"
                " variable=EXCLUDED.variable,period=EXCLUDED.period,resolution=EXCLUDED.resolution,"
                "state=EXCLUDED.state,total_area_m2=EXCLUDED.total_area_m2,valid_area_m2=EXCLUDED.valid_area_m2,"
                "weight_sum=EXCLUDED.weight_sum,sum_value_weight=EXCLUDED.sum_value_weight,"
                "pixel_count=EXCLUDED.pixel_count,class_area_json=EXCLUDED.class_area_json,"
                "min_value=EXCLUDED.min_value,max_value=EXCLUDED.max_value,geometry_area_m2=EXCLUDED.geometry_area_m2,"
                "coverage_error=EXCLUDED.coverage_error,run_id=EXCLUDED.run_id,worker=EXCLUDED.worker,"
                "computed_at=EXCLUDED.computed_at",
                rows,
            )
            self._put_run(db, run, "SUCCEEDED", stats=json.dumps(run.get("stats"), ensure_ascii=False))

    @staticmethod
    def _put_run(db, run: dict, status: str, *, stats: str | None = None, error: str | None = None) -> None:
        db.execute(
            "INSERT INTO runs(id,kind,status,request_json,stats_json,error,created_at,finished_at)"
            " VALUES(%s,%s,%s,%s,%s,%s,%s,%s)"
            " ON CONFLICT (id) DO UPDATE SET kind=EXCLUDED.kind,status=EXCLUDED.status,"
            "request_json=EXCLUDED.request_json,stats_json=EXCLUDED.stats_json,error=EXCLUDED.error,"
            "created_at=EXCLUDED.created_at,finished_at=EXCLUDED.finished_at",
            (run["id"], run["kind"], status, json.dumps(run["request"], ensure_ascii=False),
             stats, error, run["createdAt"], now_iso()),
        )

    def fail_run(self, run: dict, message: str) -> None:
        with self._lock, self.connect() as db:
            self._put_run(db, run, "FAILED", error=message)

    def query_facts(self, *, product_id: str, scope_id: str, cells: list[str],
                    slice_ids: list[str] | None = None) -> list[dict]:
        if not cells:
            return []
        query = ("SELECT * FROM facts WHERE product_id=%s AND scope_id=%s AND method_version=%s"
                 f" AND cell_id IN ({','.join('%s' for _ in cells)})")
        args: list[Any] = [product_id, scope_id, METHOD_VERSION, *cells]
        if slice_ids is not None:
            if not slice_ids:
                return []
            query += f" AND slice_id IN ({','.join('%s' for _ in slice_ids)})"
            args.extend(slice_ids)
        with self.connect() as db:
            rows = db.execute(query, args).fetchall()
        return [self._fact_row(row) for row in rows]

    @staticmethod
    def _fact_row(row: dict) -> dict:
        weight = float(row["weight_sum"])
        value = row["sum_value_weight"]
        return {
            "productId": row["product_id"], "sliceId": row["slice_id"],
            "variable": row["variable"], "period": row["period"], "cellId": row["cell_id"],
            "resolution": row["resolution"], "scopeId": row["scope_id"],
            "state": row["state"],
            "totalAreaM2": float(row["total_area_m2"]),
            "validAreaM2": float(row["valid_area_m2"]),
            "weightSum": weight,
            "mean": (float(value) / weight) if (value is not None and weight > 0) else None,
            "sumValueWeight": float(value) if value is not None else None,
            "pixelCount": int(row["pixel_count"]),
            "classAreaM2": json.loads(row["class_area_json"]) if row["class_area_json"] else None,
            "minValue": row["min_value"], "maxValue": row["max_value"],
            "geometryAreaM2": float(row["geometry_area_m2"]),
            "coverageError": float(row["coverage_error"]),
            "runId": row["run_id"], "worker": row["worker"],
            "computedAt": row["computed_at"],
        }

    def counts(self) -> dict:
        with self.connect() as db:
            return db.execute(
                'SELECT (SELECT count(*) FROM products) AS products,'
                ' (SELECT count(*) FROM slices) AS slices,'
                ' (SELECT count(*) FROM layouts) AS layouts,'
                ' (SELECT count(*) FROM scopes) AS scopes,'
                ' (SELECT count(*) FROM windows) AS windows,'
                ' (SELECT count(*) FROM facts) AS facts,'
                ' (SELECT count(*) FROM slices WHERE worker IS NOT NULL) AS "workerSlices"'
            ).fetchone()
