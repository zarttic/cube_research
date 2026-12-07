"""Replay formal full-cell weight construction without reading rasters or writing to PostgreSQL."""

import argparse
from collections import OrderedDict
from hashlib import sha256
import json
import os
from pathlib import Path
from time import perf_counter_ns

import psycopg

from sandcube.geo import build_weights, cell_polygon, project_geometry


ARMS = ("current_eviction", "byte_budget_lru")
GEOMETRY_COLUMNS = "w.layout_id,w.cell_id,l.crs,l.affine_json,w.r0,w.c0,w.r1,w.c1"


def load_cases(connection, query):
    base = f"SELECT {GEOMETRY_COLUMNS} FROM windows w JOIN layouts l ON l.id=w.layout_id"
    native = connection.execute(
        base + " WHERE w.layout_id IN (SELECT layout_id FROM slices WHERE product_id=%s AND period=ANY(%s))"
        " AND w.cell_id=ANY(%s) ORDER BY w.layout_id,w.cell_id",
        (query["productId"], query["periods"], query["cells"]),
    ).fetchall()
    large = connection.execute(
        base + " WHERE w.layout_id=(SELECT layout_id FROM windows WHERE resolution=6 GROUP BY layout_id "
        "HAVING count(*)>=512 ORDER BY layout_id LIMIT 1) AND w.resolution=6 "
        "ORDER BY w.cell_id LIMIT 144"
    ).fetchall()
    return {"D2_native": native, "published_r6": large}


def sample(rows, arm, passes, budget):
    cache = OrderedDict()
    evidence = sha256()
    hits = kept_bytes = peak_bytes = compute_ns = wall_ns = 0
    for _ in range(passes):
        for layout, cell, crs, affine, *window in rows:
            wall_start = perf_counter_ns()
            key = layout, cell, tuple(window)
            entry = cache.get(key)
            if entry is None:
                start = perf_counter_ns()
                geometry = project_geometry(cell_polygon(cell), "EPSG:4326", crs)
                weights = build_weights(geometry, json.loads(affine), tuple(window))
                compute_ns += perf_counter_ns() - start
                arrays = weights.center, weights.boundary_rows, weights.boundary_cols, weights.boundary_weights
                size = sum(array.nbytes for array in arrays)
                checksum = None
                if arm == "current_eviction":
                    if len(cache) > 128:
                        cache.clear()
                        kept_bytes = 0
                else:
                    while cache and kept_bytes + size > budget:
                        _, (_, _, removed) = cache.popitem(last=False)
                        kept_bytes -= removed
                if arm == "current_eviction" or size <= budget:
                    cache[key] = weights, checksum, size
                    kept_bytes += size
                    peak_bytes = max(peak_bytes, kept_bytes)
            else:
                weights, checksum, size = entry
                if arm == "byte_budget_lru":
                    cache.move_to_end(key)
                hits += 1
            wall_ns += perf_counter_ns() - wall_start
            if checksum is None:
                digest = sha256(json.dumps((weights.shape, weights.pixel_area_m2,
                                           weights.geometry_area_m2, weights.weight_sum,
                                           weights.coverage_error)).encode())
                for array in (weights.center, weights.boundary_rows, weights.boundary_cols,
                              weights.boundary_weights):
                    digest.update(array.tobytes())
                checksum = digest.digest()
                if key in cache:
                    cache[key] = weights, checksum, size
            evidence.update(checksum)
    return {
        "wall_ms": wall_ns / 1e6, "build_ms": compute_ns / 1e6, "hits": hits,
        "peak_array_bytes": peak_bytes, "sha256": evidence.hexdigest(),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--formal-run", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--passes", type=int, default=3)
    parser.add_argument("--budget-mib", type=int, default=32)
    args = parser.parse_args()
    if min(args.repeats, args.passes, args.budget_mib) < 1:
        parser.error("Use positive repetitions, passes, and budget")
    archive = args.formal_run.read_bytes()
    query = next(c["query"] for c in json.loads(archive)["cases"]
                 if [c["dataset"], c["placement"], c["case"]] == ["D2", "w13", "native"])
    with psycopg.connect(os.environ["SANDCUBE_DATABASE_URL"]) as connection:
        connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        cases = load_cases(connection, query)
    if not cases["D2_native"] or len(cases["published_r6"]) != 144:
        raise ValueError("Missing formal catalog windows")
    evidence = {"formal_run_sha256": sha256(archive).hexdigest(),
                "passes": args.passes, "budget_mib": args.budget_mib, "workloads": cases, "runs": []}
    for name, rows in cases.items():
        expected = None
        for repeat in range(args.repeats):
            order = ARMS if repeat % 2 == 0 else ARMS[::-1]
            for arm in order:
                result = sample(rows, arm, args.passes, args.budget_mib * 2**20)
                expected = expected or result["sha256"]
                result.update(case=name, arm=arm, repeat=repeat, windows=len(rows),
                              correct=result["sha256"] == expected)
                evidence["runs"].append(result)
                print(name, arm, repeat, round(result["wall_ms"]), result["hits"], result["correct"], flush=True)
    with args.out.open("x", encoding="utf-8") as file:
        json.dump(evidence, file, indent=2)
    if not all(row["correct"] for row in evidence["runs"]):
        raise ValueError(f"Different exact weights. See {args.out}")


if __name__ == "__main__":
    main()
