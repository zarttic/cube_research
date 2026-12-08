"""Low-cost, read-only replay of frozen formal published cell statistics.

The official research script ``profile_formal_published_multivariable.py``
replays eight small and eight wide groups at concurrency 1/2/4.  This driver
keeps the same request payloads and verification helpers, but restricts the
run to at most two small and two wide frozen groups, three paired
``stats``/``series`` repeats, and one direct-worker ``materialize=false`` pass.

Every request uses ``materialize: false``.  No product, slice, scope, fact, or
run is written.  Credentials come from the already-configured
``SANDCUBE_TOKEN`` environment variable and are never printed or recorded.
"""

from __future__ import annotations

import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
from statistics import median
import sys
from time import perf_counter

import httpx

REPO = Path(os.environ.get("CUBE_RESEARCH_REPO", "/home/liyajun/projects/cube_research"))
sys.path.insert(0, str(REPO / "dggs_adaptive_access" / "scripts"))
from verify_formal_factorized import digest, stable_facts  # noqa: E402

ARMS = ("stats", "series")
MAX_SMALL = 2
MAX_WIDE = 2


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, required=True,
                        help="Frozen E17 manifest with case payloads and sha256 references")
    parser.add_argument("--out", type=Path, required=True,
                        help="Evidence directory (script and already-written files live here)")
    parser.add_argument("--cases", nargs="+", required=True,
                        help="Two small-* and at most two large-* group IDs")
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--url", default="http://127.0.0.1:8101")
    parser.add_argument("--timeout", type=float, default=90.0)
    args = parser.parse_args()
    if args.repeats != 3:
        parser.error("This ticket fixes the replay at three paired repeats.")
    if not os.environ.get("SANDCUBE_TOKEN"):
        parser.error("SANDCUBE_TOKEN is not configured in the environment.")
    return args


def select_cases(manifest: dict, wanted: list[str]) -> list[dict]:
    by_id = {case["id"]: case for case in manifest["cases"]}
    missing = [case_id for case_id in wanted if case_id not in by_id]
    if missing:
        raise SystemExit(f"Unknown frozen cases: {missing}")
    selected = [by_id[case_id] for case_id in wanted]
    small = [case for case in selected if case["size"] == "small"]
    wide = [case for case in selected if case["size"] == "large"]
    if len(small) > MAX_SMALL or len(wide) > MAX_WIDE:
        raise SystemExit("At most two small and two wide groups are allowed.")
    if not small:
        raise SystemExit("Select at least one small group.")
    if len({case["id"] for case in selected}) != len(selected):
        raise SystemExit("Duplicate case selection.")
    return selected


def call(client: httpx.Client, base: str, path: str, payload: dict | None, timeout: float):
    url = base.rstrip("/") + path
    started = perf_counter()
    response = client.get(url) if payload is None else client.post(url, json=payload)
    elapsed_ms = (perf_counter() - started) * 1000
    response.raise_for_status()
    body = response.json()
    if body.get("code") != "OK":
        raise RuntimeError(f"{path}: {body.get('code')} {body.get('message')}")
    return body["data"], elapsed_ms, len(response.content)


def arm_facts(data: dict, arm: str) -> list[dict]:
    if arm == "stats":
        return data.get("facts") or []
    return [point for series in data.get("series") or [] for point in series.get("points") or []]


def check_published(data: dict, arm: str, expected: dict) -> tuple[list[dict], dict]:
    facts = arm_facts(data, arm)
    facts_hash = digest(stable_facts({"facts": facts}))
    missing = data.get("missing") or []
    correct = (
        data.get("run") is None
        and not missing
        and len(facts) == expected["facts"]
        and facts_hash == expected["sha256"]
    )
    return facts, {
        "facts": len(facts),
        "missing": len(missing),
        "run": data.get("run"),
        "sha256": facts_hash,
        "expected_sha256": expected["sha256"],
        "correct": correct,
    }


