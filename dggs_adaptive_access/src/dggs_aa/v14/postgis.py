"""I4: PostGIS baseline for V1.4 catalog retrieval (T_asset).

The PostGIS server is a user-local PostgreSQL 16 + PostGIS 3.5 installation
under ``~/mamba/pg`` (port 55432, unix socket ``/tmp/opencode``).  Each asset is
one row with its own footprint geometry, GiST index and B-tree indexes on
year/variable, which is the standard PgSTAC-style design.
"""
from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import shapely

from ..core import ensure_dir, write_json
from . import catalog as cat

PGBIN = Path.home() / "mamba/pg/bin"
PGDATA = Path.home() / "mamba/pgdata"
SOCK = "/tmp/opencode"
PORT = "55432"
DB = "v14"
USER = "liyajun"


def _psql(sql: str, db: str | None = None, copy: bool = False) -> str:
    cmd = [str(PGBIN / "psql"), "-h", SOCK, "-p", PORT, "-U", USER,
           "-d", db or DB, "-v", "ON_ERROR_STOP=1", "-t", "-A", "-F", "\t"]
    if copy:
        cmd += ["-c", sql]
    else:
        cmd += ["-c", sql]
    out = subprocess.run(cmd, capture_output=True, text=True, check=True)
    return out.stdout


def ensure_server() -> None:
    st = subprocess.run([str(PGBIN / "pg_ctl"), "-D", str(PGDATA), "status"],
                        capture_output=True, text=True)
    if "server is running" in (st.stdout + st.stderr):
        return
    subprocess.run([str(PGBIN / "pg_ctl"), "-D", str(PGDATA), "-o",
                    f"-p {PORT} -k {SOCK} -c listen_addresses=''",
                    "-l", "/tmp/opencode/pg.log", "start"], check=True)
    time.sleep(2)
    subprocess.run([str(PGBIN / "createdb"), "-h", SOCK, "-p", PORT, "-U", USER, DB],
                   check=False)
    _psql("CREATE EXTENSION IF NOT EXISTS postgis;")


def build_pg(mode: str, tier: int, table: str | None = None) -> dict[str, Any]:
    ensure_server()
    df, layouts = cat.load_catalog(mode, tier)
    table = table or f"assets_{mode}_m{tier}"
    t0 = time.perf_counter()
    _psql(f'DROP TABLE IF EXISTS "{table}";')
    _psql(f'CREATE TABLE "{table}" (asset_id text, layout_id text, year smallint, '
          f'variable text, geom geometry(Polygon,4326));')
    # staging via COPY
    _psql(f'DROP TABLE IF EXISTS _stage;')
    _psql(f'CREATE TABLE _stage (asset_id text, layout_id text, year smallint, '
          f'variable text, geom_hex text);')
    tmp = Path("/tmp/opencode") / f"{table}.csv"
    lw = {r.layout_id: bytes(r.footprint_wkb).hex()
          for r in layouts.itertuples(index=False)}
    with open(tmp, "w", encoding="utf-8") as fh:
        for asset_id, layout_id, year, var in zip(
                df["asset_id"].to_numpy(), df["layout_id"].to_numpy(),
                df["year"].to_numpy(), df["variable"].to_numpy()):
            fh.write(f"{asset_id},{layout_id},{int(year)},{var},{lw[layout_id]}\n")
    subprocess.run([str(PGBIN / "psql"), "-h", SOCK, "-p", PORT, "-U", USER,
                    "-d", DB, "-v", "ON_ERROR_STOP=1", "-c",
                    f"\\copy _stage FROM '{tmp}' WITH (FORMAT csv)"], check=True,
                   capture_output=True, text=True)
    _psql(f'INSERT INTO "{table}" SELECT asset_id, layout_id, year, variable, '
          f"ST_GeomFromEWKB(decode(geom_hex,'hex')) FROM _stage;")
    _psql(f'DROP TABLE IF EXISTS _stage;')
    _psql(f'CREATE INDEX ON "{table}" USING GIST (geom);')
    _psql(f'CREATE INDEX ON "{table}" (year);')
    _psql(f'CREATE INDEX ON "{table}" (variable);')
    _psql(f'ANALYZE "{table}";')
    bytes_ = int(_psql(f"SELECT pg_total_relation_size('{table}');").strip())
    plan = _psql(f"EXPLAIN (FORMAT JSON) SELECT asset_id FROM \"{table}\" "
                 f"WHERE year = 2010 AND variable = 'NDVI' AND ST_Intersects(geom, "
                 f"ST_GeomFromText('POLYGON((119 43,120 43,120 44,119 44,119 43))',4326));")
    tmp.unlink(missing_ok=True)
    _psql(f'DROP TABLE IF EXISTS _stage;')
    return {"method": "I4", "mode": mode, "tier": tier,
            "build_ms": (time.perf_counter() - t0) * 1e3,
            "index_bytes": bytes_, "rows": int(len(df)),
            "explain": plan[:4000]}


