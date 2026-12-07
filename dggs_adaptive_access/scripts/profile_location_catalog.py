"""Compare matched catalog reads and attribute published-response costs."""

import argparse
from collections import defaultdict
from contextlib import closing, contextmanager
from hashlib import sha256
import inspect
import json
import os
from pathlib import Path
from statistics import median
from time import perf_counter

import httpx
from psycopg.conninfo import make_conninfo

from sandcube.engine import CubeEngine
from profile_formal_location import ReadOnlyCatalog, canonical, instrument
from verify_formal_factorized import digest, stable_facts


@contextmanager
def batched_windows(engine):
    original = engine._grouped_plan

    def grouped(product, slices, cells, scope_geometry):
        lids = list(dict.fromkeys(row["layoutId"] for row in slices))
        with engine.catalog.connect() as db:
            rows = db.execute(
                "SELECT layout_id, cell_id, r0, c0, r1, c1 FROM windows "
                "WHERE layout_id = ANY(%s) AND cell_id = ANY(%s)", (lids, cells)
            ).fetchall()
        found = {(row["layout_id"], row["cell_id"]):
                 (row["r0"], row["c0"], row["r1"], row["c1"]) for row in rows}
        get_window = engine.catalog.get_window
        engine.catalog.get_window = lambda lid, cell: found.get((lid, cell))
        try:
            return original(product, slices, cells, scope_geometry)
        finally:
            engine.catalog.get_window = get_window

    engine._grouped_plan = grouped
    try:
        yield
    finally:
        engine._grouped_plan = original


def location(engine, fixture, repeats, emit):
    for query in fixture["queries"]:
        payload = {**query["payload"], "planFormat": "factorized"}
        expected = canonical(engine.plan(payload), "factorized")
        for repeat in range(repeats):
            for batch in ((False, True) if repeat % 2 == 0 else (True, False)):
                with instrument(engine) as (phases, calls):
                    start = perf_counter()
                    if batch:
                        with batched_windows(engine):
                            result = engine.plan(payload)
                    else:
                        result = engine.plan(payload)
                    elapsed = (perf_counter() - start) * 1000
                correct = canonical(result, "factorized") == expected
                emit({"kind": "location", "case": query["case"], "size": query["size"],
                      "batch": batch, "repeat": repeat, "plan_ms": elapsed,
                      "window_catalog_reads": 1 if batch else calls["get_window"],
                      "get_window_ms": phases["get_window"], "correct": correct})
                if not correct:
                    raise ValueError(f"Location output changed: {query['case']}")


def published(engine, client, fixture, repeats, emit):
    for case in fixture["cases"]:
        for repeat in range(repeats):
            order = ("stats", "series") if repeat % 2 == 0 else ("series", "stats")
            for arm in order:
                total = defaultdict(float)
                for request in case["requests"]:
                    payload = request["payload"]
                    reference = request["sha256"]
                    query_facts = engine.catalog.query_facts

                    def timed(*args, **kwargs):
                        began = perf_counter()
                        try:
                            return query_facts(*args, **kwargs)
                        finally:
                            total["fact_catalog_ms"] += (perf_counter() - began) * 1000

                    engine.catalog.query_facts = timed
                    try:
                        start = perf_counter()
                        data = getattr(engine, arm)(payload)
                        end = perf_counter()
                    finally:
                        engine.catalog.query_facts = query_facts
                    total["process_ms"] += (end - start) * 1000
                    json.dumps(data, ensure_ascii=False, separators=(",", ":"))
                    total["encode_ms"] += (perf_counter() - end) * 1000
                    start = perf_counter()
                    response = client.post(f"/v1/cells/{arm}", json=payload)
                    end = perf_counter()
                    response.raise_for_status()
                    remote = response.json()["data"]
                    total["http_ms"] += (end - start) * 1000
                    total["parse_ms"] += (perf_counter() - end) * 1000
                    total["bytes"] += len(response.content)
                    for candidate in (data, remote):
                        facts = candidate["facts"] if arm == "stats" else [
                            point for series in candidate["series"] for point in series["points"]]
                        if candidate["missing"] or candidate["run"] or digest(
                            stable_facts({"facts": facts})
                        ) != reference:
                            raise ValueError(f"Published result changed: {case['id']}/{arm}")
                emit({"kind": "published", "case": case["id"], "size": case["size"],
                      "arm": arm, "repeat": repeat, **total, "correct": True})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--location", required=True, type=Path)
    parser.add_argument("--published", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--repeats", type=int, default=3)
    args = parser.parse_args()
    if args.repeats < 1:
        parser.error("Use positive repetitions")
    args.out.mkdir()
    data = {"location": args.location.read_bytes(), "published": args.published.read_bytes()}
    dsn = make_conninfo(os.environ["SANDCUBE_DATABASE_URL"], options="-c default_transaction_read_only=on")
    engine = CubeEngine.__new__(CubeEngine)
    engine.max_cells, engine.method = 512, "OursV2"
    groups = defaultdict(list)
    with (closing(ReadOnlyCatalog(dsn)) as catalog,
          httpx.Client(base_url="http://127.0.0.1:8101", trust_env=False, timeout=30,
                       headers={"Authorization": "Bearer " + os.environ["SANDCUBE_TOKEN"]}) as client,
          (args.out / "raw.jsonl").open("x") as raw):
        engine.catalog = catalog

        def emit(row):
            print(json.dumps(row), file=raw, flush=True)
            groups[row["kind"], row["size"], str(row.get("batch", row.get("arm")))].append(row)

        location(engine, json.loads(data["location"]), args.repeats, emit)
        published(engine, client, json.loads(data["published"]), args.repeats, emit)
    summary = []
    for (kind, size, arm), rows in sorted(groups.items()):
        summary.append({"kind": kind, "size": size, "arm": arm, "samples": len(rows),
                        **{key: median(row[key] for row in rows) for key in rows[0]
                           if key.endswith("_ms") or key in {"window_catalog_reads", "bytes"}}})
    result = {"source_sha256": sha256(Path(__file__).read_bytes()).hexdigest(),
              "engine_sha256": sha256(Path(inspect.getfile(CubeEngine)).read_bytes()).hexdigest(),
              "input_sha256": {name: sha256(value).hexdigest() for name, value in data.items()},
              "summary": summary}
    with (args.out / "summary.json").open("x") as output:
        json.dump(result, output, indent=2)
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
