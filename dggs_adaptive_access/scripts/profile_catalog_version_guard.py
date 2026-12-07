"""Verify a version check and restart recovery with an isolated PostgreSQL catalog."""

import argparse
from contextlib import closing, contextmanager
from hashlib import sha256
import inspect
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from time import perf_counter

from psycopg.conninfo import make_conninfo
from shapely.geometry import box

from profile_catalog_publication import (
    CELLS, PRODUCT, SCOPE, SLICE, inputs, publish, values, versioned_scope, versioned_slice,
)
from sandcube.catalog import CubeCatalog


class GuardedCatalog(CubeCatalog):
    def __init__(self, dsn):
        self.transaction = None
        super().__init__(dsn)

    @contextmanager
    def connect(self):
        if self.transaction is not None:
            yield self.transaction
        else:
            with super().connect() as db:
                yield db

    def checked_publish(self, run, facts, expected):
        with super().connect() as db:
            self._lock_record(db, "scopes", SCOPE)
            self._lock_record(db, "slices", SLICE)
            actual = (
                db.execute("SELECT digest FROM slices WHERE id = %s", (SLICE,)).fetchone()["digest"],
                db.execute("SELECT digest FROM scopes WHERE id = %s", (SCOPE,)).fetchone()["digest"],
            )
            if actual != expected:
                return False
            self.transaction = db
            try:
                publish(self, run, facts)
            finally:
                self.transaction = None
        return True


def version(catalog):
    return catalog.get_slice(SLICE)["digest"], catalog.get_scope(SCOPE)["digest"]


def probe(dsn, emit):
    geometry = box(119.0, 42.0, 119.2, 42.2)
    with closing(GuardedCatalog(dsn)) as catalog, closing(CubeCatalog(dsn)) as writer:
        writer.put_product(product_id=PRODUCT, name="Experiment NDVI", variable="NDVI",
                           kind="continuous", spec={"op": "band", "band": 1},
                           classes=None, unit=None)
        writer.put_layout(layout_id="layout", crs="EPSG:4326",
                          affine=(.01, 0, 119, 0, -.01, 42.2), width=20, height=20,
                          block_width=16, block_height=16, itemsize=4,
                          bbox=geometry.bounds, footprint_wkb=geometry.wkb)
        versioned_slice(writer, "v1")
        versioned_scope(writer, geometry)
        previous = version(catalog)
        for case, edit, fresh in (
            ("slice", lambda: versioned_slice(writer, "v2", replace=True), (.45, .55)),
            ("scope", lambda: versioned_scope(writer, box(119.02, 42.02, 119.19, 42.19),
                                               replace=True), (.35, .65)),
        ):
            stale = inputs(f"stale-{case}", (.25, .75))
            edit()
            assert values(writer) == {}
            current = version(catalog)
            for attempt in range(5):
                run = f"valid-{case}-{attempt}"
                started = perf_counter()
                accepted = catalog.checked_publish(run, inputs(run, fresh), current)
                accepted_ms = (perf_counter() - started) * 1000
                started = perf_counter()
                rejected = not catalog.checked_publish(stale[0]["runId"], stale, previous)
                reject_ms = (perf_counter() - started) * 1000
                correct = accepted and rejected and values(writer) == dict(zip(CELLS, fresh, strict=True))
                emit({"case": case, "attempt": attempt, "accepted_ms": accepted_ms,
                      "rejected_ms": reject_ms, "correct": correct})
                assert correct
            previous = current


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pg-bin", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    args.out.mkdir()
    with TemporaryDirectory(prefix="cube-guard-") as work, (args.out / "raw.jsonl").open("x") as raw:
        data = Path(work) / "data"

        def pg(program, *arguments):
            with (args.out / "postgres.log").open("ab") as log:
                subprocess.run([args.pg_bin / program, *arguments], stdout=log, stderr=log,
                               check=True, timeout=40)

        def emit(row):
            print(json.dumps(row), file=raw, flush=True)

        def start():
            pg("pg_ctl", "-D", data, "-l", (args.out / "server.log").resolve(),
               "-o", f"-h '' -k {work}", "-w", "start")

        def stop():
            pg("pg_ctl", "-D", data, "-m", "fast", "-w", "stop")

        pg("initdb", "-D", data, "-A", "trust", "--no-locale", "-E", "UTF8")
        emit({"type": "manifest", "source_sha256": sha256(Path(__file__).read_bytes()).hexdigest(),
              "catalog_sha256": sha256(Path(inspect.getfile(CubeCatalog)).read_bytes()).hexdigest(),
              "fixture": "synthetic field values, isolated PostgreSQL and catalog"})
        dsn = make_conninfo(host=work, dbname="postgres")
        start()
        try:
            probe(dsn, emit)
        finally:
            stop()
        start()
        try:
            with closing(CubeCatalog(dsn)) as store:
                correct = store.get_slice(SLICE)["digest"] == "v2" and values(store) == dict(
                    zip(CELLS, (.35, .65), strict=True))
                emit({"case": "database_restart", "correct": correct, "values": values(store)})
                assert correct
        finally:
            stop()


if __name__ == "__main__":
    main()
