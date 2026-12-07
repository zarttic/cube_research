"""Replay exact materialized and incremental queries through the existing sandcube API."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import json
import os
from pathlib import Path
from statistics import median
from time import perf_counter

import httpx

from verify_formal_factorized import digest, stable_facts


ARMS = ("recompute", "published", "append_only")


def stats(client, payload, materialize):
    response = client.post("/v1/cells/stats", json={**payload, "materialize": materialize})
    response.raise_for_status()
    data = response.json()
    if data["code"] != "OK":
        raise ValueError(f"Unexpected API response: {data['code']}")
    return data["data"], len(response.content)


def call(client, payload, arm):
    started = perf_counter()
    replies = []
    if arm == "append_only":
        periods = sorted(payload["periods"])
        replies.append(stats(client, {**payload, "periods": periods[:-1]}, False))
        replies.append(stats(client, {**payload, "periods": periods[-1:]}, True))
    else:
        replies.append(stats(client, payload, arm == "recompute"))
    facts = stable_facts({"facts": [fact for data, _ in replies for fact in data["facts"]]})
    missing = sorted((item["sliceId"], item["cellId"])
                     for data, _ in replies for item in data["missing"])
    wall_ms = (perf_counter() - started) * 1000
    rpc = [part for data, _ in replies if data["run"]
           for part in data["run"]["stats"].get("remoteRuns", [])]
    return {
        "wall_ms": wall_ms, "fact_count": len(facts), "facts_sha256": digest(facts), "missing": missing,
        "http_bytes": sum(nbytes for _, nbytes in replies), "http_requests": len(replies),
        "worker_requests": len(rpc),
        "worker_read_calls": sum(part["run"]["stats"].get("readCalls", 0) for part in rpc),
        "worker_read_ms": sum(part["run"]["stats"].get("readMs", 0) for part in rpc),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--formal-run", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--url", default="http://127.0.0.1:8101")
    parser.add_argument("--repeats", type=int, default=5)
    parser.add_argument("--throughput-rounds", type=int, default=5)
    args = parser.parse_args()
    if min(args.repeats, args.throughput_rounds) < 1:
        parser.error("Use positive repetitions and throughput rounds.")
    evidence = args.formal_run.read_bytes()
    cases = [case for case in json.loads(evidence)["cases"] if case["case"] == "native"]
    if len(cases) != 4:
        raise ValueError("Expected the two frozen datasets and worker placements.")
    headers = {"Authorization": "Bearer " + os.environ["SANDCUBE_TOKEN"]}
    results, concurrency = [], []
    with httpx.Client(base_url=args.url, headers=headers, trust_env=False, timeout=90) as client, (
        args.out.open("x", encoding="utf-8")
    ) as out:
        def emit(obj):
            print(json.dumps(obj), file=out, flush=True)

        emit({"type": "manifest", "input_sha256": sha256(evidence).hexdigest(),
              "cases": [{"dataset": case["dataset"], "placement": case["placement"],
                         "query": case["query"], "facts_sha256": case["fact_sha256"]} for case in cases],
              "repeats": args.repeats, "throughput_rounds": args.throughput_rounds})
        for case in cases:
            query, ref = case["query"], case["fact_sha256"]
            checked = call(client, query, "published")
            if checked["facts_sha256"] != ref or checked["missing"]:
                raise ValueError(f"Published facts differ from prior evidence for {case['placement']}")
            for repeat in range(args.repeats):
                offset = repeat % len(ARMS)
                for arm in ARMS[offset:] + ARMS[:offset]:
                    result = call(client, query, arm)
                    row = {"type": "trial", "dataset": case["dataset"], "placement": case["placement"],
                           "arm": arm, "repeat": repeat, **result,
                           "correct": result["facts_sha256"] == ref and not result["missing"]}
                    emit(row)
                    results.append(row)
        case = next(row for row in cases if (row["dataset"], row["placement"]) == ("D2", "w13_w14"))
        with ThreadPoolExecutor(max_workers=4) as pool:
            for count in (1, 4):
                for repeat in range(args.throughput_rounds):
                    arms = ("published", "recompute") if repeat % 2 == 0 else ("recompute", "published")
                    for arm in arms:
                        started = perf_counter()
                        tasks = [pool.submit(call, client, case["query"], arm) for _ in range(count)]
                        samples = [task.result() for task in tasks]
                        elapsed = perf_counter() - started
                        good = sum(row["facts_sha256"] == case["fact_sha256"] and not row["missing"]
                                   for row in samples)
                        row = {"type": "throughput", "dataset": case["dataset"], "placement": case["placement"],
                               "concurrency": count, "arm": arm, "repeat": repeat, "correct": good == count,
                               "requests_per_sec": good / elapsed, "round_ms": elapsed * 1000, "samples": samples}
                        emit(row)
                        concurrency.append(row)
        if not all(row["correct"] for row in [*results, *concurrency]):
            raise SystemExit(f"Some cases changed result. See {args.out}")
        for case in cases:
            key = case["dataset"], case["placement"]
            for arm in ARMS:
                group = [row for row in results if (row["dataset"], row["placement"]) == key and row["arm"] == arm]
                print(*key, arm, f"{median(row['wall_ms'] for row in group):.2f} ms",
                      f"{median(row['worker_read_calls'] for row in group):g} reads", flush=True)


if __name__ == "__main__":
    main()