def plans_for_group(client: httpx.Client, base: str, case: dict, timeout: float) -> dict:
    plans = {}
    for request in case["requests"]:
        payload = request["payload"]
        data, plan_ms, plan_bytes = call(client, base, "/v1/query/plan", payload, timeout)
        by_worker: dict[str, set[str]] = {}
        for record in data.get("records") or []:
            worker = record.get("worker")
            if worker:
                by_worker.setdefault(worker, set()).add(record["sliceId"])
        expected_records = request["facts"]
        if len(data.get("records") or []) != expected_records or data.get("missing"):
            raise SystemExit(
                f"Plan changed for {case['id']}/{payload['productId']}: "
                f"records={len(data.get('records') or [])} expected={expected_records} "
                f"missing={len(data.get('missing') or [])}"
            )
        plans[payload["productId"]] = {
            "records": len(data.get("records") or []),
            "plan_ms": plan_ms,
            "plan_bytes": plan_bytes,
            "by_worker": {worker: sorted(slice_ids)
                          for worker, slice_ids in sorted(by_worker.items())},
        }
    return plans


def health(client: httpx.Client, url: str, timeout: float) -> dict:
    data, elapsed_ms, nbytes = call(client, url, "/health", None, timeout)
    return {"url": url, "http_ms": elapsed_ms, "bytes": nbytes,
            "node": data.get("node"), "counts": data.get("counts"),
            "root": data.get("root"), "storage": data.get("storage")}


def emit(stream, row: dict) -> None:
    print(json.dumps(row, sort_keys=True), file=stream, flush=True)


