"""Freeze and replay real multi-variable queries against published formal cube facts."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import json
import os
from pathlib import Path
import random
from statistics import median, quantiles
from time import perf_counter

import httpx
import psycopg
from psycopg.rows import dict_row

from sandcube.catalog import CubeCatalog, METHOD_VERSION
from verify_formal_factorized import digest, stable_facts


PRODUCTS = ["kzq_albedo", "kzq_msavi", "kzq_ndvi", "kzq_tgsi"]
ARMS = ("stats", "series")


def freeze():
    with psycopg.connect(os.environ["SANDCUBE_DATABASE_URL"], row_factory=dict_row) as db:
        db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        rows = db.execute(
            "SELECT f.* FROM facts f JOIN slices s ON f.slice_id = s.id "
            "WHERE f.product_id = ANY(%s) AND f.method_version = %s",
            (PRODUCTS, METHOD_VERSION),
        ).fetchall()
    scope_ids = {row["scope_id"] for row in rows}
    if len(scope_ids) != 1:
        raise ValueError(f"Expected one published scope, found {len(scope_ids)}")
    scope = next(iter(scope_ids))
    available = {}
    for row in rows:
        key = row["product_id"], row["period"], row["cell_id"]
        if key in available:
            raise ValueError(f"Expected one slice for each product and period: {key}")
        available[key] = CubeCatalog._fact_row(row)
    periods = sorted({row["period"] for row in rows})
    cells = sorted({row["cell_id"] for row in rows})
    complete = [cell for cell in cells if all((product, period, cell) in available
                for product in PRODUCTS for period in periods)]
    if len(periods) < 12 or len(complete) < 256:
        raise ValueError("Insufficient common published cells or periods")
    random.Random(20261205).shuffle(complete)
    cases = []
    for group in range(8):
        members = complete[group * 32:(group + 1) * 32]
        for label, selection, observed, products in (
            ("small", members[:8], periods[-6:], ["kzq_albedo", "kzq_ndvi"]),
            ("large", members, periods[-12:], PRODUCTS),
        ):
            requests = []
            for product in products:
                facts = [available[product, period, cell] for period in observed for cell in selection]
                payload = {"productId": product, "scopeId": scope, "cells": selection,
                           "periods": observed, "materialize": False}
                requests.append({"payload": payload, "facts": len(facts),
                                 "sha256": digest(stable_facts({"facts": facts}))})
            cases.append({"id": f"{label}-{group}", "size": label, "requests": requests})
    return {"scope": scope, "method_version": METHOD_VERSION, "cases": cases,
            "complete_cells": len(complete), "available_periods": len(periods)}


def query(client, case, arm):
    bodies = []
    started = perf_counter()
    for request in case["requests"]:
        response = client.post(f"/v1/cells/{arm}", json=request["payload"])
        response.raise_for_status()
        data = response.json()
        if data.get("code") != "OK":
            raise ValueError(f"Unexpected API result code {data.get('code')}")
        bodies.append((data["data"], len(response.content)))
    elapsed = (perf_counter() - started) * 1000
    valid, count = True, 0
    for (data, _), request in zip(bodies, case["requests"], strict=True):
        facts = data["facts"] if arm == "stats" else [
            point for series in data["series"] for point in series["points"]]
        count += len(facts)
        valid = (valid and data["run"] is None and not data["missing"]
                 and len(facts) == request["facts"]
                 and digest(stable_facts({"facts": facts})) == request["sha256"])
    return {"case": case["id"], "wall_ms": elapsed, "facts": count, "correct": valid,
            "response_body_bytes": sum(nbytes for _, nbytes in bodies)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--freeze", action="store_true")
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--url", default="http://127.0.0.1:8101")
    args = parser.parse_args()
    if args.repeats < 1:
        parser.error("--repeats must be positive")
    if args.freeze:
        manifest = freeze()
        with args.manifest.open("x") as output:
            json.dump(manifest, output, indent=2)
    data = args.manifest.read_bytes()
    manifest = json.loads(data)
    queries = manifest["cases"]
    args.out.mkdir()
    headers = {"Authorization": "Bearer " + os.environ["SANDCUBE_TOKEN"]}
    summaries = []
    with (args.out / "raw.jsonl").open("x") as output:
        def emit(row):
            print(json.dumps(row), file=output, flush=True)

        with httpx.Client(base_url=args.url, headers=headers, trust_env=False, timeout=30) as client:
            for arm in ARMS:
                for case in queries[:2]:
                    result = query(client, case, arm)
                    emit({"type": "preflight", "arm": arm, **result})
                    if not result["correct"]:
                        raise ValueError("Published API result differs from the frozen SQL reference")
        for label in ("small", "large"):
            cases = [case for case in queries if case["size"] == label]
            for concurrency in (1, 2, 4):
                by_arm = {arm: [] for arm in ARMS}
                with ThreadPoolExecutor(max_workers=concurrency) as pool:
                    for repeat in range(args.repeats):
                        order = ARMS if repeat % 2 == 0 else ARMS[::-1]
                        for arm in order:
                            with httpx.Client(base_url=args.url, headers=headers, trust_env=False,
                                              timeout=40) as client:
                                started = perf_counter()
                                tasks = [pool.submit(query, client, case, arm) for case in cases]
                                samples = [task.result() for task in tasks]
                                elapsed = perf_counter() - started
                            row = {"type": "batch", "size": label, "concurrency": concurrency,
                                   "repeat": repeat, "arm": arm, "samples": samples,
                                   "throughput_per_s": len(samples) / elapsed}
                            emit(row)
                            if not all(sample["correct"] for sample in samples):
                                raise ValueError(f"Published API result changed: {label}/{arm}")
                            by_arm[arm].append(row)
                for arm, batches in by_arm.items():
                    samples = [sample for row in batches for sample in row["samples"]]
                    times = [sample["wall_ms"] for sample in samples]
                    summaries.append({
                        "size": label, "concurrency": concurrency, "arm": arm,
                        "requests": len(samples), "facts_per_query": samples[0]["facts"],
                        "p50_ms": median(times), "p95_ms": quantiles(times, n=20, method="inclusive")[-1],
                        "throughput_p50_per_s": median(row["throughput_per_s"] for row in batches),
                        "response_body_bytes_p50": median(row["response_body_bytes"] for row in samples),
                    })
    with (args.out / "summary.json").open("x") as output:
        json.dump({"manifest_sha256": sha256(data).hexdigest(),
                   "source_sha256": sha256(Path(__file__).read_bytes()).hexdigest(),
                   "summary": summaries}, output, indent=2)
    print(json.dumps(summaries, indent=2))


if __name__ == "__main__":
    main()
