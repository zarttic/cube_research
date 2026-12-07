"""Aggregate measurements into the pilot report (no cherry-picking).

Inputs: results/raw/measurements_*.csv (one per run/shard).
Outputs: results/summaries/summary.csv, pilot_results.parquet, pilot_correctness.json,
reports/pilot.md, reports/pilot_decision.md.
"""
from __future__ import annotations

import glob
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from .core import ensure_dir, write_json


def load_measurements(cfg: dict[str, Any]) -> pd.DataFrame:
    root = Path(cfg["_root"])
    files = sorted(glob.glob(str(root / cfg["output"]["root"] / "raw" / "measurements_*.csv")))
    if not files:
        raise FileNotFoundError("no measurements_*.csv found; run benchmark first")
    frames = []
    for f in files:
        df = pd.read_csv(f)
        df["source_file"] = Path(f).name
        frames.append(df)
    return pd.concat(frames, ignore_index=True)


def _bootstrap_median_ci(values: np.ndarray, n: int = 2000, seed: int = 1) -> tuple[float, float]:
    if len(values) == 0:
        return (float("nan"), float("nan"))
    rng = np.random.default_rng(seed)
    meds = []
    for _ in range(n):
        meds.append(np.median(rng.choice(values, size=len(values), replace=True)))
    return (float(np.percentile(meds, 2.5)), float(np.percentile(meds, 97.5)))


def summarize(cfg: dict[str, Any]) -> dict[str, Any]:
    root = Path(cfg["_root"])
    df = load_measurements(cfg)
    out_dir = ensure_dir(root / cfg["output"]["root"] / "summaries")
    rep_dir = ensure_dir(root / "reports")
    if "size" not in df.columns:
        df["size"] = df["query_id"].str.extract(r"_n(\d+)_")[0].astype(int)
    df.to_parquet(out_dir / "pilot_results.parquet", index=False)

    ok = df[df["correctness_pass"] == True].copy()  # noqa: E712
    methods = list(cfg["execution"]["methods"])
    # per-query paired median over repeats
    per_query = (
        ok.groupby(["query_id", "scenario", "size", "method"], dropna=False)["total_ms"]
        .median()
        .reset_index()
    )
    pivot = per_query.pivot_table(index=["query_id", "scenario", "size"], columns="method",
                                  values="total_ms")
    for m in methods:
        if m != "B3" and "B3" in pivot and m in pivot:
            pivot[f"speedup_{m}_vs_B3"] = pivot["B3"] / pivot[m]

    rows = []
    for m in methods:
        if m not in per_query["method"].unique():
            continue
        sub = per_query[per_query["method"] == m]
        for (scenario, size), g in sub.groupby(["scenario", "size"]):
            vals = g["total_ms"].to_numpy()
            row = {
                "method": m, "scenario": scenario, "size": int(size), "batches": len(g),
                "total_ms_median": float(np.median(vals)),
                "total_ms_p95": float(np.percentile(vals, 95)),
            }
            if m != "B3":
                sp = pivot.loc[[i for i in pivot.index if i[1] == scenario and i[2] == size],
                               f"speedup_{m}_vs_B3"].dropna().to_numpy()
                if len(sp):
                    lo, hi = _bootstrap_median_ci(sp)
                    row.update({"speedup_median": float(np.median(sp)),
                                "speedup_ci_lo": lo, "speedup_ci_hi": hi,
                                "n_queries": int(len(sp))})
            rows.append(row)
    summary = pd.DataFrame(rows).sort_values(["scenario", "size", "method"])
    summary.to_csv(out_dir / "summary.csv", index=False)

    # method-level resource summary
    res = (
        ok.groupby("method")
        .agg(
            runs=("total_ms", "size"),
            total_ms_median=("total_ms", "median"),
            read_ms_median=("read_ms", "median"),
            plan_ms_median=("plan_ms", "median"),
            calls_median=("logical_read_calls", "median"),
            planned_blocks_median=("planned_blocks", "median"),
            decoded_gib_median=("estimated_decode_bytes", lambda s: float(np.median(s)) / 2**30),
        )
        .reset_index()
    )
    res.to_csv(out_dir / "resource_summary.csv", index=False)

    plan_stats = _plan_stats(ok, per_query)
    correctness = {
        "total_runs": int(len(df)),
        "correct_runs": int(len(ok)),
        "incorrect_runs": int((df["correctness_pass"] == False).sum()),  # noqa: E712
        "errors": int((df["status"] == "error").sum()),
        "by_method": {
            str(m): {
                "runs": int(len(g)),
                "correct": int((g["correctness_pass"] == True).sum()),  # noqa: E712
                "status_error": int((g["status"] == "error").sum()),
            }
            for m, g in df.groupby("method")
        },
    }
    write_json(rep_dir / "pilot_correctness.json", correctness)

    md = _render_report(cfg, df, ok, summary, res, correctness, plan_stats)
    (rep_dir / "pilot.md").write_text(md, encoding="utf-8")
    decision = _decision_text(summary, correctness)
    (rep_dir / "pilot_decision.md").write_text(decision, encoding="utf-8")
    return {"summary": summary, "correctness": correctness}


