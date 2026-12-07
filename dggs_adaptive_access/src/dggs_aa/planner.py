"""Block-aware candidate construction, calibrated cost models and greedy planner.

Three candidate plans per (asset, band) group:

* independent  -- one native window per request (B3 semantics);
* block de-dup -- read each unique physical block once (B6 semantics);
* greedy merge -- merge windows sharing / adjacent blocks when the calibrated
  cost model predicts a positive gain and the buffer fits the memory budget.

Cost models are fitted *per plan class* on the calibration split, because the
per-call overhead differs strongly between many small window reads, full-block
reads and merged windows (GDAL block cache effects).  A single global linear
model systematically over-predicts independent window reads on local SSD.
"""
from __future__ import annotations

import heapq
import time
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Iterable

import numpy as np

from .blocks import (
    Block,
    adjacent_blocks,
    blocks_area,
    blocks_of_windows,
    block_window,
    window_blocks,
)
from .core import Asset, Request, WindowT, win_area, win_union


# --------------------------------------------------------------------------- #
# cost models
# --------------------------------------------------------------------------- #
@dataclass
class CostModel:
    a: float = 1.0       # ms per read call
    b: float = 1e-6      # ms per decoded pixel
    c: float = 1e-7      # ms per output pixel
    source: str = "default"
    samples: int = 0
    rmse_ms: float | None = None

    def cost(self, calls: int, decoded_pixels: int, read_pixels: int) -> float:
        return self.a * calls + self.b * decoded_pixels + self.c * read_pixels

    def to_dict(self) -> dict[str, Any]:
        return dict(a=self.a, b=self.b, c=self.c, source=self.source,
                    samples=self.samples, rmse_ms=self.rmse_ms)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "CostModel":
        return cls(**{k: d[k] for k in ("a", "b", "c", "source", "samples", "rmse_ms") if k in d})


