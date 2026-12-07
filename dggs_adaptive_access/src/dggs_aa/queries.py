"""Deterministic batch-query construction (Q1 continuous, Q2 clustered,
Q3 scattered, Q5 repeated) and query materialisation.

Queries are built from the frozen mapping table, so every method receives the
same cell ids, native windows and masks.  Batches are split into a small
calibration set (batch 0 of every scenario/size) and a test set.
"""
from __future__ import annotations

import random
from typing import Any

import h3
import numpy as np

from .core import Asset, Request, ensure_dir, sha256_json, write_json
from .grid import cell_mask


def _cells_near(cell: str, cellset: set[str], size: int, rng: random.Random) -> list[str]:
    """Compact set of cells around one seed."""
    chosen: list[str] = []
    seen: set[str] = set()
    radius = 1
    while len(chosen) < size and radius <= 30:
        ring = [c for c in h3.grid_disk(cell, radius) if c in cellset and c not in seen]
        ring.sort(key=lambda c: (h3.grid_distance(cell, c), c))
        for c in ring:
            if c not in seen:
                seen.add(c)
                chosen.append(c)
                if len(chosen) >= size:
                    break
        radius += 1
    return chosen


def _choose_cells(scenario: str, size: int, cellset: set[str], rng: random.Random) -> list[str]:
    pool = sorted(cellset)
    if len(pool) < size:
        # allow reuse-free sampling from whatever exists; caller records shortfall
        size = len(pool)
    if scenario == "continuous":
        seed = rng.choice(pool)
        cells = _cells_near(seed, cellset, size, rng)
        if len(cells) < size:
            rest = [c for c in pool if c not in set(cells)]
            cells += rng.sample(rest, min(size - len(cells), len(rest)))
        return cells[:size]
    if scenario == "clustered":
        ncent = rng.choice([2, 3, 4])
        centers = rng.sample(pool, ncent)
        cells: list[str] = []
        seen: set[str] = set()
        per = max(1, size // ncent + 1)
        for c in centers:
            for x in _cells_near(c, cellset, per, rng):
                if x not in seen:
                    seen.add(x)
                    cells.append(x)
        if len(cells) < size:
            rest = [c for c in pool if c not in seen]
            cells += rng.sample(rest, min(size - len(cells), len(rest)))
        return cells[:size]
    if scenario in ("scattered", "repeated"):
        return rng.sample(pool, size)
    raise ValueError(scenario)


def build_queries(cfg: dict[str, Any], assets: list[Asset], mapping: list[dict[str, Any]],
                  seed: int | None = None, split_name: str | None = None,
                  batches: int | None = None, query_prefix: str = "") -> list[dict[str, Any]]:
    by_id = {a.asset_id: a for a in assets}
    by_vy: dict[tuple[str, int], dict[str, list[dict[str, Any]]]] = {}
    for row in mapping:
        a = by_id[row["asset_id"]]
        by_vy.setdefault((a.variable, a.year), {}).setdefault(row["cell_id"], []).append(row)

    qcfg = cfg["query"]
    sizes = [int(s) for s in qcfg["sizes"]]
    batches = int(batches if batches is not None else qcfg.get("independent_batches", 3))
    scenarios = list(qcfg["scenarios"])
    calib_frac = float(qcfg.get("calibration_fraction", 0.2))
    rng = random.Random(int(seed if seed is not None else cfg.get("seed", 0) + 17))

    queries: list[dict[str, Any]] = []
    for scenario in scenarios:
        for size in sizes:
            for b in range(batches):
                keys = sorted(by_vy.keys())
                vy = keys[rng.randrange(len(keys))]
                cellmap = by_vy[vy]
                cells = _choose_cells(scenario, size, set(cellmap), rng)
                reqs = []
                for cell in cells:
                    row = rng.choice(sorted(cellmap[cell], key=lambda r: r["asset_id"]))
                    reqs.append(
                        {
                            "cell": cell,
                            "asset": row["asset_id"],
                            "band": 1,
                            "window": list(row["window"]),
                        }
                    )
                if scenario == "repeated" and reqs:
                    k = max(1, len(reqs) // 5)
                    for r in rng.sample(reqs, k):
                        reqs.append(dict(r))
                # stable request ids
                for i, r in enumerate(reqs):
                    r["req_id"] = i
                split = (split_name if split_name is not None
                         else ("calibration" if b < max(1, round(batches * calib_frac)) else "test"))
                qid = f"{query_prefix}{scenario}_n{size}_b{b}"
                queries.append(
                    {
                        "query_id": qid,
                        "scenario": scenario,
                        "size": size,
                        "batch": b,
                        "split": split,
                        "variable": vy[0],
                        "year": vy[1],
                        "cell_ids": sorted({r["cell"] for r in reqs}),
                        "requests": reqs,
                        "req_count": len(reqs),
                        "asset_count": len({r["asset"] for r in reqs}),
                    }
                )
    return queries


def annotate_query_blocks(queries: list[dict[str, Any]], assets: list[Asset]) -> None:
    from .blocks import blocks_of_windows

    by_id = {a.asset_id: a for a in assets}
    for q in queries:
        blocks = 0
        for aid in {r["asset"] for r in q["requests"]}:
            a = by_id[aid]
            ws = [tuple(r["window"]) for r in q["requests"] if r["asset"] == aid]
            blocks += len(blocks_of_windows(ws, a))
        q["unique_blocks"] = blocks
        q["geometry_hash"] = sha256_json(q["cell_ids"])[:16]


def save_queries(cfg: dict[str, Any], queries: list[dict[str, Any]]) -> None:
    import json
    out = ensure_dir(__import__("pathlib").Path(cfg["_root"]) / cfg["data"]["queries_dir"])
    write_json(out / "queries.json", {"queries": queries, "count": len(queries),
                                      "sha256": sha256_json(queries)})
    with open(out / "queries.jsonl", "w", encoding="utf-8") as fh:
        for q in queries:
            fh.write(json.dumps(q, ensure_ascii=False) + "\n")


def load_queries(cfg: dict[str, Any]) -> list[dict[str, Any]]:
    import json
    from pathlib import Path

    p = Path(cfg["_root"]) / cfg["data"]["queries_dir"] / "queries.json"
    with open(p, "r", encoding="utf-8") as fh:
        return json.load(fh)["queries"]


def materialize(query: dict[str, Any], assets: list[Asset]) -> tuple[list[Request], float]:
    """Attach exact cell masks; returns (requests, mask_ms)."""
    import time

    by_id = {a.asset_id: a for a in assets}
    t0 = time.perf_counter()
    reqs: list[Request] = []
    for r in query["requests"]:
        a = by_id[r["asset"]]
        w = tuple(r["window"])
        mask = cell_mask(r["cell"], a, w)
        valid = int(mask.sum())
        reqs.append(
            Request(
                req_id=int(r["req_id"]),
                query_id=query["query_id"],
                cell_id=r["cell"],
                asset_id=r["asset"],
                band=int(r.get("band", 1)),
                window=w,
                mask=mask,
                requested_valid_pixels=valid,
            )
        )
    return reqs, (time.perf_counter() - t0) * 1e3