def _plan_stats(ok, per_query) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if ok.empty:
        return out
    piv = per_query.pivot_table(index=["query_id", "scenario", "size"],
                                columns="method", values="total_ms")
    methods = [c for c in piv.columns if c != "Ours"]
    if "Ours" in piv.columns and methods:
        best = piv[methods].min(axis=1)
        regret = (piv["Ours"] / best - 1) * 100
        out["Ours 计划选择 regret 中位 %"] = round(float(regret.median()), 2)
        out["Ours 计划选择 regret P95 %"] = round(float(regret.quantile(0.95)), 2)
    if "predicted_ms" in ok.columns:
        d = ok.dropna(subset=["predicted_ms"]).copy()
        d["actual_exec"] = d["total_ms"] - d["plan_ms"]
        d = d[d["actual_exec"] > 0]
        if len(d):
            rel = (d["predicted_ms"] - d["actual_exec"]).abs() / d["actual_exec"]
            out["预测相对误差中位 %"] = round(float(rel.median()) * 100, 1)
            out["预测 MAE ms"] = round(float((d["predicted_ms"] - d["actual_exec"]).abs().mean()), 1)
            out["预测样本数"] = int(len(d))
    return out


def _fmt(x: float, nd: int = 1) -> str:
    if x is None or (isinstance(x, float) and (np.isnan(x))):
        return "NA"
    return f"{x:.{nd}f}"


