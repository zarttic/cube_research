"""Replay PostgreSQL window lookups against the production catalog read-only."""

import argparse
import json
import os
from hashlib import sha256
from pathlib import Path
from time import perf_counter_ns

import psycopg


KEY_COLUMNS = "layout_id,cell_id,r0,c0,r1,c1"
SINGLE = f"SELECT {KEY_COLUMNS} FROM windows WHERE layout_id=%s AND cell_id=%s"
BATCH = (
    f"SELECT {KEY_COLUMNS} FROM windows JOIN "
    "unnest(%s::text[], %s::text[]) AS requested(layout_id,cell_id) USING(layout_id,cell_id)"
)
ARMS = ("per_window", "batch")


def cases(db, evidence):
    for case in evidence["cases"]:
        query = case["query"]
        rows = db.execute(
            "SELECT DISTINCT layout_id FROM slices WHERE product_id=%s AND period=ANY(%s) ORDER BY layout_id",
            (query["productId"], query["periods"]),
        )
        layouts = [layout for layout, in rows]
        yield {
            "case": [case["dataset"], case["placement"], case["case"]],
            "layouts": layouts,
            "cells": query["cells"],
        }

    layout, = db.execute(
        "SELECT layout_id FROM windows WHERE resolution=6 GROUP BY layout_id "
        "HAVING count(*)>=512 ORDER BY layout_id LIMIT 1"
    ).fetchone()
    rows = db.execute(
        "SELECT cell_id FROM windows WHERE layout_id=%s AND resolution=6 ORDER BY cell_id LIMIT 512", (layout,)
    )
    yield {"case": ["published", "one_layout", "512_cached_cells"], "layouts": [layout],
           "cells": [cell for cell, in rows]}


def measure(db, pairs, batch_args, arm):
    start = perf_counter_ns()
    if arm == "per_window":
        rows = []
        for pair in pairs:
            row = db.execute(SINGLE, pair).fetchone()
            if row:
                rows.append(row)
    else:
        rows = db.execute(BATCH, batch_args).fetchall()
    elapsed_ms = (perf_counter_ns() - start) / 1e6
    digest = sha256(json.dumps(sorted(rows), separators=(",", ":")).encode()).hexdigest()
    return elapsed_ms, len(rows), digest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--formal-run", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--repeats", type=int, default=7)
    args = parser.parse_args()
    if args.repeats < 1:
        parser.error("--repeats must be positive")
    evidence = args.formal_run.read_bytes()
    with psycopg.connect(os.environ["SANDCUBE_DATABASE_URL"]) as db:
        db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        db_identity = db.execute("SELECT current_database(), current_setting('server_version')").fetchone()
        runs, plans = [], []
        for case in cases(db, json.loads(evidence)):
            pairs = [(layout, cell) for layout in case["layouts"] for cell in dict.fromkeys(case["cells"])]
            batch_args = tuple(map(list, zip(*pairs)))
            explain = db.execute("EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + BATCH, batch_args).fetchone()[0]
            head = None
            for repeat in range(args.repeats):
                order = ARMS if repeat % 2 == 0 else ARMS[::-1]
                for arm in order:
                    elapsed, count, digest = measure(db, pairs, batch_args, arm)
                    if head is None:
                        head = (count, digest)
                    runs.append({**case, "pairs": len(pairs), "arm": arm, "repeat": repeat,
                                 "wall_ms": elapsed, "rows": count, "sha256": digest,
                                 "correct": head == (count, digest)})
            case["batch_explain"] = explain
            plans.append(case)
        out = {"catalog": db_identity, "read_only": True, "formal_run_sha256": sha256(evidence).hexdigest(),
               "runs": runs, "plans": plans}
    with args.out.open("x", encoding="utf-8") as file:
        json.dump(out, file, indent=2)
    if not all(row["correct"] for row in runs):
        raise ValueError(f"Different window lookup outputs. See {args.out}")
    print(f"{len(runs)} lookup runs verified in {args.out}")


if __name__ == "__main__":
    main()
