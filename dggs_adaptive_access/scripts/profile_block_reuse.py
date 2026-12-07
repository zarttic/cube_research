"""Isolate repeated window-to-block geometry in B6 and V2 planning."""

from __future__ import annotations

import argparse
import cProfile
from functools import lru_cache
import hashlib
import json
from pathlib import Path
import pstats
from statistics import median
from time import perf_counter_ns
from unittest.mock import patch

import yaml

from dggs_aa import blocks, planner
from dggs_aa.core import Request
from dggs_aa.index_v15.adapters import make_adapter
from dggs_aa.index_v15.native_plan import NativeWindowIndex
from dggs_aa.v14.access import load_model


def signature(plan):
    return (plan.kind, tuple((unit.window, unit.block, tuple(unit.req_indices)) for unit in plan.units), plan.features)


def planning_run(index, requests, method, model, memory, cached):
    plan = planner.block_plan if method == "B6" else planner.plan_group_v2
    if method == "B6":
        model = planner._model_for(model, "block")
    window_blocks = lru_cache(maxsize=32768)(blocks.window_blocks) if cached else blocks.window_blocks
    outputs = []
    with patch.object(planner, "window_blocks", window_blocks), patch.object(blocks, "window_blocks", window_blocks):
        start = perf_counter_ns()
        for aid, rows in requests:
            asset = index.assets[aid]
            result = plan(rows, asset, model) if method == "B6" else plan(rows, asset, model, memory, stage="B")
            outputs.append(result)
        elapsed = (perf_counter_ns() - start) / 1e6
    info = window_blocks.cache_info()._asdict() if cached else None
    return elapsed, [signature(plan) for plan in outputs], info


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--repeats", type=int, default=7)
    args = parser.parse_args()
    if args.repeats <= 0:
        parser.error("repeats must be positive")
    payload = args.manifest.read_bytes()
    manifest = json.loads(payload)
    index = NativeWindowIndex(Path(manifest["dataset"]), make_adapter("h3"), 8)
    model = load_model(Path("results/v14/D0_M"))
    cfg = yaml.safe_load(Path("configs/v14/access.yaml").read_text())
    memory = int(cfg["execution"]["memory_budget_mib"]) * (1024**2)
    results = []
    for query in manifest["queries"]:
        pairs, positions = index.query(query["cells"], query["years"], query["variables"])
        groups = index.factorize(pairs, positions, query["years"], query["variables"])
        requests = [
            (aid, [Request(pos, query["id"], cell, aid, 1, window) for pos, cell, window in group.windows])
            for group in groups for aid in group.assets
        ]
        for method in ("B6", "OursV2"):
            timings = ([], [])
            for repeat in range(args.repeats):
                for cached in ([False, True] if repeat % 2 == 0 else [True, False]):
                    elapsed, result, cache = planning_run(index, requests, method, model, memory, cached)
                    timings[int(cached)].append(elapsed)
                    if cached:
                        cached_plans = result
                        cache_info = cache
                    else:
                        base_plans = result
                if base_plans != cached_plans:
                    raise RuntimeError(f"{query['id']} {method} changed plan geometry")
            profiler = cProfile.Profile()
            elapsed, _, _ = profiler.runcall(planning_run, index, requests, method, model, memory, False)
            profile = pstats.Stats(profiler).stats
            scoped = {}
            for (_, _, name), (_, calls, own, cum, _) in profile.items():
                if name in {"window_blocks", "block_window", "group_stats", "candidate_stats",
                            "component_mbr_plan", "greedy_merge_plan", "mbr_plan", "cost", "plan_group_v2"}:
                    scoped[name] = {"calls": calls, "own_ms": own * 1e3, "inclusive_ms": cum * 1e3}
            results.append({
                "query": query["id"], "method": method, "groups": len(requests),
                "requests": sum(len(r) for _, r in requests),
                "base_ms": timings[0], "cached_ms": timings[1], "cache": cache_info, "profile": scoped,
                "profiled_planning_ms": elapsed,
            })
            print(manifest["dataset"], query["id"], method, len(requests),
                  round(median(timings[0]), 2), round(median(timings[1]), 2), flush=True)
    with args.out.open("x") as stream:
        json.dump({"dataset": manifest["dataset"], "query_manifest_sha256": hashlib.sha256(payload).hexdigest(),
                   "results": results}, stream, indent=2)


if __name__ == "__main__":
    main()
