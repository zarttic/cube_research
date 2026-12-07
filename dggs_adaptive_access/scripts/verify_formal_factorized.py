"""Validate factorized plans and two-worker reads through the formal cube API."""

from __future__ import annotations

import argparse
from collections import Counter
from hashlib import sha256
import json
import os
from pathlib import Path
from statistics import median
from time import perf_counter

import h3
import httpx


def stable_facts(res):
    fields = ("sliceId", "cellId", "period", "state", "mean", "pixelCount", "validAreaM2",
              "totalAreaM2", "weightSum", "sumValueWeight", "classAreaM2", "minValue", "maxValue")
    return sorted([{k: fact[k] for k in fields} for fact in res["facts"]],
                  key=lambda record: (record["sliceId"], record["cellId"]))


def expand(plan):
    by_slice = {s["sliceId"]: (group, s) for group in plan["groups"] for s in group["slices"]}
    rows = []
    for slice_id in plan["sliceOrder"]:
        if slice_id not in by_slice:
            continue
        group, source = by_slice[slice_id]
        for window in group["windows"]:
            for role, band in source["bands"].items():
                rows.append({"cellId": window["cellId"], "sliceId": slice_id, "band": band,
                             "role": role, "window": window["window"], "uri": source["uri"],
                             "layoutId": group["layoutId"], "worker": source["worker"]})
    return rows


def digest(value):
    return sha256(json.dumps(value, sort_keys=True, allow_nan=False).encode()).hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--storage-run", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--before", type=Path)
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--url", default="http://127.0.0.1:8101")
    args = parser.parse_args()
    assert args.repeats > 0
    original = json.loads(args.storage_run.read_text())
    previous = json.loads(args.before.read_text()) if args.before else None
    baseline = {(row["dataset"], row["placement"], row["case"]): row
                for row in previous["cases"]} if previous else {}
    evidence = {"storage_run_sha256": digest(original), "api": args.url, "cases": []}
    headers = {"Authorization": "Bearer " + os.environ["SANDCUBE_TOKEN"]}
    workers = tuple(original["start_health"])[1:]
    with httpx.Client(headers=headers, timeout=180, trust_env=False) as client:
        def call(path, payload=None, endpoint=args.url):
            response = client.get(endpoint + path) if payload is None else client.post(endpoint + path, json=payload)
            data = response.json()
            if response.status_code >= 400 or data.get("code") != "OK":
                raise RuntimeError(f"{path}: {response.status_code} {data.get('code')} {data.get('message')}")
            return data["data"]

        evidence["health"] = {url: call("/health", endpoint=url) for url in (args.url, *workers)}
        assert tuple(evidence["health"][url]["node"] for url in workers) == ("w13", "w14")
        for case in original["results"]:
            inputs = case["manifest"]
            original_cells = inputs["cells"]
            for placement, registration in case["registrations"].items():
                product = registration["product"]
                for kind, cells in (("native", original_cells),
                                    ("mixed", [h3.cell_to_parent(original_cells[0]), *original_cells[:3]])):
                    payload = {"productId": product, "cells": cells,
                               "periods": sorted({a["year"] for a in inputs["assets"]})}
                    flat = call("/v1/query/plan", payload)
                    assert flat["records"] and flat["plan"]["requests"] == len(flat["records"])
                    row = {"dataset": inputs["dataset"], "placement": placement, "case": kind,
                           "query": payload, "flat_sha256": digest(flat["records"]),
                           "requests": len(flat["records"]), "runs": []}
                    if previous:
                        factor = call("/v1/query/plan", {**payload, "planFormat": "factorized"})
                        assert factor["planFormat"] == "factorized" and factor["groups"]
                        assert expand(factor) == flat["records"]
                        assert factor["plan"] == flat["plan"] and factor["missing"] == flat["missing"]
                        row["plan_groups"] = len(factor["groups"])
                        row["planned_windows"] = sum(len(group["windows"]) for group in factor["groups"])
                        old = baseline[inputs["dataset"], placement, kind]
                        assert row["flat_sha256"] == old["flat_sha256"]
                        repetitions = args.repeats
                    else:
                        repetitions = 1
                    normalized = None
                    for rep in range(repetitions):
                        start = perf_counter()
                        stats = call("/v1/cells/stats", payload)
                        elapsed_ms = (perf_counter() - start) * 1000
                        run = stats["run"]
                        assert run["status"] == "SUCCEEDED"
                        actual_workers = {r["worker"] for r in run["stats"]["remoteRuns"]}
                        expected_workers = set(registration["workers"])
                        assert actual_workers == expected_workers, (actual_workers, expected_workers)
                        assert stats["plan"]["requests"] == row["requests"]
                        comparable = stable_facts(stats)
                        assert comparable
                        normalized = comparable if normalized is None else normalized
                        assert comparable == normalized
                        row["runs"].append({"repeat": rep, "id": run["id"], "wall_ms": elapsed_ms,
                                            "facts": len(comparable), "workers": dict(Counter(
                                                f["worker"] for f in stats["facts"])), "stats": run["stats"]})
                    row["fact_sha256"] = digest(normalized)
                    row["median_wall_ms"] = median(run["wall_ms"] for run in row["runs"])
                    if previous:
                        assert row["fact_sha256"] == old["fact_sha256"]
                    print(inputs["dataset"], placement, kind, row["requests"],
                          row["runs"][0]["facts"], round(row["median_wall_ms"], 2), flush=True)
                    evidence["cases"].append(row)
        if previous:
            for case in original["results"]:
                name = case["manifest"]["dataset"]
                for kind in ("native", "mixed"):
                    results = [r for r in evidence["cases"] if r["dataset"] == name and r["case"] == kind]
                    assert len(results) == 2
                    # Separate experiment products use distinct slice IDs, so validate placement
                    # equality after projecting both IDs onto the original asset position.
                    def by_asset(result):
                        query = {**result["query"], "materialize": False}
                        values = stable_facts(call("/v1/cells/stats", query))
                        for fact in values:
                            fact["sliceId"] = int(fact["sliceId"].rsplit("-", 1)[1])
                        return sorted(values, key=lambda fact: (fact["sliceId"], fact["cellId"]))
                    assert by_asset(results[0]) == by_asset(results[1])
    with args.out.open("x") as stream:
        json.dump(evidence, stream, indent=2)


if __name__ == "__main__":
    main()
