"""Replay PostgreSQL publication and version changes in a private local cluster."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from hashlib import sha256
import inspect
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from threading import Barrier
from time import perf_counter

import psycopg
from psycopg.conninfo import make_conninfo
from psycopg.errors import NotNullViolation
from shapely.geometry import box

from sandcube.catalog import CubeCatalog, now_iso


PRODUCT = "experiment_ndvi"
SLICE = "ndvi_2020"
SCOPE = "scope"
CELLS = ("8830201041fffff", "8830201043fffff")


def versioned_slice(catalog, digest, replace=False):
    return catalog.put_slice(slice_id=SLICE, product_id=PRODUCT, period="2020",
                             acquired_at=None, uri="fixture.tif", layout_id="layout",
                             band_map={"value": 1}, digest=digest, meta={}, replace=replace)


def versioned_scope(catalog, geometry, replace=False):
    return catalog.put_scope(scope_id=SCOPE, digest=sha256(geometry.wkb).hexdigest(),
                             geometry_wkb=geometry.wkb, bbox=geometry.bounds, area_m2=10,
                             replace=replace)


def inputs(run, values, cells=CELLS):
    return [{
        "productId": PRODUCT, "sliceId": SLICE, "variable": "NDVI", "period": "2020",
        "cellId": cell, "resolution": 8, "scopeId": SCOPE, "state": "ok",
        "totalAreaM2": 10.0, "validAreaM2": 10.0, "weightSum": 1.0,
        "sumValueWeight": value, "pixelCount": 1, "geometryAreaM2": 10.0,
        "coverageError": 0.0, "runId": run, "computedAt": now_iso(),
    } for cell, value in zip(cells, values, strict=True)]


def publish(catalog, run, facts):
    catalog.publish_facts(facts, {"id": run, "kind": "cell_stats", "request": {},
                                  "createdAt": now_iso()})


def values(catalog):
    return {row["cellId"]: row["mean"] for row in catalog.query_facts(
        product_id=PRODUCT, scope_id=SCOPE, cells=list(CELLS), slice_ids=[SLICE])}


def test_orderings(dsn, emit):
    geometry = box(119.0, 42.0, 119.2, 42.2)
    with closing(CubeCatalog(dsn)) as catalog:
        catalog.put_product(product_id=PRODUCT, name="Experiment NDVI", variable="NDVI",
                            kind="continuous", spec={"op": "band", "band": 1},
                            classes=None, unit=None)
        catalog.put_layout(layout_id="layout", crs="EPSG:4326",
                           affine=(.01, 0, 119, 0, -.01, 42.2), width=20, height=20,
                           block_width=16, block_height=16, itemsize=4,
                           bbox=geometry.bounds, footprint_wkb=geometry.wkb)
        assert versioned_slice(catalog, "v1") == "inserted"
        assert versioned_scope(catalog, geometry) == "inserted"
        publish(catalog, "initial", inputs("initial", (.25, .75)))

    with closing(CubeCatalog(dsn)) as catalog, closing(CubeCatalog(dsn)) as listener:
        assert values(listener) == dict(zip(CELLS, (.25, .75), strict=True))
        emit({"case": "reopen", "correct": True, "values": values(listener)})

        stale = inputs("late_slice", (.25, .75))
        assert versioned_slice(catalog, "v2", replace=True) == "replaced"
        assert values(listener) == {}
        publish(catalog, "new_slice", inputs("new_slice", (.45, .55)))
        assert values(listener) == dict(zip(CELLS, (.45, .55), strict=True))
        emit({"case": "sequential_slice_replace", "correct": True, "values": values(listener)})

        publish(listener, "late_slice", stale)
        observed = values(catalog)
        emit({"case": "late_slice_publication", "correct": observed == dict(zip(CELLS, (.45, .55))),
              "previous_content": "v1", "active_content": catalog.get_slice(SLICE)["digest"],
              "expected": [.45, .55], "observed": observed})

        stale_scope = catalog.get_scope(SCOPE)["digest"]
        stale = inputs("late_scope", (.45, .55))
        assert versioned_scope(catalog, box(119.02, 42.02, 119.19, 42.19), replace=True) == "replaced"
        assert values(listener) == {}
        publish(catalog, "new_scope", inputs("new_scope", (.35, .65)))
        assert values(listener) == dict(zip(CELLS, (.35, .65), strict=True))
        emit({"case": "sequential_scope_replace", "correct": True, "values": values(listener)})

        publish(listener, "late_scope", stale)
        observed = values(catalog)
        emit({"case": "late_scope_publication", "correct": observed == dict(zip(CELLS, (.35, .65))),
              "previous_scope": stale_scope, "active_scope": catalog.get_scope(SCOPE)["digest"],
              "expected": [.35, .65], "observed": observed})

        invalid = inputs("invalid", (.7, .8))
        invalid[1]["weightSum"] = None
        try:
            publish(catalog, "invalid", invalid)
        except NotNullViolation:
            pass
        else:
            raise AssertionError("Invalid batch was accepted")
        with listener.connect() as db:
            failed_run = db.execute("SELECT id FROM runs WHERE id = 'invalid'").fetchone()
        assert values(listener) == observed and failed_run is None
        emit({"case": "transaction_rollback", "correct": True, "values": values(listener)})

        gate = Barrier(2, timeout=5)

        def send(store, run, cell, value):
            gate.wait()
            publish(store, run, inputs(run, (value,), (cell,)))

        started = perf_counter()
        with ThreadPoolExecutor(max_workers=2) as pool:
            jobs = [pool.submit(send, store, f"concurrent-{i}", cell, value)
                    for i, (store, cell, value) in enumerate(zip(
                        (catalog, listener), CELLS, (.30, .60), strict=True))]
            for job in jobs:
                job.result()
        observed = values(listener)
        assert observed == dict(zip(CELLS, (.30, .60), strict=True))
        emit({"case": "concurrent_distinct_cells", "correct": True,
              "wall_ms": (perf_counter() - started) * 1000, "values": observed})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pg-bin", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    args.out.mkdir()
    with TemporaryDirectory(prefix="cube-publish-") as work:
        directory = Path(work)
        data = directory / "data"

        def pg(program, *arguments):
            with (args.out / "postgres.log").open("ab") as log:
                subprocess.run([args.pg_bin / program, *arguments], stdout=log, stderr=log,
                               check=True, timeout=40)

        pg("initdb", "-D", data, "-A", "trust", "--no-locale", "-E", "UTF8")
        pg("pg_ctl", "-D", data, "-l", (args.out / "server.log").resolve(),
           "-o", f"-h '' -k {work}", "-w", "start")
        try:
            dsn = make_conninfo(host=work, dbname="postgres")
            with psycopg.connect(dsn) as db:
                version = db.execute("SELECT current_setting('server_version')").fetchone()[0]
            source = Path(inspect.getfile(CubeCatalog))
            with (args.out / "raw.jsonl").open("x") as output:
                def emit(row):
                    print(json.dumps(row), file=output, flush=True)
                    print(json.dumps(row), flush=True)

                emit({"type": "manifest", "postgresql": version,
                      "catalog_sha256": sha256(source.read_bytes()).hexdigest(),
                      "source_sha256": sha256(Path(__file__).read_bytes()).hexdigest(),
                      "fixture": "synthetic field values, real CubeCatalog methods"})
                test_orderings(dsn, emit)
        finally:
            pg("pg_ctl", "-D", data, "-m", "fast", "-w", "stop")


if __name__ == "__main__":
    main()
