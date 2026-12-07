"""Measure query-local window-to-block reuse against both uncached planners."""

from __future__ import annotations

import argparse
from functools import lru_cache
from hashlib import sha256
import json
import os
from pathlib import Path
from statistics import median
import subprocess
import sys
from time import sleep
from unittest.mock import patch

from benchmark_indexed_read import measure
from dggs_aa import blocks, planner


DATASETS = ("D0_M", "D2", "D0_L")
QUERIES = ("n10-0-1", "n10-1-0")
ARMS = (
    ("B6", "B6", False),
    ("B6-C", "B6", True),
    ("V2", "OursV2", False),
    ("V3-window", "OursV2", True),
)


def run_child(manifest_path: Path, query_id: str, arm: str) -> dict:
    manifest_bytes = manifest_path.read_bytes()
    manifest = json.loads(manifest_bytes)
    query = next(q for q in manifest["queries"] if q["id"] == query_id)
    _, method, cached = next(spec for spec in ARMS if spec[0] == arm)
    encoded = json.dumps(query)
    dataset = Path(manifest["dataset"])
    if cached:
        cache = lru_cache(maxsize=32768)(blocks.window_blocks)
        # Keep cost evaluation, asset-specific data, and reconstruction unchanged.
        with patch.object(planner, "window_blocks", cache), patch.object(blocks, "window_blocks", cache):
            result = measure(dataset, encoded, "factorized_stream", method)
        result["block_cache"] = cache.cache_info()._asdict()
    else:
        result = measure(dataset, encoded, "factorized_stream", method)
    result["query_manifest_sha256"] = sha256(manifest_bytes).hexdigest()
    return result


def wait_for_n10(stamp: str) -> dict[str, dict]:
    raw = Path("results/v15/raw")
    summary = Path("results/v15/summaries")
    for _ in range(360):
        if all((summary / f"indexed_read_{d}_{stamp}.json").is_file() for d in DATASETS):
            break
        sleep(30)
    else:
        raise RuntimeError(f"N10 matrix {stamp} did not produce all summaries in three hours")

    refs = {}
    for dataset in DATASETS:
        payload = json.loads((summary / f"indexed_read_{dataset}_{stamp}.json").read_text())
        if payload["rows"] != 96 or payload["correct"] != payload["rows"]:
            raise RuntimeError(f"Cannot reuse failed or incomplete N10 matrix: {dataset}")
        lines = (raw / f"indexed_read_{dataset}_{stamp}.jsonl").read_text().splitlines()
        refs[dataset] = {row["query"]: row for row in map(json.loads, lines) if row["mode"] == "reference"}
        if any(query not in refs[dataset] for query in QUERIES):
            raise RuntimeError(f"Missing independent references: {dataset}")
    return refs


def run_matrix(stamp: str, out: Path, summary: Path) -> int:
    print(f"Waiting for N10 {stamp}; then running block-reuse pairs", flush=True)
    references = wait_for_n10(stamp)
    rows = []
    with out.open("x") as stream:
        for dataset in DATASETS:
            manifest = Path(f"manifests/v15/queries/indexed_read_{dataset}.json")
            for i, query in enumerate(QUERIES):
                reference = references[dataset][query]
                for rep in range(3):
                    start = (i + rep) % len(ARMS)
                    for arm, _, _ in ARMS[start:] + ARMS[:start]:
                        command = [sys.executable, __file__, "--manifest", str(manifest),
                                   "--query", query, "--arm", arm]
                        run = subprocess.run(command, capture_output=True, text=True, env={
                            **os.environ, "OMP_NUM_THREADS": "1", "OPENBLAS_NUM_THREADS": "1",
                        })
                        key = {"dataset_key": dataset, "query": query, "arm": arm, "repeat": rep}
                        if run.returncode:
                            result = {**key, "correct": False, "returncode": run.returncode,
                                      "failure": run.stderr}
                        else:
                            result = {**json.loads(run.stdout), **key}
                            correct = (
                                result["output_sha256"] == reference["output_sha256"]
                                and result["query_manifest_sha256"] == reference["query_manifest_sha256"]
                                and result["requests"] == reference["requests"]
                            )
                            result["correct"] = correct
                        print(json.dumps(result), file=stream, flush=True)
                        rows.append(result)
                        print(dataset, query, arm, rep, result["correct"],
                              round(result.get("wall_ms", 0), 3), flush=True)

    comparisons = []
    for dataset in DATASETS:
        for query in QUERIES:
            arms = {}
            for arm, _, _ in ARMS:
                group = [row for row in rows if row["dataset_key"] == dataset and row["query"] == query
                         and row["arm"] == arm and row["correct"]]
                if len(group) == 3:
                    arms[arm] = {name: median(row[name] for row in group)
                                 for name in ("wall_ms", "block_plan_ms", "read_ms", "peak_rss_bytes")}
            comparisons.append({"dataset": dataset, "query": query, "arms": arms})
    with summary.open("x") as stream:
        json.dump({"n10_run": stamp, "rows": len(rows),
                   "correct": sum(bool(row["correct"]) for row in rows),
                   "comparisons": comparisons}, stream, indent=2)
    return int(not all(row["correct"] for row in rows))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--n10-run")
    parser.add_argument("--out", type=Path)
    parser.add_argument("--summary", type=Path)
    parser.add_argument("--manifest", type=Path)
    parser.add_argument("--query")
    parser.add_argument("--arm", choices=[arm for arm, _, _ in ARMS])
    args = parser.parse_args()
    if args.n10_run and args.out and args.summary:
        return run_matrix(args.n10_run, args.out, args.summary)
    if args.manifest and args.query and args.arm:
        print(json.dumps(run_child(args.manifest, args.query, args.arm)))
        return 0
    parser.error("Supply --n10-run/--out/--summary or --manifest/--query/--arm")


if __name__ == "__main__":
    raise SystemExit(main())
