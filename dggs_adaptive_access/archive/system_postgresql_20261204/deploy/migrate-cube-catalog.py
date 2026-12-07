"""Copy one frozen sandcube catalog into PostgreSQL and verify every row."""

from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
from contextlib import closing
from pathlib import Path

from psycopg import sql

from sandcube.catalog import CubeCatalog


KEYS = {
    "meta": ("key",),
    "products": ("id",),
    "layouts": ("id",),
    "slices": ("id",),
    "scopes": ("id",),
    "windows": ("layout_id", "cell_id"),
    "runs": ("id",),
    "facts": ("product_id", "slice_id", "cell_id", "scope_id", "method_version"),
}
OPTIONAL_COLUMNS = {"slices": {"worker"}, "facts": {"period", "worker"}}


def update_hash(digest, row):
    # Use a binary-safe, delimited representation independent of the SQL driver.
    encoded = [dict(hex=value.hex()) if isinstance(value, bytes) else value for value in row]
    digest.update(json.dumps(encoded, ensure_ascii=True, separators=(",", ":")).encode() + b"\n")


def migrate(source_path: Path, *, verify_only: bool) -> dict:
    catalog = CubeCatalog()
    try:
        with closing(sqlite3.connect(source_path.resolve().as_uri() + "?mode=ro", uri=True)) as source:
            source.row_factory = sqlite3.Row
            source.execute("BEGIN")
            with catalog.connect() as target:
                target.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
                target.execute("SELECT pg_advisory_xact_lock(hashtextextended(current_schema(), 0))")
                identity = target.execute(
                    "SELECT current_database() AS database, current_setting('server_version') AS version"
                ).fetchone()
                tables = {
                    row["table_name"]: [] for row in target.execute(
                        "SELECT DISTINCT table_name FROM information_schema.columns WHERE table_schema=current_schema()"
                    ) if row["table_name"] in KEYS
                }
                for row in target.execute(
                    "SELECT table_name, column_name FROM information_schema.columns "
                    "WHERE table_schema=current_schema() ORDER BY ordinal_position"
                ):
                    if row["table_name"] in tables:
                        tables[row["table_name"]].append(row["column_name"])
                result = {}
                for table, keys in KEYS.items():
                    columns = tables[table]
                    if not verify_only:
                        target.execute(sql.SQL("LOCK TABLE {} IN SHARE ROW EXCLUSIVE MODE").format(sql.Identifier(table)))
                    previous = {row["name"] for row in source.execute(f"PRAGMA table_info({table})")}
                    missing = set(columns) - previous
                    if missing - OPTIONAL_COLUMNS.get(table, set()):
                        raise ValueError(f"{table}: missing columns {sorted(missing)}")
                    projection = ", ".join(f'\"{name}\"' if name in previous else "NULL" for name in columns)
                    order = ", ".join(f'\"{key}\" COLLATE BINARY' for key in keys)
                    sqlite_rows = source.execute(f"SELECT {projection} FROM {table} ORDER BY {order}")
                    pg_columns = sql.SQL(", ").join(map(sql.Identifier, columns))
                    pg_table = sql.Identifier(table)
                    pg_order = sql.SQL(", ").join(
                        sql.SQL('{} COLLATE "C"').format(sql.Identifier(key)) for key in keys
                    )
                    pg_select = sql.SQL("SELECT {} FROM {} ORDER BY {}").format(pg_columns, pg_table, pg_order)
                    pg_count = sql.SQL("SELECT count(*) AS n FROM {}").format(pg_table)
                    existing = target.execute(pg_count).fetchone()["n"]
                    source_hash, target_hash = hashlib.sha256(), hashlib.sha256()
                    nsource = 0
                    if existing == 0 and not verify_only:
                        with target.cursor().copy(
                            sql.SQL("COPY {} ({}) FROM STDIN").format(pg_table, pg_columns)
                        ) as output:
                            for row in sqlite_rows:
                                values = tuple(row)
                                update_hash(source_hash, values)
                                output.write_row(values)
                                nsource += 1
                    else:
                        for row in sqlite_rows:
                            update_hash(source_hash, tuple(row))
                            nsource += 1

                    ntarget = 0
                    for row in target.execute(pg_select):
                        update_hash(target_hash, tuple(row[name] for name in columns))
                        ntarget += 1
                    if nsource != ntarget or source_hash.digest() != target_hash.digest():
                        raise ValueError(f"{table}: catalog differs ({nsource} source / {ntarget} target)")
                    result[table] = {"rows": ntarget, "sha256": target_hash.hexdigest()}
    finally:
        catalog.close()
    return {**identity, "tables": result}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("--verify-only", action="store_true")
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    if args.out is not None and args.out.exists():
        parser.error(f"evidence output already exists: {args.out}")
    result = json.dumps(migrate(args.source, verify_only=args.verify_only), indent=2) + "\n"
    if args.out is None:
        print(result, end="")
    else:
        with args.out.open("x", encoding="utf-8") as stream:
            stream.write(result)


if __name__ == "__main__":
    main()