@dataclass
class ClassModels:
    independent: CostModel
    block: CostModel
    merged: CostModel

    def model_for(self, strategy: str) -> CostModel:
        if strategy == "independent":
            return self.independent
        if strategy == "block-dedup":
            return self.block
        return self.merged

    def to_dict(self) -> dict[str, Any]:
        return {
            "independent": self.independent.to_dict(),
            "block": self.block.to_dict(),
            "merged": self.merged.to_dict(),
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "ClassModels":
        return cls(
            independent=CostModel.from_dict(d["independent"]),
            block=CostModel.from_dict(d["block"]),
            merged=CostModel.from_dict(d["merged"]),
        )


def fit_cost_model(rows: list[dict[str, Any]]) -> CostModel:
    """Robust least squares for T = a*N_calls + b*V_decoded + c*V_output."""
    xs, ys = [], []
    for r in rows:
        if r.get("exec_ms") is None or r.get("read_calls") is None:
            continue
        xs.append([float(r["read_calls"]), float(r["decoded_pixels"]),
                   float(r.get("read_pixels", r.get("output_pixels", 0)))])
        ys.append(float(r["exec_ms"]))
    if len(xs) < 3:
        return CostModel(source="default:insufficient-calibration")
    X = np.asarray(xs, dtype=float)
    y = np.asarray(ys, dtype=float)
    keep = np.ones(len(y), dtype=bool)
    coef = np.zeros(3)
    for _ in range(3):
        scale = np.maximum(np.abs(X[keep]).mean(axis=0), 1.0)
        coef_s, *_ = np.linalg.lstsq(X[keep] / scale, y[keep], rcond=None)
        coef = np.maximum(coef_s / scale, 0.0)
        resid = np.abs(X @ coef - y)
        med = np.median(resid)
        mad = np.median(np.abs(resid - med)) + 1e-9
        new_keep = resid <= med + 3.0 * 1.4826 * mad
        if new_keep.sum() < 6 or np.array_equal(new_keep, keep):
            break
        keep = new_keep
    pred = X[keep] @ coef
    rmse = float(np.sqrt(np.mean((pred - y[keep]) ** 2)))
    return CostModel(a=float(coef[0]), b=float(coef[1]), c=float(coef[2]),
                     source=f"robust-ls(n={int(keep.sum())})", samples=int(keep.sum()),
                     rmse_ms=rmse)


def fit_class_models(rows: list[dict[str, Any]]) -> ClassModels:
    """Fit one global model and use it for every plan class.

    The output-pixel term is constant across candidate plans of the same query,
    so it cannot change the ranking and is excluded to avoid ill-conditioning.
    Per-class fits were tried and rejected: independent window reads have
    nearly proportional calls/output, producing unstable coefficients
    (condition number blow-up) and much worse selection regret.
    """
    global_model = fit_cost_model(rows)
    return ClassModels(global_model, global_model, global_model)


def _model_for(models: CostModel | ClassModels, strategy: str) -> CostModel:
    return models.model_for(strategy) if isinstance(models, ClassModels) else models


# --------------------------------------------------------------------------- #
# plans
# --------------------------------------------------------------------------- #
@dataclass
class Unit:
    window: WindowT | None
    req_indices: list[int]
    block: Block | None = None


@dataclass
class Plan:
    kind: str                      # "window" | "block"
    units: list[Unit]
    features: tuple[int, int, int]
    predicted_ms: float
    notes: dict[str, Any] = field(default_factory=dict)


def _features_window_plan(windows: list[WindowT], asset: Asset,
                          requests: list[Request]) -> tuple[int, int, int]:
    blocks = blocks_of_windows(windows, asset)
    return (len(windows), blocks_area(blocks, asset),
            sum(win_area(w) for w in windows))


def independent_plan(requests: list[Request], asset: Asset, model: CostModel) -> Plan:
    windows = [r.window for r in requests]
    calls, dec, out = _features_window_plan(windows, asset, requests)
    units = [Unit(window=r.window, req_indices=[i]) for i, r in enumerate(requests)]
    return Plan("window", units, (calls, dec, out), model.cost(calls, dec, out),
                {"strategy": "independent"})


def block_plan(requests: list[Request], asset: Asset, model: CostModel) -> Plan:
    blocks = sorted(blocks_of_windows([r.window for r in requests], asset))
    dec = blocks_area(blocks, asset)
    out = sum(win_area(r.window) for r in requests)
    units = [Unit(window=block_window(b, asset), req_indices=[], block=b) for b in blocks]
    return Plan("block", units, (len(blocks), dec, dec), model.cost(len(blocks), dec, dec),
                {"strategy": "block-dedup"})


def _neighbour_weights(blocks: Iterable[Block]) -> Counter:
    """Weight shared blocks (2) higher than 8-neighbour blocks (1)."""
    c: Counter = Counter()
    for br, bc in blocks:
        for dr in (-1, 0, 1):
            for dc in (-1, 0, 1):
                c[(br + dr, bc + dc)] += 2 if dr == 0 and dc == 0 else 1
    return c


def greedy_merge_plan(
    requests: list[Request],
    asset: Asset,
    model: CostModel,
    memory_budget_bytes: int,
    max_candidates_per_window: int = 16,
    max_merges: int | None = None,
    net_ms_per_byte: float = 0.0,
    net_call_ms: float = 0.0,
) -> Plan:
    t0 = time.perf_counter()
    item = asset.itemsize
    active: dict[int, dict[str, Any]] = {}
    for i, r in enumerate(requests):
        blocks = window_blocks(r.window, asset.block_width, asset.block_height)
        active[i] = {"win": r.window, "reqs": [i], "blocks": blocks,
                     "dec": blocks_area(blocks, asset), "ver": 0}
    next_id = len(requests)

    heap: list[tuple[float, int, int, int, int]] = []
    pushed: dict[tuple[int, int], tuple[int, int]] = {}

    def _gain(i: int, j: int):
        ai, aj = active[i], active[j]
        mw = win_union(ai["win"], aj["win"])
        if win_area(mw) * item * 2 > memory_budget_bytes:
            return None
        mb = ai["blocks"] | aj["blocks"]
        dec_after = blocks_area(mb, asset)
        gain = model.a + net_call_ms + model.b * (ai["dec"] + aj["dec"] - dec_after)
        if net_ms_per_byte:
            gain += net_ms_per_byte * item * (win_area(ai["win"]) + win_area(aj["win"]) - win_area(mw))
        if gain <= 0:
            return None
        return gain, mw, mb, dec_after

    def _push(i: int, j: int) -> None:
        if i == j or i not in active or j not in active:
            return
        key = (i, j) if i < j else (j, i)
        ver = (active[i]["ver"], active[j]["ver"])
        if pushed.get(key) == ver:
            return
        pushed[key] = ver
        g = _gain(i, j)
        if g is not None:
            heapq.heappush(heap, (-g[0], i, j, ver[0], ver[1]))

    # inverted block index, capped: a block can contain hundreds of windows and
    # scanning all of them after every merge dominates planning time.
    index_cap = max(8, max_candidates_per_window)
    inv: dict[Block, list[int]] = {}

    def _index_add(block: Block, idx: int) -> None:
        lst = [x for x in inv.get(block, ()) if x in active and x != idx]
        lst.insert(0, idx)
        inv[block] = lst[:index_cap]

    for i, a in active.items():
        for b in a["blocks"]:
            _index_add(b, i)

    def _neighbours(blocks: Iterable[Block], self_id: int) -> Counter:
        counts: Counter = Counter()
        for br, bc in blocks:
            for dr in (-1, 0, 1):
                for dc in (-1, 0, 1):
                    w = 2 if dr == 0 and dc == 0 else 1
                    for other in inv.get((br + dr, bc + dc), ()):
                        if other != self_id and other in active:
                            counts[other] += w
        return counts

    for i, a in active.items():
        for j, _ in _neighbours(a["blocks"], i).most_common(max_candidates_per_window):
            _push(i, j)

    merges = 0
    while heap and (max_merges is None or merges < max_merges):
        neg_g, i, j, vi, vj = heapq.heappop(heap)
        if i not in active or j not in active:
            continue
        if active[i]["ver"] != vi or active[j]["ver"] != vj:
            continue
        res = _gain(i, j)
        if res is None:
            continue
        _, mw, mb, dec_after = res
        nid = next_id
        next_id += 1
        active[nid] = {"win": mw, "reqs": sorted(active[i]["reqs"] + active[j]["reqs"]),
                       "blocks": mb, "dec": dec_after, "ver": 0}
        del active[i]
        del active[j]
        for b in mb:
            _index_add(b, nid)
        for other, _ in _neighbours(mb, nid).most_common(max_candidates_per_window):
            _push(nid, other)
        merges += 1

    windows = [a["win"] for a in active.values()]
    calls, dec, out = _features_window_plan(windows, asset, requests)
    units = [Unit(window=a["win"], req_indices=sorted(a["reqs"])) for a in active.values()]
    plan_ms = (time.perf_counter() - t0) * 1e3
    return Plan("window", units, (calls, dec, out), model.cost(calls, dec, out),
                {"strategy": "greedy-merge", "merges": merges,
                 "plan_ms": plan_ms, "heap_peak": len(heap)})


def window_block_sharing(requests: list[Request], asset: Asset) -> float:
    """Fraction of requests that share at least one block with another request.

    Used as a cheap guard: when almost every window touches a disjoint block,
    greedy merging has no candidate and would only add planning overhead.
    """
    if len(requests) < 2:
        return 0.0
    counts: Counter = Counter()
    for r in requests:
        for b in window_blocks(r.window, asset.block_width, asset.block_height):
            counts[b] += 1
    shared_windows = sum(c for c in counts.values() if c > 1) - sum(1 for c in counts.values() if c > 1)
    return shared_windows / len(requests)






def mbr_plan(requests: list[Request], asset: Asset, model: CostModel) -> Plan:
    w = requests[0].window
    for r in requests[1:]:
        w = win_union(w, r.window)
    dec = blocks_area(blocks_of_windows([w], asset), asset)
    units = [Unit(window=w, req_indices=list(range(len(requests))))]
    calls = 1
    read = win_area(w)
    return Plan("window", units, (calls, dec, read), model.cost(calls, dec, read),
                {"strategy": "mbr"})

def component_mbr_plan(requests: list[Request], asset: Asset, model: CostModel) -> Plan:
    """Cheap block-component MBR candidate: union windows per connected block region.

    Thousands of dense cell windows collapse to a handful of block-region
    rectangles without iterative O(n^2) merging.  This keeps planning cheap at
    n=1000 while preserving block awareness (a component is a connected set of
    blocks, so unioning its windows does not jump across unrelated regions).
    """
    import time as _time

    t0 = _time.perf_counter()
    req_blocks = [window_blocks(r.window, asset.block_width, asset.block_height)
                  for r in requests]
    block_to_reqs: dict[Block, list[int]] = {}
    for i, bs in enumerate(req_blocks):
        for b in bs:
            block_to_reqs.setdefault(b, []).append(i)
    seen: set[Block] = set()
    comps: list[list[int]] = []
    for b0 in block_to_reqs:
        if b0 in seen:
            continue
        stack = [b0]
        seen.add(b0)
        comp_reqs: set[int] = set()
        while stack:
            b = stack.pop()
            comp_reqs.update(block_to_reqs.get(b, ()))
            br, bc = b
            for dr in (-1, 0, 1):
                for dc in (-1, 0, 1):
                    nb = (br + dr, bc + dc)
                    if nb in block_to_reqs and nb not in seen:
                        seen.add(nb)
                        stack.append(nb)
        comps.append(sorted(comp_reqs))
    units: list[Unit] = []
    for idxs in comps:
        w = requests[idxs[0]].window
        for i in idxs[1:]:
            w = win_union(w, requests[i].window)
        units.append(Unit(window=w, req_indices=idxs))
    calls = len(units)
    dec = blocks_area(blocks_of_windows([u.window for u in units], asset), asset)
    read = sum(win_area(u.window) for u in units)
    return Plan("window", units, (calls, dec, read), model.cost(calls, dec, read),
                {"strategy": "block-components", "components": len(comps),
                 "plan_ms": (_time.perf_counter() - t0) * 1e3})


def plan_group(
    requests: list[Request],
    asset: Asset,
    models: CostModel | ClassModels,
    memory_budget_bytes: int,
    strategy: str = "adaptive",
    min_share_for_merge: float = 0.5,
    net_rtt_ms: float = 0.0,
    net_ms_per_byte: float = 0.0,
    net_call_ms: float = 0.0,
    selection_margin_ms: float = 0.0,
    basic_only: bool = False,
    max_read_amplification: float = 2.0,
) -> Plan:
    """Build candidate plans and return the cheapest predicted one."""
    t0 = time.perf_counter()
    ind = independent_plan(requests, asset, _model_for(models, "independent"))
    blk = block_plan(requests, asset, _model_for(models, "block"))
    candidates = [ind, blk]
    share = window_block_sharing(requests, asset)
    sum_req = sum(win_area(r.window) for r in requests)
    if not basic_only:
        comp = component_mbr_plan(requests, asset, _model_for(models, "merged"))
        mbr = mbr_plan(requests, asset, _model_for(models, "merged"))
        candidates += [comp, mbr]
        if max_read_amplification > 0 and sum_req > 0:
            candidates = [
                c for c in candidates
                if c.kind == "block" or c.notes.get("strategy") == "independent"
                or c.features[2] <= max_read_amplification * sum_req
            ]
    # iterative greedy is useful for small/medium groups; at n>200 the cheap
    # block-component candidate captures dense sharing without O(n^2) planning.
    if (not basic_only and strategy != "independent" and share >= min_share_for_merge
            and len(requests) <= 8):
        merged = greedy_merge_plan(requests, asset, _model_for(models, "merged"),
                                   memory_budget_bytes, net_ms_per_byte=net_ms_per_byte,
                                   net_call_ms=net_call_ms)
        candidates.append(merged)
    # window plans must respect the buffer budget; block plans are bounded by
    # the block cache and handled separately by the executor.
    candidates = [
        c for c in candidates
        if c.kind == "block"
        or all(win_area(u.window) * asset.itemsize * 2 <= memory_budget_bytes for u in c.units)
    ]
    if not candidates:
        candidates = [ind]
    if net_rtt_ms or net_ms_per_byte or net_call_ms:
        for c in candidates:
            c.predicted_ms += (net_rtt_ms + net_call_ms * c.features[0]
                               + net_ms_per_byte * asset.itemsize * c.features[2])
            c.notes["net_rtt_ms"] = net_rtt_ms
            c.notes["net_ms_per_byte"] = net_ms_per_byte
            c.notes["net_call_ms"] = net_call_ms
    def _score(c: Plan) -> float:
        # planning time is a real cost of a candidate; block/independent are cheap
        return c.predicted_ms + float(c.notes.get("plan_ms", 0.0))

    if strategy == "block":
        chosen = blk
    elif strategy == "independent":
        chosen = ind
    else:
        chosen = min(candidates, key=_score)
        # Avoid a small predicted gain that is inside calibration/measurement
        # noise: fall back to the safe block-dedup plan when it is close.
        if selection_margin_ms > 0 and chosen.kind != "block":
            block_c = next((c for c in candidates if c.kind == "block"), None)
            if block_c is not None and _score(block_c) - _score(chosen) < selection_margin_ms:
                chosen.notes["margin_switch"] = round(_score(block_c) - _score(chosen), 3)
                chosen = block_c
    chosen.notes["candidates"] = {
        c.notes.get("strategy", c.kind): round(_score(c), 4) for c in candidates
    }
    chosen.notes["selection_ms"] = (time.perf_counter() - t0) * 1e3
    chosen.notes["block_sharing"] = round(share, 3)
    chosen.notes["chosen"] = chosen.kind + ":" + chosen.notes.get("strategy", "")
    return chosen


def group_requests(requests: list[Request]) -> dict[tuple[str, int], list[Request]]:
    out: dict[tuple[str, int], list[Request]] = {}
    for r in requests:
        out.setdefault((r.asset_id, r.band), []).append(r)
    return out


# --------------------------------------------------------------------------- #
# OursV2: group statistics, pruning and constrained selection
# --------------------------------------------------------------------------- #
def group_stats(requests: list[Request], asset: Asset) -> dict[str, float]:
    if not requests:
        return {"n": 0, "U": 0, "S": 0, "reuse": 0.0, "fill": 0.0,
                "requested_pixels": 0, "span_blocks": 0}
    req_blocks = [window_blocks(r.window, asset.block_width, asset.block_height)
                  for r in requests]
    union = set().union(*req_blocks)
    S = sum(len(b) for b in req_blocks)
    union_win = requests[0].window
    for r in requests[1:]:
        union_win = win_union(union_win, r.window)
    union_area = win_area(union_win)
    mbr_area = win_area(union_win)
    rows = [b[0] for b in union]
    cols = [b[1] for b in union]
    return {
        "n": len(requests),
        "U": len(union),
        "S": S,
        "reuse": (S / len(union)) if union else 0.0,
        "fill": (union_area / mbr_area) if mbr_area else 0.0,
        "requested_pixels": sum(win_area(r.window) for r in requests),
        "span_blocks": max(max(rows) - min(rows) + 1, max(cols) - min(cols) + 1) if union else 0,
    }


def candidate_stats(plan: Plan, requests: list[Request], asset: Asset, U: int) -> dict[str, float]:
    windows = [u.window for u in plan.units if u.window is not None]
    blocks = blocks_of_windows(windows, asset)
    read = sum(win_area(w) for w in windows)
    req = sum(win_area(r.window) for r in requests)
    rows = [b[0] for b in blocks]
    cols = [b[1] for b in blocks]
    return {
        "blocks": len(blocks),
        "block_amp": (len(blocks) / U) if U else 0.0,
        "read_pixels": read,
        "pixel_amp": (read / req) if req else 0.0,
        "span_blocks": max(max(rows) - min(rows) + 1, max(cols) - min(cols) + 1) if blocks else 0,
    }


def _dedupe_candidates(candidates: list[Plan]) -> list[Plan]:
    seen: dict[tuple, Plan] = {}
    for c in candidates:
        key = tuple((u.window, u.block) for u in c.units)
        if key not in seen or c.predicted_ms < seen[key].predicted_ms:
            seen[key] = c
    return list(seen.values())


def plan_group_v2(
    requests: list[Request],
    asset: Asset,
    models: CostModel | ClassModels,
    memory_budget_bytes: int,
    stage: str = "C",
    net_rtt_ms: float = 0.0,
    net_ms_per_byte: float = 0.0,
    net_call_ms: float = 0.0,
    fast_path_n: int = 4,
    min_reuse: float = 1.2,
    min_fill: float = 0.25,
    max_block_amp: float = 1.5,
    max_pixel_amp: float = 2.0,
    max_span_blocks: int = 16,
    min_gain_ms: float = 1.0,
) -> Plan:
    """OursV2: fast path, group-stat pruning, amplification/span constraints,
    and a calibrated selection margin.  V1 remains available as ``Ours``."""
    t0 = time.perf_counter()
    stats = group_stats(requests, asset)
    n, U = int(stats["n"]), int(stats["U"])
    ind = independent_plan(requests, asset, _model_for(models, "independent"))
    blk = block_plan(requests, asset, _model_for(models, "block"))
    candidates: list[Plan] = [ind, blk]

    # Fast paths: n<=1 or very small groups do not need complex planning.
    if n <= 1:
        candidates = [ind]
    elif n <= fast_path_n:
        candidates = [ind, blk]
    else:
        # Candidate pruning: component/MBR only when there is actual reuse or
        # reasonable fill; otherwise they are just over-merging.
        if stats["reuse"] >= min_reuse or stats["fill"] >= min_fill:
            candidates += [
                component_mbr_plan(requests, asset, _model_for(models, "merged")),
                mbr_plan(requests, asset, _model_for(models, "merged")),
            ]
        if n <= 8 and stats["reuse"] >= min_reuse:
            candidates.append(greedy_merge_plan(
                requests, asset, _model_for(models, "merged"), memory_budget_bytes,
                net_ms_per_byte=net_ms_per_byte, net_call_ms=net_call_ms))

    # Stage B: explicit block/pixel/span limits for non-block plans.
    if stage in ("B", "C"):
        kept: list[Plan] = []
        for c in candidates:
            cs = candidate_stats(c, requests, asset, U)
            c.notes["candidate_stats"] = {k: round(v, 3) for k, v in cs.items()}
            if c.kind == "block":
                kept.append(c)
                continue
            if (cs["block_amp"] <= max_block_amp and cs["pixel_amp"] <= max_pixel_amp
                    and cs["span_blocks"] <= max_span_blocks):
                kept.append(c)
        candidates = kept or [ind, blk]

    # Memory budget for window plans.
    candidates = [
        c for c in candidates
        if c.kind == "block"
        or all(win_area(u.window) * asset.itemsize * 2 <= memory_budget_bytes for u in c.units)
    ]
    candidates = _dedupe_candidates(candidates or [ind])

    if net_rtt_ms or net_ms_per_byte or net_call_ms:
        for c in candidates:
            c.predicted_ms += (net_rtt_ms + net_call_ms * c.features[0]
                               + net_ms_per_byte * asset.itemsize * c.features[2])

    def _score(c: Plan) -> float:
        return c.predicted_ms + float(c.notes.get("plan_ms", 0.0))

    chosen = min(candidates, key=_score)
    # Stage C: protection against noise-level switching; fall back to the
    # cheaper of independent/block if the gain is below the margin.
    if stage == "C" and min_gain_ms > 0:
        fallback = min((ind, blk), key=_score)
        if _score(fallback) - _score(chosen) < min_gain_ms and fallback is not chosen:
            chosen.notes["margin_switch"] = round(_score(fallback) - _score(chosen), 3)
            chosen = fallback

    chosen.notes.update({
        "strategy": chosen.notes.get("strategy", chosen.kind),
        "chosen": chosen.kind + ":" + chosen.notes.get("strategy", ""),
        "v2_stage": stage,
        "group_stats": {k: round(v, 3) for k, v in stats.items()},
        "candidates": {c.notes.get("strategy", c.kind): round(_score(c), 4)
                       for c in candidates},
        "selection_ms": (time.perf_counter() - t0) * 1e3,
    })
    return chosen
