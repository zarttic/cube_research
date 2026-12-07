"""Compare PostgreSQL and Parquet scans on a frozen multi-dimensional catalog."""

import argparse
from contextlib import nullcontext
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import random
from statistics import median
from time import perf_counter_ns

import psycopg
import pyarrow as pa
import pyarrow.dataset as ds
import pyarrow.parquet as pq


FIELDS = ("asset_id", "layout_id", "period", "variable")
TYPES = (pa.int64(), pa.int32(), pa.int32(), pa.string())
DDL = "asset_id BIGINT NOT NULL, layout_id INTEGER NOT NULL, period INTEGER NOT NULL, variable TEXT NOT NULL"


def millis(start):
    return (perf_counter_ns() - start) / 1e6


def as_arrow(rows):
    return pa.Table.from_arrays([pa.array(col, type=kind) for col, kind in zip(zip(*rows), TYPES)],
                               names=FIELDS)


def source_rows(db):
    rows = db.execute(
        "SELECT s.id,s.layout_id,LEFT(s.period,4),p.variable FROM slices s "
        "JOIN products p ON s.product_id=p.id WHERE s.period ~ '^[0-9]{4}' ORDER BY s.id"
    ).fetchall()
    layouts = {layout: i for i, layout in enumerate(sorted(set(row[1] for row in rows)))}
    return [(i, layouts[layout], int(year), variable) for i, (_, layout, year, variable) in enumerate(rows)]