def main() -> int:
    args = parse_args()
    raw_path = args.out / "raw.jsonl"
    summary_path = args.out / "summary.json"
    selection_path = args.out / "selection.json"
    for path in (raw_path, summary_path, selection_path):
        if path.exists():
            raise SystemExit(f"Refusing to overwrite existing evidence: {path}")

    manifest_bytes = args.manifest.read_bytes()
    manifest = json.loads(manifest_bytes)
    selected = select_cases(manifest, args.cases)
    selection = {
        "source_manifest": str(args.manifest),
        "source_manifest_sha256": sha256(manifest_bytes).hexdigest(),
        "scope": manifest.get("scope"),
        "method_version": manifest.get("method_version"),
        "complete_cells": manifest.get("complete_cells"),
        "available_periods": manifest.get("available_periods"),
        "repeats": args.repeats,
        "arms": list(ARMS),
        "materialize": False,
        "cases": selected,
    }
    selection_path.write_text(json.dumps(selection, indent=2) + "\n")

    headers = {"Authorization": "Bearer " + os.environ["SANDCUBE_TOKEN"]}
    coordinator_rows: list[dict] = []
    worker_rows: list[dict] = []
    coordinator_batches: list[dict] = []
    worker_batches: list[dict] = []
    worker_plan_rows: list[dict] = []
    health_rows: list[dict] = []

    with (
        httpx.Client(headers=headers, trust_env=False, timeout=args.timeout) as client,
        raw_path.open("x", encoding="utf-8") as raw,
    ):
        emit(raw, {"type": "selection", **selection})
        coordinator_health = health(client, args.url, args.timeout)
        health_rows.append(coordinator_health)
        emit(raw, {"type": "health", **coordinator_health})

        plans_by_group = {}
        for case in selected:
            plans = plans_for_group(client, args.url, case, args.timeout)
            plans_by_group[case["id"]] = plans
            for product_id, plan in plans.items():
                row = {"type": "plan", "group": case["id"], "size": case["size"],
                       "product": product_id, "records": plan["records"],
                       "plan_ms": plan["plan_ms"], "plan_bytes": plan["plan_bytes"],
                       "workers": {worker: len(slice_ids)
                                   for worker, slice_ids in plan["by_worker"].items()}}
                worker_plan_rows.append(row)
                emit(raw, row)

        workers = sorted({worker for plans in plans_by_group.values()
                          for plan in plans.values() for worker in plan["by_worker"]})
        for worker in workers:
            row = health(client, worker, args.timeout)
            health_rows.append(row)
            emit(raw, {"type": "health", **row})

        for group_index, case in enumerate(selected):
            group_id, size = case["id"], case["size"]
            for repeat in range(args.repeats):
                order = ARMS if (group_index + repeat) % 2 == 0 else ARMS[::-1]
                for arm in order:
                    batch_started = perf_counter()
                    batch_bytes = 0
                    batch_correct = True
                    for request in case["requests"]:
                        product_id = request["payload"]["productId"]
                        payload = {**request["payload"], "materialize": False}
                        data, request_ms, nbytes = call(client, args.url, f"/v1/cells/{arm}",
                                                        payload, args.timeout)
                        facts, checked = check_published(data, arm, request)
                        row = {"type": "coordinator_request", "group": group_id,
                               "size": size, "repeat": repeat, "arm": arm,
                               "product": product_id, "http_ms": request_ms,
                               "bytes": nbytes, **checked}
                        coordinator_rows.append(row)
                        emit(raw, row)
                        batch_bytes += nbytes
                        batch_correct = batch_correct and checked["correct"]
                    row = {"type": "coordinator_batch", "group": group_id, "size": size,
                           "repeat": repeat, "arm": arm, "requests": len(case["requests"]),
                           "wall_ms": (perf_counter() - batch_started) * 1000,
                           "bytes": batch_bytes, "correct": batch_correct}
                    coordinator_batches.append(row)
                    emit(raw, row)

                batch_started = perf_counter()
                batch_facts = 0
                batch_correct = True
                products = []
                for request in case["requests"]:
                    product_id = request["payload"]["productId"]
                    merged, product_ms, product_bytes = [], 0.0, 0
                    plans = plans_by_group[group_id][product_id]["by_worker"]
                    for worker, slice_ids in plans.items():
                        payload = {**request["payload"], "sliceIds": slice_ids,
                                   "materialize": False}
                        data, request_ms, nbytes = call(client, worker, "/v1/cells/stats",
                                                        payload, args.timeout)
                        local_facts, checked = check_published(data, "stats", request)
                        row = {"type": "worker_request", "group": group_id, "size": size,
                               "repeat": repeat, "product": product_id, "worker": worker,
                               "slices": len(slice_ids), "http_ms": request_ms,
                               "bytes": nbytes, "run": checked["run"],
                               "missing": checked["missing"], "facts": checked["facts"],
                               "sha256": checked["sha256"],
                               "expected_sha256": request["sha256"]}
                        worker_rows.append(row)
                        emit(raw, row)
                        merged.extend(local_facts)
                        product_ms += request_ms
                        product_bytes += nbytes
                    product_hash = digest(stable_facts({"facts": merged}))
                    product_correct = (
                        len(merged) == request["facts"]
                        and product_hash == request["sha256"]
                    )
                    row = {"type": "worker_product_batch", "group": group_id,
                           "size": size, "repeat": repeat, "product": product_id,
                           "workers": len(plans), "facts": len(merged),
                           "wall_ms": product_ms, "bytes": product_bytes,
                           "sha256": product_hash,
                           "expected_sha256": request["sha256"],
                           "correct": product_correct}
                    products.append(row)
                    emit(raw, row)
                    batch_facts += len(merged)
                    batch_correct = batch_correct and product_correct
                row = {"type": "worker_batch", "group": group_id, "size": size,
                       "repeat": repeat, "arm": "stats",
                       "products": len(products), "facts": batch_facts,
                       "wall_ms": (perf_counter() - batch_started) * 1000,
                       "correct": batch_correct}
                worker_batches.append(row)
                emit(raw, row)

    coordinator_by_size_arm = []
    for size in ("small", "large"):
        for arm in ARMS:
            requests = [row for row in coordinator_rows
                        if row["size"] == size and row["arm"] == arm]
            batches = [row for row in coordinator_batches
                       if row["size"] == size and row["arm"] == arm]
            if not requests:
                continue
            coordinator_by_size_arm.append({
                "size": size, "arm": arm,
                "requests": len(requests),
                "groups": len({row["group"] for row in requests}),
                "facts_total": sum(row["facts"] for row in requests),
                "bytes_total": sum(row["bytes"] for row in requests),
                "correct": all(row["correct"] for row in requests),
                "request_ms_p50": median(row["http_ms"] for row in requests),
                "batch_ms_p50": median(row["wall_ms"] for row in batches),
            })

    worker_by_size = []
    for size in ("small", "large"):
        requests = [row for row in worker_rows if row["size"] == size]
        batches = [row for row in worker_batches if row["size"] == size]
        if not requests:
            continue
        worker_by_size.append({
            "size": size, "arm": "stats",
            "worker_requests": len(requests),
            "groups": len({row["group"] for row in requests}),
            "facts_total": sum(row["facts"] for row in requests),
            "bytes_total": sum(row["bytes"] for row in requests),
            "correct": all(row["correct"] for row in batches),
            "request_ms_p50": median(row["http_ms"] for row in requests),
            "batch_ms_p50": median(row["wall_ms"] for row in batches),
        })

    paired_ratios = {}
    for size in ("small", "large"):
        ratios = []
        for group_id in {row["group"] for row in coordinator_batches if row["size"] == size}:
            for repeat in range(args.repeats):
                stats = next(row for row in coordinator_batches
                             if row["group"] == group_id and row["repeat"] == repeat
                             and row["arm"] == "stats")
                series = next(row for row in coordinator_batches
                              if row["group"] == group_id and row["repeat"] == repeat
                              and row["arm"] == "series")
                ratios.append(stats["wall_ms"] / series["wall_ms"])
        if ratios:
            paired_ratios[size] = {"samples": len(ratios), "stats_over_series_p50": median(ratios)}

    worker_over_coordinator = {}
    for size in ("small", "large"):
        ratios = []
        for group_id in {row["group"] for row in worker_batches if row["size"] == size}:
            for repeat in range(args.repeats):
                worker = next(row for row in worker_batches
                              if row["group"] == group_id and row["repeat"] == repeat)
                stats = next(row for row in coordinator_batches
                             if row["group"] == group_id and row["repeat"] == repeat
                             and row["arm"] == "stats")
                ratios.append(worker["wall_ms"] / stats["wall_ms"])
        if ratios:
            worker_over_coordinator[size] = {"samples": len(ratios),
                                             "direct_worker_over_coordinator_p50": median(ratios)}

    summary = {
        "scope": {
            "source_manifest": str(args.manifest),
            "source_manifest_sha256": sha256(manifest_bytes).hexdigest(),
            "api": args.url,
            "groups": [case["id"] for case in selected],
            "small_groups": [case["id"] for case in selected if case["size"] == "small"],
            "wide_groups": [case["id"] for case in selected if case["size"] == "large"],
            "repeats": args.repeats,
            "arms": list(ARMS),
            "coordinator_requests": len(coordinator_rows),
            "direct_worker_requests": len(worker_rows),
            "materialize": False,
            "selection_sha256": digest(selection),
        },
        "coordinator": coordinator_by_size_arm,
        "direct_worker": worker_by_size,
        "paired": {"coordinator": paired_ratios,
                   "direct_worker_over_coordinator": worker_over_coordinator},
        "verification": {
            "coordinator_requests_all_match": all(row["correct"] for row in coordinator_rows),
            "coordinator_batches_all_correct":
                all(row["correct"] for row in coordinator_batches),
            "direct_worker_batches_all_match": all(row["correct"] for row in worker_batches),
            "published_runs_returned": sum(row["run"] is not None
                                           for row in coordinator_rows),
            "missing_rows": sum(row["missing"] for row in coordinator_rows),
            "expected_facts_total": sum(request["facts"] for case in selected
                                        for request in case["requests"])
                                        * args.repeats * len(ARMS),
            "observed_facts_total": sum(row["facts"] for row in coordinator_rows),
        },
        "workers": health_rows,
        "plans": worker_plan_rows,
        "source_sha256": sha256(Path(__file__).read_bytes()).hexdigest(),
    }
    summary_path.write_text(json.dumps(summary, indent=2) + "\n")
    print(json.dumps(summary, indent=2))
    if not all((
        summary["verification"]["coordinator_requests_all_match"],
        summary["verification"]["coordinator_batches_all_correct"],
        summary["verification"]["direct_worker_batches_all_match"],
    )):
        raise SystemExit("Published replay differed from the frozen manifest.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
