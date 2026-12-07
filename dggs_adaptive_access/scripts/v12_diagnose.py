"""T0 group-level diagnosis for the V1.2 plan.

For selected old-E0 and E3-block512 queries, enumerate the existing candidate
plans per (asset, band) group, execute each candidate locally with the same
Reader, and log real timing + amplification statistics.  No test-set tuning.
"""
from __future__ import annotations

import json
import random
import time
from pathlib import Path

import numpy as np

from dggs_aa.benchmark import load_assets, load_or_fit_model
from dggs_aa.core import Asset, Request, ensure_dir, load_config, win_area
from dggs_aa.methods import _exec_block_plan, _exec_window_plan
from dggs_aa.planner import (block_plan, candidate_stats, component_mbr_plan,
                             greedy_merge_plan, group_stats, independent_plan,
                             mbr_plan, plan_group, plan_group_v2)
from dggs_aa.queries import load_queries, materialize
from dggs_aa.reader import Reader


def _run_plan(plan, reqs, reader, asset, out, recon):
    if plan.kind == "block":
        _exec_block_plan(plan, reqs, reader, asset, out, recon)
    else:
        _exec_window_plan(plan, reqs, reader, asset, out, recon)


def diagnose_query(cfg, query, assets, model, out_path: Path, source: str = "") -> None:
    reqs, _ = materialize(query, assets)
    groups: dict[tuple[str, int], list[Request]] = {}
    for r in reqs:
        groups.setdefault((r.asset_id, r.band), []).append(r)
    by_id = {a.asset_id: a for a in assets}
    for (aid, band), rs in groups.items():
        asset = by_id[aid]
        st = group_stats(rs, asset)
        candidates = [
            ("independent", independent_plan(rs, asset, model.merged)),
            ("block", block_plan(rs, asset, model.merged)),
            ("component", component_mbr_plan(rs, asset, model.merged)),
            ("mbr", mbr_plan(rs, asset, model.merged)),
        ]
        if len(rs) <= 24:
            candidates.append(("greedy", greedy_merge_plan(
                rs, asset, model.merged, 256 * 2**20)))
        random.Random(1234 + len(rs)).shuffle(candidates)
        with Reader(by_id, cache_mib=32, threads=1) as reader:
            for name, plan in candidates:
                cs = candidate_stats(plan, rs, asset, int(st["U"]))
                out, recon = {}, [0.0]
                before = (reader.stats.read_calls, reader.stats.pixels_read,
                          reader.stats.read_ms)
                t0 = time.perf_counter()
                _run_plan(plan, rs, reader, asset, out, recon)
                total = (time.perf_counter() - t0) * 1e3
                after = (reader.stats.read_calls, reader.stats.pixels_read,
                         reader.stats.read_ms)
                row = {
                    "source": source,
                    "query_id": query["query_id"], "scenario": query["scenario"],
                    "size": query["size"], "asset": aid, "band": band,
                    "candidate": name, "n": len(rs),
                    "group_stats": st, "candidate_stats": cs,
                    "features": list(plan.features),
                    "predicted_ms": plan.predicted_ms,
                    "plan_ms": plan.notes.get("plan_ms"),
                    "read_calls": after[0] - before[0],
                    "read_pixels": after[1] - before[1],
                    "read_ms": after[2] - before[2],
                    "reconstruct_ms": recon[0],
                    "total_ms": total,
                }
                with open(out_path, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps(row, ensure_ascii=False) + "\n")


def main() -> None:
    root = Path(__file__).resolve().parents[1]
    out_dir = ensure_dir(root / "results/v12/diagnosis")
    out_path = out_dir / "groups.jsonl"
    if out_path.exists():
        out_path.unlink()

    # Old E0 test queries (block 512, full data).
    cfg = load_config(root / "configs/pilot.yaml")
    assets, _ = load_assets(cfg)
    model = load_or_fit_model(cfg, assets, load_queries(cfg))
    ids = ["continuous_n50_b1", "repeated_n10_b1", "repeated_n50_b1",
           "repeated_n100_b1", "scattered_n10_b1", "scattered_n50_b1",
           "scattered_n100_b1"]
    qs = [q for q in load_queries(cfg) if q["query_id"] in ids]
    for q in qs:
        diagnose_query(cfg, q, assets, model, out_path, source="e0_block512")

    # E3 block=512 subset (9 assets, 9 test queries).
    cfg3 = load_config(root / "configs/e3_bs512.yaml")
    assets3, _ = load_assets(cfg3)
    model3 = load_or_fit_model(cfg3, assets3, load_queries(cfg3))
    for q in [x for x in load_queries(cfg3) if x["split"] == "test"]:
        diagnose_query(cfg3, q, assets3, model3, out_path, source="e3_bs512")
    print("wrote", out_path)


if __name__ == "__main__":
    main()