def scale_rows(source, size):
    count = len(source)
    span = len({row[1] for row in source})
    return [(idx, source[idx % count][1] + (idx // count // 6) * span,
             source[idx % count][2], source[idx % count][3]) for idx in range(size)]


def workload(rows):
    rng = random.Random(20261204)
    years = sorted({row[2] for row in rows})
    variables = sorted({row[3] for row in rows})
    layouts = sorted({row[1] for row in rows})
    queries = []
    for kind in ("point", "regional", "broad"):
        for i in range(12):
            anchor = rng.choice(rows)
            n = {"point": 1, "regional": 12, "broad": max(1, len(layouts) // 2)}[kind]
            use_layouts = sorted({anchor[1], *rng.sample(layouts, min(n - 1, len(layouts)))})
            periods = [anchor[2]] if kind == "point" else sorted({anchor[2], *rng.sample(years, min(5, len(years)))})
            use_vars = [anchor[3]] if kind != "broad" else variables
            queries.append({"id": f"{kind}-{i:02}", "kind": kind, "layouts": use_layouts,
                            "periods": periods, "variables": use_vars})
    return queries


def expected(rows, query):
    ls, ps, vs = (set(query[key]) for key in ("layouts", "periods", "variables"))
    return [(i, layout, period, variable) for i, layout, period, variable in rows
            if layout in ls and period in ps and variable in vs]


def query(db, relation, payload, engine):
    if engine == "arrow_parquet":
        start = perf_counter_ns()
        predicate = (ds.field("layout_id").isin(payload["layouts"])
                     & ds.field("period").isin(payload["periods"])
                     & ds.field("variable").isin(payload["variables"]))
        tbl = relation.to_table(columns=list(FIELDS), filter=predicate, use_threads=False)
        tbl = tbl.sort_by([("asset_id", "ascending")])
        result = list(zip(*(column.to_pylist() for column in tbl.columns)))
        return result, millis(start)
    marker = "%s" if engine == "postgres" else "?"
    select = ", ".join(FIELDS)
    where = f"layout_id=ANY({marker}) AND period=ANY({marker}) AND variable=ANY({marker})"
    params = [payload[key] for key in ("layouts", "periods", "variables")]
    start = perf_counter_ns()
    result = db.execute(f"SELECT {select} FROM {relation} WHERE {where} ORDER BY asset_id", params).fetchall()
    return result, millis(start)


def pg_load(db, rows):
    with db.cursor().copy("COPY cube_catalog_trial FROM STDIN") as output:
        for row in rows:
            output.write_row(row)


def quantile(values, q):
    ordered = sorted(values)
    idx = math.ceil(q * len(ordered)) - 1
    return ordered[idx]


def run_case(pg, source, size, repeats, directory, duckdb):
    table = "cube_catalog_trial"
    pg.execute(f"CREATE TEMP TABLE {table} ({DDL})")
    pq_root = directory / str(size)
    pq_root.mkdir()
    base = scale_rows(source, size)
    # A new year reaches existing layouts and variables without changing prior assets.
    append = [(i + size, l, 2027, v) for i, l, _, v in base[:max(1, size // 20)]]
    engine = "duckdb_parquet" if duckdb is not None else "arrow_parquet"
    with duckdb.connect() if duckdb is not None else nullcontext() as duck:
        if duck is not None:
            duck.execute("SET threads=1")
        start = perf_counter_ns()
        pg_load(pg, base)
        pg.execute(f"CREATE INDEX ON {table}(layout_id, period, variable, asset_id)")
        pg.execute(f"ANALYZE {table}")
        pg_init_ms = millis(start)
        start = perf_counter_ns()
        pq.write_table(as_arrow(sorted(base, key=lambda row: row[1:])), pq_root / "base.parquet",
                       compression="zstd", row_group_size=4096)
        parquet_init_ms = millis(start)
        pre_bytes = pg.execute("SELECT pg_total_relation_size(%s::regclass)", (f"pg_temp.{table}",)).fetchone()[0]
        start = perf_counter_ns()
        pg_load(pg, append)
        pg.execute(f"ANALYZE {table}")
        pg_append_ms = millis(start)
        start = perf_counter_ns()
        pq.write_table(as_arrow(sorted(append, key=lambda row: row[1:])), pq_root / "append.parquet",
                       compression="zstd", row_group_size=4096)
        parquet_append_ms = millis(start)
        relation = ("read_parquet('" + str(pq_root).replace("'", "''") + "/*.parquet')"
                    if duck is not None else ds.dataset(pq_root, format="parquet"))
        rows = [*base, *append]
        queries = workload(rows)
        queries.append({"id": "append-00", "kind": "append", "layouts": sorted({r[1] for r in append}),
                        "periods": [2027], "variables": sorted({r[3] for r in append})})
        trials = []
        methods = [(pg, table, "postgres"), (duck, relation, engine)]
        for idx, payload in enumerate(queries):
            ref = expected(rows, payload)
            ref_hash = sha256(json.dumps(ref, separators=(",", ":")).encode()).hexdigest()
            for repeat in range(repeats):
                order = methods if (idx + repeat) % 2 == 0 else methods[::-1]
                for conn, rel, backend in order:
                    result, elapsed = query(conn, rel, payload, backend)
                    trials.append({"query": payload["id"], "kind": payload["kind"], "repeat": repeat,
                                   "engine": backend, "ms": elapsed, "rows": len(result),
                                   "correct": result == ref, "reference_sha256": ref_hash})
        bytes_after = pg.execute("SELECT pg_total_relation_size(%s::regclass)", (f"pg_temp.{table}",)).fetchone()[0]
        pg.execute(f"DROP TABLE {table}")

    return {
        "initial_rows": len(base), "append_rows": len(append), "queries": queries, "trials": trials,
        "storage": {
            "postgres": {"initial_bytes": pre_bytes, "total_bytes": bytes_after,
                         "create_ms": pg_init_ms, "append_ms": pg_append_ms},
            engine: {"initial_bytes": (pq_root / "base.parquet").stat().st_size,
                     "total_bytes": sum(p.stat().st_size for p in pq_root.glob("*.parquet")),
                     "create_ms": parquet_init_ms, "append_ms": parquet_append_ms},
        },
        "timings": [{"engine": backend, "kind": kind,
                     "p50_ms": median(values), "p95_ms": quantile(values, .95)}
                    for backend in ("postgres", engine)
                    for kind in ("point", "regional", "broad", "append")
                    if (values := [r["ms"] for r in trials if r["engine"] == backend and r["kind"] == kind])],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--sizes", type=int, nargs="+", default=[10000, 100000])
    parser.add_argument("--repeats", type=int, default=5)
    parser.add_argument("--parquet-engine", choices=("arrow", "duckdb"), default="arrow")
    args = parser.parse_args()
    if min(*args.sizes, args.repeats) < 1:
        parser.error("Use positive sizes and repetitions.")
    if args.parquet_engine == "duckdb":
        import duckdb
    else:
        duckdb = None
    args.out.mkdir(parents=True)
    with psycopg.connect(os.environ["SANDCUBE_DATABASE_URL"], autocommit=True) as pg:
        version = pg.execute("SELECT current_setting('server_version')").fetchone()[0]
        source = source_rows(pg)
        if not source or max(row[2] for row in source) >= 2027:
            raise RuntimeError("Unexpected catalog periods")
        cases = []
        for size in args.sizes:
            case = run_case(pg, source, size, args.repeats, args.out, duckdb)
            cases.append(case)
            print(size, len(case["trials"]), sum(r["correct"] for r in case["trials"]), flush=True)
    report = {"postgres": version, "pyarrow": pa.__version__, "seed": 20261204,
              "duckdb": duckdb.__version__ if duckdb is not None else None,
              "source": source, "repeats": args.repeats, "cases": cases}
    with (args.out / "summary.json").open("x", encoding="utf-8") as file:
        json.dump(report, file, indent=2)
    if not all(row["correct"] for case in cases for row in case["trials"]):
        raise SystemExit("Incorrect catalog output. See the summary.")


if __name__ == "__main__":
    main()
