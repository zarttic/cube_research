"""Baseline implementations sharing one reader, cache budget and output protocol.

Methods
-------
B0   full-scene read then crop
B10  independent open/read/close per request
B3   DGGS windows, reused dataset handles, default GDAL cache
B4   one global MBR per asset group
B11  fixed batch-MBR (sort by row/col, every k requests)
B5   fixed-area-ratio greedy merge (threshold calibrated on the calibration set)
B6   unique physical block read + reconstruction
Ours DGGS-AA: block-aware candidates + calibrated cost + memory cap
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

import numpy as np

from .blocks import blocks_area, blocks_of_windows, block_window, window_blocks
from .core import Asset, Request, WindowT, win_area, win_union
from .planner import (ClassModels, CostModel, Plan, Unit, _model_for, plan_group,
                      plan_group_v2, group_requests)
from .reader import ReadStats, Reader


@dataclass
class MethodOutput:
    arrays: dict[int, np.ndarray]
    stats: ReadStats
    total_ms: float
    plan: Plan | None = None
    extra: dict[str, Any] = field(default_factory=dict)


def _blocks_area_for(asset: Asset, windows: list[WindowT]) -> int:
    return blocks_area(blocks_of_windows(windows, asset), asset)


def _exec_window_plan(plan: Plan, requests: list[Request], reader: Reader, asset: Asset,
                      out: dict[int, np.ndarray], reconstruct_ms_box: list[float]) -> None:
    for unit in plan.units:
        arr = reader.read(asset, unit.window)
        t0 = time.perf_counter()
        for idx in unit.req_indices:
            req = requests[idx]
            r0 = req.window[0] - unit.window[0]
            c0 = req.window[1] - unit.window[1]
            h = req.window[2] - req.window[0]
            w = req.window[3] - req.window[1]
            out[req.req_id] = np.array(arr[r0:r0 + h, c0:c0 + w], copy=True)
        reconstruct_ms_box[0] += (time.perf_counter() - t0) * 1e3


def _exec_block_plan(plan: Plan, requests: list[Request], reader: Reader, asset: Asset,
                     out: dict[int, np.ndarray], reconstruct_ms_box: list[float]) -> None:
    cache: dict[tuple[int, int], np.ndarray] = {}
    for unit in plan.units:
        cache[unit.block] = reader.read(asset, unit.window)
    t0 = time.perf_counter()
    for req in requests:
        shape = (req.window[2] - req.window[0], req.window[3] - req.window[1])
        dst = np.zeros(shape, dtype=cache[next(iter(cache))].dtype if cache else np.int32)
        for b in window_blocks(req.window, asset.block_width, asset.block_height):
            arr = cache.get(b)
            if arr is None:
                continue
            bw = block_window(b, asset)
            r0 = max(req.window[0], bw[0])
            c0 = max(req.window[1], bw[1])
            r1 = min(req.window[2], bw[2])
            c1 = min(req.window[3], bw[3])
            if r1 <= r0 or c1 <= c0:
                continue
            dst[r0 - req.window[0]:r1 - req.window[0],
                c0 - req.window[1]:c1 - req.window[1]] = \
                arr[r0 - bw[0]:r1 - bw[0], c0 - bw[1]:c1 - bw[1]]
        out[req.req_id] = dst
    reconstruct_ms_box[0] += (time.perf_counter() - t0) * 1e3


def _grp_plans(requests: list[Request], assets: dict[str, Asset], strategy: str,
               model: CostModel | ClassModels, memory_budget: int, **kwargs) -> list[Plan]:
    plans = []
    for (aid, band), reqs in group_requests(requests).items():
        asset = assets[aid]
        cost = _model_for(model, 'independent')
        if strategy == "independent":
            windows = [r.window for r in reqs]
            calls, dec, o = len(windows), _blocks_area_for(asset, windows), sum(win_area(r.window) for r in reqs)
            units = [Unit(window=r.window, req_indices=[i]) for i, r in enumerate(reqs)]
            p = Plan("window", units, (calls, dec, o), cost.cost(calls, dec, o),
                     {"strategy": "independent", "asset_id": aid, "band": band})
        elif strategy == "mbr":
            cost = _model_for(model, 'merged')
            mb = reqs[0].window
            for r in reqs[1:]:
                mb = win_union(mb, r.window)
            calls, dec, o = 1, _blocks_area_for(asset, [mb]), sum(win_area(r.window) for r in reqs)
            read_px = win_area(mb)
            units = [Unit(window=mb, req_indices=list(range(len(reqs))))]
            p = Plan("window", units, (calls, dec, read_px), cost.cost(calls, dec, read_px),
                     {"strategy": "mbr", "asset_id": aid, "band": band})
        elif strategy == "batch_mbr":
            cost = _model_for(model, 'merged')
            k = int(kwargs.get("k", 8))
            order = sorted(range(len(reqs)), key=lambda i: (reqs[i].window[0], reqs[i].window[1], reqs[i].req_id))
            units = []
            for s in range(0, len(order), k):
                idxs = order[s:s + k]
                mb = reqs[idxs[0]].window
                for i in idxs[1:]:
                    mb = win_union(mb, reqs[i].window)
                units.append(Unit(window=mb, req_indices=idxs))
            calls = len(units)
            dec = _blocks_area_for(asset, [u.window for u in units])
            read_px = sum(win_area(u.window) for u in units)
            o = sum(win_area(r.window) for r in reqs)
            p = Plan("window", units, (calls, dec, read_px), cost.cost(calls, dec, read_px),
                     {"strategy": "batch-mbr", "asset_id": aid, "band": band, "k": k})
        elif strategy == "threshold":
            cost = _model_for(model, 'merged')
            ratio = float(kwargs.get("ratio", 1.25))
            units, merges = _threshold_units(reqs, asset, ratio, memory_budget)
            calls = len(units)
            dec = _blocks_area_for(asset, [u.window for u in units])
            read_px = sum(win_area(u.window) for u in units)
            o = sum(win_area(r.window) for r in reqs)
            p = Plan("window", units, (calls, dec, read_px), cost.cost(calls, dec, read_px),
                     {"strategy": "threshold-merge", "asset_id": aid, "band": band,
                      "ratio": ratio, "merges": merges})
        elif strategy == "block":
            cost = _model_for(model, 'block')
            blocks = sorted(blocks_of_windows([r.window for r in reqs], asset))
            units = [Unit(window=block_window(b, asset), req_indices=[], block=b) for b in blocks]
            calls, dec = len(blocks), blocks_area(blocks, asset)
            o = sum(win_area(r.window) for r in reqs)
            p = Plan("block", units, (calls, dec, dec), cost.cost(calls, dec, dec),
                     {"strategy": "block-dedup", "asset_id": aid, "band": band})
        elif strategy == "adaptive_v2":
            p = plan_group_v2(reqs, asset, model, memory_budget,
                              stage=str(kwargs.get("stage", "C")),
                              net_rtt_ms=float(kwargs.get("net_rtt_ms", 0.0)),
                              net_ms_per_byte=float(kwargs.get("net_ms_per_byte", 0.0)),
                              net_call_ms=float(kwargs.get("net_call_ms", 0.0)),
                              fast_path_n=int(kwargs.get("fast_path_n", 4)),
                              min_reuse=float(kwargs.get("min_reuse", 1.2)),
                              min_fill=float(kwargs.get("min_fill", 0.25)),
                              max_block_amp=float(kwargs.get("max_block_amp", 1.5)),
                              max_pixel_amp=float(kwargs.get("max_pixel_amp", 2.0)),
                              max_span_blocks=int(kwargs.get("max_span_blocks", 16)),
                              min_gain_ms=float(kwargs.get("min_gain_ms", 1.0)))
            p.notes["asset_id"] = aid
            p.notes["band"] = band
            p.notes["_requests"] = reqs
        elif strategy == "adaptive":
            cost = _model_for(model, 'merged')
            p = plan_group(reqs, asset, model, memory_budget, strategy="adaptive",
                           selection_margin_ms=float(kwargs.get("selection_margin_ms", 0.0)),
                           basic_only=bool(kwargs.get("basic_only", False)),
                           max_read_amplification=float(kwargs.get("max_read_amplification", 2.0)))
            p.notes["asset_id"] = aid
            p.notes["band"] = band
            # re-order req indices are per group; attach requests for execution
            p.notes["_requests"] = reqs
        else:
            raise ValueError(strategy)
        plans.append(p)
    return plans


def _threshold_units(reqs: list[Request], asset: Asset, ratio: float,
                     memory_budget: int) -> tuple[list[Unit], int]:
    """Fixed area-ratio merge over block-neighbour candidates (heap, scalable).

    The old O(n^3) all-pairs scan was unusable at n=1000.  Candidate pairs are
    restricted to requests sharing or touching a physical block (top 16 per
    window), which keeps the fixed-threshold baseline O(n log n)-ish while
    preserving its parameter and semantics.
    """
    import heapq
    from collections import Counter

    item = asset.itemsize
    active: dict[int, dict[str, Any]] = {}
    for i, r in enumerate(reqs):
        blocks = window_blocks(r.window, asset.block_width, asset.block_height)
        active[i] = {"win": r.window, "area": win_area(r.window), "reqs": [i],
                     "blocks": blocks, "ver": 0}
    next_id = len(reqs)
    cap = 16
    inv: dict[tuple[int, int], list[int]] = {}

    def _add(b, idx):
        lst = [x for x in inv.get(b, ()) if x in active and x != idx]
        lst.insert(0, idx)
        inv[b] = lst[:cap]

    for i, a in active.items():
        for b in a["blocks"]:
            _add(b, i)

    def _neighbours(blocks, self_id):
        c: Counter = Counter()
        for br, bc in blocks:
            for dr in (-1, 0, 1):
                for dc in (-1, 0, 1):
                    w = 2 if dr == 0 and dc == 0 else 1
                    for other in inv.get((br + dr, bc + dc), ()):
                        if other != self_id and other in active:
                            c[other] += w
        return c

    heap: list[tuple[float, int, int, int, int]] = []

    def _push(i, j):
        if i == j or i not in active or j not in active:
            return
        ai, aj = active[i], active[j]
        mw = win_union(ai["win"], aj["win"])
        ma = win_area(mw)
        if ma > ratio * (ai["area"] + aj["area"]):
            return
        if ma * item * 2 > memory_budget:
            return
        heapq.heappush(heap, (float(ma), i, j, ai["ver"], aj["ver"]))

    for i, a in active.items():
        for j, _ in _neighbours(a["blocks"], i).most_common(cap):
            _push(i, j)

    merges = 0
    while heap:
        ma, i, j, vi, vj = heapq.heappop(heap)
        if i not in active or j not in active:
            continue
        if active[i]["ver"] != vi or active[j]["ver"] != vj:
            continue
        ai, aj = active[i], active[j]
        mw = win_union(ai["win"], aj["win"])
        ma = win_area(mw)
        if ma > ratio * (ai["area"] + aj["area"]):
            continue
        if ma * item * 2 > memory_budget:
            continue
        nid = next_id
        next_id += 1
        mb = ai["blocks"] | aj["blocks"]
        active[nid] = {"win": mw, "area": ma,
                       "reqs": sorted(ai["reqs"] + aj["reqs"]),
                       "blocks": mb, "ver": 0}
        del active[i]
        del active[j]
        for b in mb:
            _add(b, nid)
        for other, _ in _neighbours(mb, nid).most_common(cap):
            _push(nid, other)
        merges += 1

    units = [Unit(window=a["win"], req_indices=sorted(a["reqs"])) for a in active.values()]
    return units, merges

def _near(a: WindowT, b: WindowT, asset: Asset) -> bool:
    r_gap = max(0, max(a[0], b[0]) - min(a[2], b[2]))
    c_gap = max(0, max(a[1], b[1]) - min(a[3], b[3]))
    return r_gap <= 1 and c_gap <= 1


def _exec_plans(plans: list[Plan], requests: list[Request], reader: Reader,
                assets: dict[str, Asset], out: dict[int, np.ndarray],
                reconstruct_ms_box: list[float]) -> None:
    req_by_id = {r.req_id: r for r in requests}
    for p in plans:
        aid = p.notes["asset_id"]
        asset = assets[aid]
        if p.kind == "block":
            reqs = [req_by_id[r.req_id] for r in requests if r.asset_id == aid and r.band == p.notes["band"]]
            _exec_block_plan(p, reqs, reader, asset, out, reconstruct_ms_box)
        else:
            reqs = p.notes.get("_requests")
            if reqs is None:
                reqs = [r for r in requests if r.asset_id == aid and r.band == p.notes["band"]]
            _exec_window_plan(p, reqs, reader, asset, out, reconstruct_ms_box)


def run_method(
    name: str,
    requests: list[Request],
    assets: dict[str, Asset],
    model: CostModel | ClassModels,
    cfg: dict[str, Any],
    strategy_kwargs: dict[str, Any] | None = None,
) -> MethodOutput:
    strategy_kwargs = strategy_kwargs or {}
    base = {"B3P": "B3", "OursP": "Ours", "OursA3": "Ours",
            "OursA5": "Ours", "OursA4": "Ours", "OursV2": "OursV2",
            "OursV2A": "OursV2", "OursV2B": "OursV2", "OursV2C": "OursV2",
            "OursV2NF": "OursV2NF", "OursV2NP": "OursV2NP",
            "OursV2RM": "OursV2RM", "OursV2R": "OursV2R"}.get(name, name)
    tuned = name in ("B3P", "OursP")
    cache_mib = 256 if tuned else int(cfg["execution"].get("gdal_cache_mib", 32))
    threads = 4 if tuned else int(cfg["execution"].get("threads", 1))
    budget = int(cfg["execution"].get("memory_budget_mib", 256)) * 1024 * 1024
    out: dict[int, np.ndarray] = {}
    recon = [0.0]
    t_all = time.perf_counter()

    reuse = base != "B10"
    if name == "OursA3":
        model = CostModel(a=1.0, b=1e-6, c=0.0, source="fixed-A3")
    with Reader(assets, cache_mib=cache_mib, threads=threads, reuse_datasets=reuse) as reader:
        t0 = time.perf_counter()
        plans: list[Plan] = []
        if base == "B0":
            for (aid, band), reqs in group_requests(requests).items():
                asset = assets[aid]
                full = (0, 0, asset.height, asset.width)
                blocks = blocks_of_windows([full], asset)
                full_area = asset.width * asset.height
                p = Plan("window", [Unit(window=full, req_indices=list(range(len(reqs))))],
                         (1, blocks_area(blocks, asset), full_area),
                         _model_for(model, 'block').cost(1, blocks_area(blocks, asset), full_area),
                         {"strategy": "full-scene", "asset_id": aid, "band": band, "_requests": reqs})
                plans.append(p)
            reader.stats.plan_ms = (time.perf_counter() - t0) * 1e3
            _exec_plans(plans, requests, reader, assets, out, recon)
        elif base == "B10":
            for req in requests:
                asset = assets[req.asset_id]
                out[req.req_id] = reader.read_fresh(asset, req.window, req.band)
            reader.stats.plan_ms = 0.0
        else:
            mapping = {
                "B3": ("independent", {}),
                "B4": ("mbr", {}),
                "B11": ("batch_mbr", {"k": strategy_kwargs.get("k", cfg["execution"].get("b11_k", 8))}),
                "B5": ("threshold", {"ratio": strategy_kwargs.get("ratio", cfg["execution"].get("b5_ratio", 1.25))}),
                "B6": ("block", {}),
                "Ours": ("adaptive", {"selection_margin_ms": cfg["execution"].get("ours_margin_ms", 1.0),
                                       "max_read_amplification": cfg["execution"].get("ours_max_read_amp", 2.0)}),
                "OursA4": ("adaptive", {"selection_margin_ms": cfg["execution"].get("ours_margin_ms", 1.0),
                                        "basic_only": True}),
                "OursV2": ("adaptive_v2", {"stage": "B"}),
                "OursV2A": ("adaptive_v2", {"stage": "A"}),
                "OursV2B": ("adaptive_v2", {"stage": "B"}),
                "OursV2C": ("adaptive_v2", {"stage": "C"}),
                "OursV2NF": ("adaptive_v2", {"stage": "C", "fast_path_n": 0}),
                "OursV2NP": ("adaptive_v2", {"stage": "C", "min_reuse": 0.0,
                                             "min_fill": 0.0}),
                "OursV2RM": ("adaptive_v2", {"stage": "B", "max_block_amp": 99.0,
                                             "max_pixel_amp": 99.0,
                                             "max_span_blocks": 9999}),
                "OursV2R": ("adaptive_v2", {"stage": "B", "max_block_amp": 99.0,
                                            "max_pixel_amp": 99.0,
                                            "max_span_blocks": 9999}),
            }
            if base not in mapping:
                raise ValueError(f"unknown method {name}")
            strategy, kw = mapping[base]
            plan_t0 = time.perf_counter()
            plans = _grp_plans(requests, assets, strategy, model, budget, **kw)
            reader.stats.plan_ms = (time.perf_counter() - plan_t0) * 1e3
            _exec_plans(plans, requests, reader, assets, out, recon)

        reader.stats.reconstruct_ms = recon[0]

    total_ms = (time.perf_counter() - t_all) * 1e3

    # block-level estimates
    required_blocks: dict[str, set] = {}
    planned_blocks: dict[str, set] = {}
    for aid, band in {(r.asset_id, r.band) for r in requests}:
        asset = assets[aid]
        reqs = [r for r in requests if r.asset_id == aid and r.band == band]
        required_blocks[aid] = blocks_of_windows([r.window for r in reqs], asset)
        planned_blocks.setdefault(aid, set())
    for p in plans:
        aid = p.notes["asset_id"]
        asset = assets[aid]
        for u in p.units:
            if u.window is not None:
                planned_blocks[aid] |= window_blocks(u.window, asset.block_width, asset.block_height)
    if not plans:  # B10: independent open/read/close, same required blocks
        planned_blocks = {k: set(v) for k, v in required_blocks.items()}
    extra = {
        "strategy": [p.notes.get("strategy") for p in plans],
        "chosen": [p.notes.get("chosen") for p in plans],
        "plan_features": [list(p.features) for p in plans],
        "plan_notes": [p.notes for p in plans],
        "predicted_ms": sum(p.predicted_ms for p in plans),
        "required_unique_blocks": sum(len(v) for v in required_blocks.values()),
        "planned_blocks": sum(len(v) for v in planned_blocks.values()),
        "required_block_pixels": sum(
            blocks_area(required_blocks[aid], assets[aid]) for aid in required_blocks
        ),
        "planned_block_pixels": sum(
            blocks_area(planned_blocks[aid], assets[aid]) for aid in planned_blocks
        ),
    }
    return MethodOutput(out, reader.stats, total_ms, plans[0] if plans else None, extra)


def output_hash(arrays: dict[int, np.ndarray], masks: dict[int, np.ndarray]) -> str:
    import hashlib

    h = hashlib.sha256()
    for rid in sorted(arrays):
        arr = np.ascontiguousarray(arrays[rid])
        h.update(str(rid).encode())
        h.update(str(arr.dtype).encode())
        h.update(str(arr.shape).encode())
        h.update(arr.tobytes())
        if rid in masks:
            m = np.ascontiguousarray(masks[rid].astype(np.uint8))
            h.update(str(m.shape).encode())
            h.update(m.tobytes())
    return h.hexdigest()
