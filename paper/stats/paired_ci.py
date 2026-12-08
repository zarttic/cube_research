#!/usr/bin/env python3
"""Recompute paired effect sizes and bootstrap CIs from frozen v15 raw results.

Reads only archived raw JSONL under dggs_adaptive_access/results/v15/raw/.
Writes paired_ci.csv, PAIRED_CI.md and provenance.json next to this script.

Unit of analysis is the archived paired round (query x repeat or trial). Rounds
are technical replicates on one topology, so intervals describe the frozen
batch and are not population CIs. No new measurements are taken here.
"""
from __future__ import annotations

import csv
import hashlib
import json
import math
import platform
import statistics
import sys
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

SEED = 20261208
BOOT = 20000
HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]  # <repo>/paper/stats -> <repo>
RAW = ROOT / "dggs_adaptive_access" / "results" / "v15" / "raw"


def load_jsonl(path: Path):
    with path.open(encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                yield json.loads(line)


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def bootstrap_median_ci(values, rng):
    arr = np.asarray(values, dtype=float)
    idx = rng.integers(0, arr.size, size=(BOOT, arr.size))
    med = np.median(arr[idx], axis=1)
    lo, hi = np.percentile(med, [2.5, 97.5])
    return float(lo), float(hi)


def sign_test_p(values):
    """Two-sided exact binomial sign test against 0.5, ignoring ties."""
    pos = sum(1 for v in values if v > 1.0)
    neg = sum(1 for v in values if v < 1.0)
    n = pos + neg
    if n == 0:
        return 1.0, pos, neg
    k = max(pos, neg)
    tail = sum(math.comb(n, i) for i in range(k, n + 1)) / 2**n
    return min(1.0, 2 * tail), pos, neg


def summarize(rng, dataset, condition, metric, values, note=""):
    values = [float(v) for v in values]
    lo, hi = bootstrap_median_ci(values, rng)
    p, pos, neg = sign_test_p(values)
    return {
        "dataset": dataset,
        "condition": condition,
        "metric": metric,
        "n": len(values),
        "median": statistics.median(values),
        "ci_low": lo,
        "ci_high": hi,
        "sign_pos": pos,
        "sign_neg": neg,
        "sign_p": p,
        "min": min(values),
        "max": max(values),
        "note": note,
    }


def paired_ratios(records, key_fields, arms, metric):
    """records: list of dicts; returns {(condition tuple): ratio} for arm[1]/arm[0]."""
    table = defaultdict(dict)
    for row in records:
        key = tuple(row.get(f) for f in key_fields)
        table[key][row["arm"]] = row[metric]
    out = {}
    missing = 0
    for key, vals in table.items():
        if arms[0] in vals and arms[1] in vals:
            out[key] = vals[arms[1]] / vals[arms[0]]
        else:
            missing += 1
    return out, missing


def main():
    rng = np.random.default_rng(SEED)
    rows = []
    inputs = []

    def read(name):
        path = RAW / name
        inputs.append({"path": str(path.relative_to(ROOT)), "sha256": sha256(path)})
        return list(load_jsonl(path))

    # E20: layout tree vs asset tree, same output windows (D2 real catalog).
    e20 = read("location_shared_20261205T081031Z/D2.raw.jsonl")
    grid_of = {(r["query"], r["rep"]): r["grid"] for r in e20}
    ratios, _ = paired_ratios(
        e20, ["query", "rep"], ["layout_tree", "asset_tree"], "location_ms"
    )
    per_grid = defaultdict(list)
    for (query, rep), ratio in ratios.items():
        per_grid[grid_of[(query, rep)]].append(ratio)
    for grid, vals in sorted(per_grid.items()):
        rows.append(summarize(rng, "E20", f"D2/{grid}", "asset_tree_ms / layout_tree_ms", vals,
                              "round-level pairs (query x repeat)"))
    rows.append(summarize(rng, "E20", "D2/all", "asset_tree_ms / layout_tree_ms",
                          list(ratios.values()), "round-level pairs (query x repeat)"))
    # Query-level: median across the three rounds of each query.
    per_query = defaultdict(list)
    for (query, rep), ratio in ratios.items():
        per_query[query].append(ratio)
    qvals = defaultdict(list)
    for query, vals in per_query.items():
        qvals[grid_of[(query, 0)]].append(statistics.median(vals))
    for grid, vals in sorted(qvals.items()):
        rows.append(summarize(rng, "E20q", f"D2/{grid}", "asset_tree_ms / layout_tree_ms",
                              vals, "query-level medians (n queries)"))

    # E19: flat vs factorized plan at the deployed HTTP interface.
    e19 = read("formal_location_20261205T080640Z/raw.jsonl")
    table = defaultdict(dict)
    for r in e19:
        table[(r["case"], r["repeat"])][r["form"]] = r
    for metric in ("bytes", "http_ms"):
        by_size = defaultdict(list)
        for (case, rep), forms in table.items():
            if "flat" in forms and "factorized" in forms:
                by_size[case.split(":")[0]].append(forms["flat"][metric] / forms["factorized"][metric])
        for size, vals in sorted(by_size.items()):
            rows.append(summarize(rng, "E19", f"formal/{size}", f"flat_{metric} / factorized_{metric}",
                                  vals, "product x repeat pairs"))

    # E24: real D2 incremental build vs full rebuild.
    e24 = read("incremental_cube_build_20261207T073421Z/measurements/build.jsonl")
    for case in ("existing_layout", "new_layout"):
        sub = [r for r in e24 if r["case"] == case]
        table = defaultdict(dict)
        for r in sub:
            table[r["trial"]][r["arm"]] = r
        for metric, label in (("build_ms", "build"), ("plan_ms", "build+plan")):
            vals = []
            for trial, arms in table.items():
                if metric == "build_ms":
                    vals.append(arms["rebuild"]["build_ms"] / arms["incremental"]["build_ms"])
                else:
                    vals.append(
                        (arms["rebuild"]["build_ms"] + arms["rebuild"]["plan_ms"])
                        / (arms["incremental"]["build_ms"] + arms["incremental"]["plan_ms"])
                    )
            rows.append(summarize(rng, "E24", f"D2/{case}", f"rebuild_{label} / incremental_{label}",
                                  vals, "5 paired trials"))

    # E25: mock COG scale replica.
    e25 = read("mock_incremental_cube_build_20261207T074845Z/measurements/D0_L.build.jsonl")
    for case in ("annual_existing", "matched_existing", "matched_new"):
        sub = [r for r in e25 if r["case"] == case]
        table = defaultdict(dict)
        for r in sub:
            table[r["trial"]][r["arm"]] = r
        for metric, label in (("build_ms", "build"), ("plan_ms", "build+plan")):
            vals = []
            for trial, arms in table.items():
                if metric == "build_ms":
                    vals.append(arms["rebuild"]["build_ms"] / arms["incremental"]["build_ms"])
                else:
                    vals.append(
                        (arms["rebuild"]["build_ms"] + arms["rebuild"]["plan_ms"])
                        / (arms["incremental"]["build_ms"] + arms["incremental"]["plan_ms"])
                    )
            rows.append(summarize(rng, "E25", f"D0-L/{case}", f"rebuild_{label} / incremental_{label}",
                                  vals, "5 paired trials"))

    # E26: isolated three-node registration + first query vs rebuild.
    e26raw = read("formal_incremental_build_20261207T101041Z/measurements/raw.jsonl")
    e26 = [r for r in e26raw if r.get("kind") == "trial"]
    for case in ("existing_layout", "new_layout"):
        table = defaultdict(dict)
        for r in e26:
            if r["case"] == case:
                table[r["repeat"]][r["arm"]] = r["register_first_plan_ms"]
        vals = [arms["rebuild"] / arms["incremental"] for arms in table.values()]
        rows.append(summarize(rng, "E26", f"3-node/{case}",
                              "rebuild_register+first_plan / incremental_register+first_plan",
                              vals, "5 paired rounds, isolated topology"))

    # E31: batch window lookup vs on-demand derivation, and point lookup vs batch.
    e31 = [r for r in read("formal_window_batch_20261207T104022Z/measurements/raw.jsonl")
           if r.get("kind") == "trial"]
    for stage in ("baseline", "after_append"):
        sub = [r for r in e31 if r["stage"] == stage]
        table = defaultdict(dict)
        for r in sub:
            table[r["trial"]][r["mode"]] = r["wall_ms"]
        rows.append(summarize(rng, "E31", f"{stage}/batch_vs_on_demand",
                              "on_demand_ms / batch_ms",
                              [arms["on_demand"] / arms["batch"] for arms in table.values()],
                              "6 paired rounds"))
        rows.append(summarize(rng, "E31", f"{stage}/point_vs_batch",
                              "point_ms / batch_ms",
                              [arms["point"] / arms["batch"] for arms in table.values()],
                              "6 paired rounds"))

    # E32: exactextract matched first-compute, per node-load group.
    group_round = defaultdict(lambda: {"project": 0.0, "exact": 0.0, "assets": 0, "matched": True})
    for node in ("w13", "w14"):
        for r in read(f"exactextract_matched_e32_20261207T125029Z/measurements/{node}.jsonl"):
            if r.get("type") != "pair":
                continue
            key = (node, r["group"], r["round"])
            group_round[key]["project"] += r["project"]["ms"]
            group_round[key]["exact"] += r["exactextract"]["ms"]
            group_round[key]["assets"] += 1
            group_round[key]["matched"] &= bool(r.get("compare", {}).get("matched"))
    by_group = defaultdict(list)
    for (node, group, rnd), agg in group_round.items():
        by_group[f"{node}/{group}"].append(agg["project"] / agg["exact"])
    if not all(agg["matched"] for agg in group_round.values()):
        raise SystemExit("E32 correctness mismatch in archived pairs")
    for group, vals in sorted(by_group.items()):
        rows.append(summarize(rng, "E32", group, "project_ms / exactextract_ms",
                              vals, "8 paired rounds; per-round sum over 3-4 polygons"))
    all_e32 = [v for vals in by_group.values() for v in vals]
    rows.append(summarize(rng, "E32", "all-groups", "project_ms / exactextract_ms",
                          all_e32, "48 group-round ratios across 6 node-load groups"))

    # Write CSV.
    fields = ["dataset", "condition", "metric", "n", "median", "ci_low", "ci_high",
              "sign_pos", "sign_neg", "sign_p", "min", "max", "note"]
    csv_path = HERE / "paired_ci.csv"
    with csv_path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=fields)
        writer.writeheader()
        for r in rows:
            writer.writerow({k: (f"{r[k]:.4f}" if isinstance(r[k], float) else r[k]) for k in fields})

    # Write Markdown.
    md = [
        "# 配对效应量与自助置信区间（基于 v15 冻结原始结果）",
        "",
        "由 `paired_ci.py` 从归档 JSONL 重算；不新增测量。",
        "",
        "**口径**：比值 = 对照 / 目标（大于 1 表示目标更快/更小）。CI 为配对轮次中位数的",
        f"百分位自助区间（{BOOT} 次重采样，种子 {SEED}）。`sign_p` 为双侧精确符号检验，",
        "只检验方向一致性，不提供总体推断。轮次是同一拓扑上的技术重复，不是独立样本。",
        "",
        "| 实验 | 条件 | 指标 | n | 中位数 | 95% CI | 方向 (>/<) | 符号检验 p | 范围 |",
        "|---|---|---|---:|---:|---|---:|---:|---|",
    ]
    for r in rows:
        md.append(
            f"| {r['dataset']} | {r['condition']} | `{r['metric']}` | {r['n']} | "
            f"{r['median']:.3f} | {r['ci_low']:.3f}–{r['ci_high']:.3f} | "
            f"{r['sign_pos']}/{r['sign_neg']} | {r['sign_p']:.4f} | "
            f"{r['min']:.3f}–{r['max']:.3f} |"
        )
    md += [
        "",
        "## 解释边界",
        "",
        "- E20 的查询在 30 条独立空间输入上重复三轮；`E20` 行为轮级配对，`E20q` 行为每条查询先取三轮中位数后的查询级配对。",
        "- E19 每个形态含 4 个产品 × 5 轮；响应体比值与 HTTP 延迟比值不是同一量，不能互相换算。",
        "- E24/E25/E26 的配对轮次共享同一基态与目录，CI 只描述该批次的轮间波动。",
        "- E31 每状态 6 轮，每轮为 3 个产品的顺序请求之和；首次批查含建窗写入，重复轮不含。",
        "- E32 每轮为 3 或 4 个多边形的耗时之和；两节点共享部分影像与地理范围，重复轮不构成独立地域样本。",
        "",
    ]
    (HERE / "PAIRED_CI.md").write_text("\n".join(md), encoding="utf-8")

    provenance = {
        "generated_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "script_sha256": sha256(Path(__file__)),
        "python": sys.version.split()[0],
        "numpy": np.__version__,
        "platform": platform.platform(),
        "seed": SEED,
        "bootstrap_resamples": BOOT,
        "inputs": inputs,
        "outputs": {
            "paired_ci.csv": sha256(csv_path),
            "PAIRED_CI.md": sha256(HERE / "PAIRED_CI.md"),
        },
    }
    (HERE / "provenance.json").write_text(
        json.dumps(provenance, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(f"wrote {len(rows)} rows from {len(inputs)} inputs")


if __name__ == "__main__":
    main()