def query_pg(table: str, geom_wkt: str, years: list[int], variables: list[str]) -> list[str]:
    ys = ",".join(str(int(y)) for y in years)
    vs = ",".join("'" + v.replace("'", "''") + "'" for v in variables)
    sql = (f"SELECT asset_id FROM \"{table}\" WHERE year IN ({ys}) "
           f"AND variable IN ({vs}) AND ST_Intersects(geom, "
           f"ST_GeomFromText('{geom_wkt}',4326));")
    out = _psql(sql)
    return [x for x in out.splitlines() if x]


def run_pg_benchmark(mode: str = "fixed", tiers=(3, 5), reps: int = 2,
                     max_queries: int | None = None) -> Path:
    from . import workloads as wl
    from .oracle import cell_polygon_ll
    from shapely.geometry import shape

    root = Path(__file__).resolve().parents[3]
    out_dir = ensure_dir(root / "results/v14/raw")
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    queries = wl.load_index_queries()
    queries = [q for q in queries if q["query_id"].startswith("E1.2")][:max_queries]
    rows = []
    for tier in tiers:
        table = f"assets_{mode}_m{tier}"
        meta = build_pg(mode, tier, table)
        write_json(root / "results/v14/summaries" / f"I4_build_{mode}_M{tier}.json", meta)
        for q in queries:
            years = q["years"]
            variables = q["variables"]
            for iface in ("S1", "S2"):
                if iface == "S1":
                    cells = [c for a in q["aois"] for c in a["cells_s1"]]
                    geom = shapely.union_all([cell_polygon_ll(c) for c in cells])
                else:
                    geom = shapely.union_all([shape(a["geom"]) for a in q["aois"]])
                    cells = []
                    for a in q["aois"]:
                        cells.extend(wl.cells_for_geom(shape(a["geom"]), q["resolution"]))
                t0 = time.perf_counter()
                ids = query_pg(table, geom.wkt, years, variables)
                ms = (time.perf_counter() - t0) * 1e3
                rows.append({"run_id": stamp, "experiment_id": "E1.2", "mode": mode,
                             "tier": tier, "method": "I4", "query_id": q["query_id"],
                             "interface": iface, "task": "T_asset", "repetition": 0,
                             "total_ms": ms, "matched_assets": len(ids),
                             "cells": len(cells),
                             "logical_requests": len(cells) * len(years) * len(variables),
                             "status": "ok", "error": "",
                             "result_hash": __import__("hashlib").blake2b(
                                 "".join(sorted(ids)).encode(), digest_size=16).hexdigest()})
                print(f"I4 {mode} M{tier} {q['query_id']} {iface} {ms:.1f}ms ids={len(ids)}",
                      flush=True)
    df = pd.DataFrame(rows)
    df.to_csv(out_dir / f"I4_{stamp}.csv", index=False)
    return out_dir / f"I4_{stamp}.csv"
