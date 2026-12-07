from __future__ import annotations

import numpy as np

from dggs_aa.core import Request
from dggs_aa.planner import CostModel, fit_cost_model, plan_group


def _asset(block=128, w=640, h=640):
    class A:
        asset_id = "a"
        block_width = block
        block_height = block
        width = w
        height = h
        itemsize = 4
    return A()


def _reqs(n=8):
    reqs = []
    for i in range(n):
        r = (i // 4) * 40
        c = (i % 4) * 40
        reqs.append(Request(i, "q", f"c{i}", "a", 1, (r, c, r + 50, c + 50)))
    return reqs


def test_plan_covers_every_request_once():
    a = _asset()
    reqs = _reqs()
    plan = plan_group(reqs, a, CostModel(), memory_budget_bytes=64 * 2**20)
    seen = sorted(i for u in plan.units for i in u.req_indices)
    assert seen == list(range(len(reqs)))
    assert len(set(seen)) == len(seen)


def test_plan_respects_memory_budget():
    a = _asset()
    reqs = _reqs(16)
    budget = 4 * 50 * 50 * 20  # small
    plan = plan_group(reqs, a, CostModel(), memory_budget_bytes=budget)
    for u in plan.units:
        if u.window is not None:
            area = (u.window[2] - u.window[0]) * (u.window[3] - u.window[1])
            assert area * a.itemsize * 2 <= budget or len(u.req_indices) == 1


def test_fit_cost_model_positive():
    rows = []
    for calls in (1, 2, 4, 8):
        for dec in (1000, 10000, 100000):
            rows.append({"read_calls": calls, "decoded_pixels": dec, "read_pixels": 5000, "output_pixels": 5000,
                         "exec_ms": 0.5 * calls + 0.0001 * dec + 0.00002 * 5000})
    m = fit_cost_model(rows)
    assert m.a > 0 and m.b > 0 and m.c >= 0
    assert m.rmse_ms is not None and m.rmse_ms < 0.5