def _render_report(cfg, df, ok, summary, res, correctness, plan_stats) -> str:
    lines = []
    lines.append("# E0 预实验报告（自动生成）\n")
    lines.append(f"- 配置：`{cfg.get('_config_path')}`")
    lines.append(f"- 主机：{sorted(df['run_id'].unique())[:3]} …")
    lines.append(f"- 运行记录数：{correctness['total_runs']}，正确 {correctness['correct_runs']}，"
                 f"错误 {correctness['errors']}\n")
    lines.append("## 1. 正确性\n")
    lines.append("| 方法 | 运行 | 正确 | 异常 |")
    lines.append("|---|---:|---:|---:|")
    for m, s in correctness["by_method"].items():
        lines.append(f"| {m} | {s['runs']} | {s['correct']} | {s['status_error']} |")
    lines.append("\n所有方法按 request_id 与原像元窗口读取逐元素比较（位置、shape、dtype、值）。\n")
    lines.append("## 2. 端到端中位耗时（ms）\n")
    lines.append("| 场景 | 规模 | 方法 | 中位 | P95 | batch 数 |")
    lines.append("|---|---:|---|---:|---:|---:|")
    for _, r in summary.iterrows():
        lines.append(f"| {r['scenario']} | {int(r['size'])} | {r['method']} | "
                     f"{_fmt(r['total_ms_median'])} | {_fmt(r['total_ms_p95'])} | {int(r['batches'])} |")
    lines.append("\n## 3. 相对 B3 的加速比（配对 batch 中位数，bootstrap 95% CI）\n")
    sp = summary[summary["method"] != "B3"].dropna(subset=["speedup_median"])
    lines.append("| 场景 | 规模 | 方法 | 中位加速 | CI | 查询数 |")
    lines.append("|---|---:|---|---:|---|---:|")
    for _, r in sp.iterrows():
        lines.append(f"| {r['scenario']} | {int(r['size'])} | {r['method']} | "
                     f"{_fmt(r['speedup_median'], 2)}× | "
                     f"[{_fmt(r['speedup_ci_lo'], 2)}, {_fmt(r['speedup_ci_hi'], 2)}] | {int(r['n_queries'])} |")
    lines.append("\n## 4. 资源与块级指标（所有场景合并，中位数）\n")
    lines.append("| 方法 | 总耗时 ms | 读取 ms | 规划 ms | read 调用 | 计划块数 | 估计解码 GiB |")
    lines.append("|---|---:|---:|---:|---:|---:|---:|")
    for _, r in res.iterrows():
        lines.append(f"| {r['method']} | {_fmt(r['total_ms_median'])} | {_fmt(r['read_ms_median'])} | "
                     f"{_fmt(r['plan_ms_median'])} | {_fmt(r['calls_median'], 0)} | "
                     f"{_fmt(r['planned_blocks_median'], 0)} | {_fmt(r['decoded_gib_median'], 3)} |")
    if "hostname" in df.columns and df["hostname"].nunique() > 1:
        lines.append("\n## 4b. 节点分布\n")
        lines.append("| 节点 | 运行数 | 查询数 | 方法中位耗时 ms |")
        lines.append("|---|---:|---:|---:|")
        for host, g in ok.groupby("hostname"):
            lines.append(f"| {host} | {len(g)} | {g['query_id'].nunique()} | "
                         f"{_fmt(float(g['total_ms'].median()))} |")
        lines.append("\n每个 query 的全部方法在同一节点上运行，配对比较不受跨节点差异影响。\n")
    lines.append("\n## 5. 计划选择与预测误差\n")
    if plan_stats:
        lines.append("| 指标 | 值 |")
        lines.append("|---|---:|")
        for k, v in plan_stats.items():
            lines.append(f"| {k} | {v} |")
        lines.append("\nOurs 的经验 regret 以同一查询中所有已运行方法的最快值为参照；"
                     "预测误差用 `predicted_ms` 与 `total_ms-plan_ms` 比较。\n")
    else:
        lines.append("本次测量表缺少 predicted_ms 字段，未计算预测误差。\n")
    lines.append("\n## 6. 口径与限制\n")
    lines.append("- 数据为 rasterio 生成的合成 COG（像素值可校验），不是真实科尔沁影像；结论只用于基线正确性与趋势。")
    lines.append("- 所有方法共用同一 Reader、GDAL 缓存预算、线程数与输出协议；mask 每查询只计算一次，"
                 "同一 mask_ms 计入每个方法。")
    lines.append("- `decode_ms` 无法从 rasterio 读取耗时中拆分，保留 null；`estimated_decode_bytes` 由计划块面积估算，"
                 "不是实测解码字节。")
    lines.append("- 本地页缓存未被全局清理；如启用 `drop_page_cache`，仅对本查询涉及的 COG 执行 `posix_fadvise`。")
    return "\n".join(lines) + "\n"


def _decision_text(summary: pd.DataFrame, correctness: dict[str, Any]) -> str:
    lines = ["# E0 预实验决策（自动初判）\n"]
    if correctness["incorrect_runs"] or correctness["errors"]:
        lines.append("- **不正确/异常运行非零**：先停止性能结论，修复后重跑。")
    else:
        lines.append("- 正确性：全部运行通过。")
    cand = summary.dropna(subset=["speedup_median"]) if "speedup_median" in summary else pd.DataFrame()
    if len(cand):
        best = cand.sort_values("speedup_median", ascending=False).iloc[0]
        lines.append(f"- 相对 B3 最佳：{best['method']} @ {best['scenario']}/n{int(best['size'])}，"
                     f"中位 {best['speedup_median']:.2f}×。")
        ours = cand[cand["method"] == "Ours"]
        if len(ours):
            lines.append(f"- Ours 相对 B3 的中位加速范围：{ours['speedup_median'].min():.2f}×–"
                         f"{ours['speedup_median'].max():.2f}×。")
        b6 = cand[cand["method"] == "B6"]
        if len(b6) and len(ours):
            lines.append("- 需在报告中逐场景比较 Ours 与 B6；若 B6 已持平或更快，说明块去重已足够，"
                         "规划器需展示自适应选择或收缩主张。")
    lines.append("\n以上为研发门槛的自动初判，最终结论以 report 中的配对数据和导师意见为准。")
    return "\n".join(lines) + "\n"
