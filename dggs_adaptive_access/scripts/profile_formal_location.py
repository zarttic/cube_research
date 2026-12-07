"""Time data location on the formal API and attribute current planner costs."""

import argparse
from collections import Counter, defaultdict
from contextlib import closing, contextmanager
from hashlib import sha256
import inspect
import json
import os
from pathlib import Path
import random
from statistics import median, quantiles
from time import perf_counter

import h3
import httpx
import psycopg
from psycopg.conninfo import make_conninfo

from sandcube.catalog import CubeCatalog
from sandcube.engine import CubeEngine
from verify_formal_factorized import digest, expand


PRODUCTS = ("kzq_ndvi", "kzq_albedo", "kzq_msavi", "kzq_tgsi")


def frozen_queries():
    with psycopg.connect(os.environ["SANDCUBE_DATABASE_URL"]) as db:
        db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        scope, = db.execute("SELECT id FROM scopes ORDER BY id").fetchone()
        layouts, = db.execute("SELECT array_agg(DISTINCT layout_id) FROM slices "
                              "WHERE product_id = ANY(%s)", (list(PRODUCTS),)).fetchone()
        cells = [cell for cell, in db.execute(
            "SELECT cell_id FROM windows WHERE layout_id = ANY(%s) GROUP BY cell_id "
            "HAVING count(*) = %s ORDER BY cell_id", (layouts, len(layouts)))]
        periods = [period for period, in db.execute(
            "SELECT DISTINCT period FROM slices WHERE product_id = ANY(%s) ORDER BY period",
            (list(PRODUCTS),))]
    assert len(cells) >= 256 and len(periods) >= 12
    random.Random(20261205).shuffle(cells)
    queries = []
    for i, product in enumerate(PRODUCTS):
        area = cells[i * 64:(i + 1) * 64]
        for label, selection, observed, use_scope in (
            ("small", area[:8], periods[-2:], True),
            ("wide_time", area[:8], periods, True),
            ("wide_space", area, periods[-12:], True),
            ("mixed_missing", [*area[:8], area[0], h3.latlng_to_cell(0, 0, 8)],
             periods[-6:], True),
        ):
            payload = {"productId": product, "cells": selection, "periods": observed}
            if use_scope:
                payload["scopeId"] = scope
            queries.append({"case": f"{label}:{product}", "size": label, "payload": payload})
    return {"queries": queries, "cached_cells": len(cells), "layouts": sorted(layouts),
            "available_periods": len(periods), "seed": 20261205}


class ReadOnlyCatalog(CubeCatalog):
    """Use the installed catalog readers without the constructor's schema DDL."""

    def _init(self):
        pass


def canonical(data, form):
    records = data["records"] if form == "flat" else expand(data)
    missing = sorted((row["cellId"], row["sliceId"], row["reason"]) for row in data["missing"])
    return digest({"records": records, "missing": missing, "plan": data["plan"]})


@contextmanager
def instrument(engine):
    phases = defaultdict(float)
    counts = Counter()
    methods = [(engine.catalog, name) for name in
               ("get_product", "get_scope", "list_slices", "get_layout", "get_window")]
    methods += [(engine, name) for name in ("_grouped_plan", "_plan_stats")]
    originals = [(owner, name, getattr(owner, name)) for owner, name in methods]

    def wrap(name, call):
        def measure(*args, **kwargs):
            start = perf_counter()
            try:
                return call(*args, **kwargs)
            finally:
                phases[name] += (perf_counter() - start) * 1000
                counts[name] += 1
        return measure

    try:
        for owner, name, call in originals:
            setattr(owner, name, wrap(name, call))
        yield phases, counts
    finally:
        for owner, name, call in originals:
            setattr(owner, name, call)


def request(client, payload, form):
    start = perf_counter()
    response = client.post("/v1/query/plan", json={**payload, "planFormat": form})
    end = perf_counter()
    response.raise_for_status()
    body = response.json()
    if body["code"] != "OK":
        raise ValueError(f"Unexpected result code {body['code']}")
    return body["data"], {"http_ms": (end - start) * 1000, "bytes": len(response.content),
                          "parse_ms": (perf_counter() - end) * 1000}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--repeats", type=int, default=5)
    parser.add_argument("--url", default="http://127.0.0.1:8101")
    args = parser.parse_args()
    if args.repeats < 2:
        parser.error("Use at least two repeats for the latency summary")
    manifest = frozen_queries()
    args.out.mkdir()
    with (args.out / "inputs.json").open("x") as out:
        json.dump(manifest, out, indent=2)
    headers = {"Authorization": "Bearer " + os.environ["SANDCUBE_TOKEN"]}
    dsn = make_conninfo(os.environ["SANDCUBE_DATABASE_URL"], options="-c default_transaction_read_only=on")
    engine = CubeEngine.__new__(CubeEngine)
    engine.max_cells, engine.method = 512, "OursV2"
    groups = defaultdict(list)
    with (closing(ReadOnlyCatalog(dsn)) as catalog,
          httpx.Client(base_url=args.url, headers=headers, trust_env=False, timeout=30) as client,
          (args.out / "raw.jsonl").open("x") as raw):
        engine.catalog = catalog
        for i, row in enumerate(manifest["queries"]):
            payload = row["payload"]
            ref, _ = request(client, payload, "flat")
            ref_hash = canonical(ref, "flat")
            for repeat in range(args.repeats):
                order = ("flat", "factorized") if (i + repeat) % 2 == 0 else ("factorized", "flat")
                for form in order:
                    data, http = request(client, payload, form)
                    with instrument(engine) as (phases, calls):
                        start = perf_counter()
                        offline = engine.plan({**payload, "planFormat": form})
                        elapsed = (perf_counter() - start) * 1000
                    start = perf_counter()
                    json.dumps(offline, separators=(",", ":"), ensure_ascii=False)
                    encode = (perf_counter() - start) * 1000
                    result = {**http, "form": form, "size": row["size"], "case": row["case"],
                              "repeat": repeat, "plan_ms": elapsed, "json_encode_ms": encode,
                              "window_ms": phases["get_window"],
                              "other_catalog_ms": sum(phases[k] for k in (
                                  "get_product", "get_scope", "list_slices", "get_layout")),
                              "grouping_ms": phases["_grouped_plan"], "metrics_ms": phases["_plan_stats"],
                              "catalog_calls": dict(calls), "requests": data["plan"]["requests"],
                              "missing": len(data["missing"]), "sha256": ref_hash,
                              "correct": canonical(data, form) == canonical(offline, form) == ref_hash}
                    print(json.dumps(result), file=raw, flush=True)
                    if not result["correct"]:
                        raise ValueError(f"Different locations: {row['case']}/{form}")
                    groups[row["size"], form].append(result)
    summary = [
        {"size": size, "form": form, "samples": len(rows),
         **{f"{field}_p50": median(row[field] for row in rows) for field in (
             "http_ms", "bytes", "plan_ms", "window_ms", "other_catalog_ms", "parse_ms", "json_encode_ms",
             "requests", "missing")},
         "http_ms_p95": quantiles([row["http_ms"] for row in rows], n=20, method="inclusive")[-1]}
        for (size, form), rows in sorted(groups.items())
    ]
    with (args.out / "summary.json").open("x") as out:
        json.dump({"source_sha256": sha256(Path(__file__).read_bytes()).hexdigest(),
                   "engine_sha256": sha256(Path(inspect.getfile(CubeEngine)).read_bytes()).hexdigest(),
                   "repeats": args.repeats, "summary": summary}, out, indent=2)
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
