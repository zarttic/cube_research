"""Distributed benchmark + report (appended to distributed.py imports above)."""
from __future__ import annotations

import json
import socket
import time
from dataclasses import asdict
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from .core import ensure_dir, peak_rss_bytes, proc_io, io_delta, read_json, sha256_json, write_json
from .benchmark import load_assets, load_or_fit_model, validate, _strip_notes
from .distributed import DistExecutor, DistStats, dist_dir
from .methods import output_hash, run_method
from .queries import load_queries, materialize


def _delta(before, after) -> dict[str, float]:
    return {k: getattr(after, k) - getattr(before, k) for k in asdict(before)}


def benchmark_dist(
    cfg: dict[str, Any],
    methods: list[str] | None = None,
    repeats: int | None = None,
    limit: int | None = None,
    split: str = "test",
    scenario: str | None = None,
    require_remote: bool = False,
) -> Path:
    dcfg = cfg["distributed"]
    methods = methods or list(dcfg.get("methods", cfg["execution"]["methods"]))
    repeats = int(repeats or dcfg.get("repeats", 3))
    assets, full = load_assets(cfg)
    catalog = read_json(dist_dir(cfg) / "catalog.json")
    if not catalog:
        raise FileNotFoundError("run dist-prepare first")
    queries = [q for q in load_queries(cfg) if q["split"] == split]
    if scenario:
        queries = [q for q in queries if q["scenario"] == scenario]
    if require_remote:
        def _spans(q):
            owners = {catalog["assets"][r["asset"]]["owner"] for r in q["requests"]}
            return len(owners) > 1
        queries = [q for q in queries if _spans(q)]
    if limit:
        queries = queries[:limit]
    for aid, meta in catalog["assets"].items():
        if aid not in full:
            raise KeyError(f"catalog asset missing from inventory: {aid}")
    model = load_or_fit_model(cfg, full, load_queries(cfg))
    ex = DistExecutor(cfg, assets, catalog, model)
    out_dir = ensure_dir(Path(cfg["_root"]) / dcfg.get("output_dir", "results/distributed"))
    run_id = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    rows: list[dict[str, Any]] = []
    log_path = out_dir / f"bench_{run_id}.log"

    def log(msg: str) -> None:
        with open(log_path, "a", encoding="utf-8") as fh:
            fh.write(msg + "\n")

    log(f"start {run_id} node={ex.local_node} methods={methods} queries={len(queries)}")
    try:
        for qi, q in enumerate(queries):
            reqs, mask_ms = materialize(q, assets)
            masks = {r.req_id: r.mask for r in reqs}
            req_ids = [r.req_id for r in reqs]
            oracle_out = run_method("B3", reqs, full, model, cfg)
            oracle = oracle_out.arrays
            ok, err = validate(oracle_out, oracle, masks, req_ids)
            if not ok:
                log(f"ORACLE FAIL {q['query_id']}: {err}")
            for rep in range(repeats):
                order = list(methods)
                import random
                random.Random(int(cfg.get("seed", 0)) + qi * 131 + rep).shuffle(order)
                for method in order:
                    before = ex.stats
                    b = DistStats(**asdict(before))
                    io0 = proc_io()
                    try:
                        out, info = ex.run(method, reqs)
                        status, error = "ok", ""
                    except Exception as exc:  # negative results are kept
                        out, info = {}, {}
                        status, error = "error", f"{type(exc).__name__}: {exc}"
                    after = ex.stats
                    d = _delta(b, after)
                    io1 = proc_io()
                    ok, verr = False, "no output"
                    if out:
                        ok, verr = validate(type("O", (), {"arrays": out})(), oracle, masks, req_ids)  # type: ignore[arg-type]
                    row = {
                        "run_id": run_id,
                        "hostname": ex.local_node,
                        "query_id": q["query_id"],
                        "scenario": q["scenario"],
                        "size": q["size"],
                        "repeat": rep,
                        "method": method,
                        "remote_rpc_ms": d["remote_rpc_ms"],
                        "worker_read_ms": d["worker_read_ms"],
                        "local_read_ms": d["local_read_ms"],
                        "local_open_ms": d["local_open_ms"],
                        "local_read_calls": d["local_read_calls"],
                        "remote_calls": d["remote_calls"],
                        "remote_units": d["remote_units"],
                        "remote_bytes": d["remote_bytes"],
                        "remote_assets": info.get("remote_assets"),
                        "plan_ms": info.get("plan_ms"),
                        "predicted_ms": info.get("plan_predicted_ms"),
                        "total_ms": None,
                        "mask_ms": mask_ms,
                        "correctness_pass": bool(ok) if out else False,
                        "status": status,
                        "error": error or verr,
                        "chosen": json.dumps(info.get("chosen")),
                        "peak_rss_bytes": peak_rss_bytes(),
                        "local_read_bytes": io_delta(io0, io1).get("read_bytes"),
                        "output_hash": output_hash(out, masks) if out else None,
                    }
                    # total is measured inside ex.run only for planning+execution;
                    # add mask setup for comparability with the single-node E0.
                    row["total_ms"] = float(info.get("total_ms", 0.0) + mask_ms) if out else None
                    rows.append(row)
                    log(f"{q['query_id']} rep{rep} {method} remote={row['remote_units']}u "
                        f"{row['remote_bytes']}B ok={ok}")
                    pd.DataFrame(rows).to_csv(out_dir / f"measurements_{run_id}.csv", index=False)
    finally:
        ex.close()

    manifest = {
        "run_id": run_id,
        "node": ex.local_node,
        "catalog_sha256": sha256_json(catalog),
        "config_hash": sha256_json({k: v for k, v in cfg.items() if not k.startswith("_")}),
        "methods": methods,
        "repeats": repeats,
        "queries": len(queries),
        "net_rtt_ms": dcfg.get("net_rtt_ms"),
        "net_mb_per_s": dcfg.get("net_mb_per_s"),
        "deps": __import__("dggs_aa.benchmark", fromlist=["deps"]).deps(),
        "timestamp_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    write_json(out_dir / f"run_{run_id}.json", manifest)
    if rows:
        pd.DataFrame(rows).to_parquet(out_dir / f"measurements_{run_id}.parquet", index=False)
    log(f"done rows={len(rows)}")
    return out_dir / f"measurements_{run_id}.csv"


def summarize_dist(cfg: dict[str, Any]) -> pd.DataFrame:
    root = Path(cfg["_root"])
    out_dir = Path(cfg["_root"]) / cfg["distributed"].get("output_dir", "results/distributed")
    files = sorted(out_dir.glob("measurements_*.csv"))
    if not files:
        raise FileNotFoundError("no distributed measurements")
    df = pd.concat([pd.read_csv(f) for f in files], ignore_index=True)
    ok = df[df.correctness_pass == True].copy()  # noqa: E712
    per_q = ok.groupby(["query_id", "scenario", "size", "method"])["total_ms"].median().reset_index()
    piv = per_q.pivot_table(index=["query_id", "scenario", "size"], columns="method", values="total_ms")
    if "B3" in piv:
        for m in piv.columns:
            if m != "B3":
                piv[f"speedup_{m}_vs_B3dist"] = piv["B3"] / piv[m]
    rows = []
    for m in per_q["method"].unique():
        sub = per_q[per_q["method"] == m]
        for (sc, size), g in sub.groupby(["scenario", "size"]):
            vals = g["total_ms"].to_numpy()
            row = {"method": m, "scenario": sc, "size": int(size), "batches": len(g),
                   "total_ms_median": float(np.median(vals)),
                   "total_ms_p95": float(np.percentile(vals, 95))}
            if m != "B3" and "B3" in piv:
                sp = piv.loc[[i for i in piv.index if i[1] == sc and i[2] == size],
                             f"speedup_{m}_vs_B3dist"].dropna().to_numpy()
                if len(sp):
                    row["speedup_median"] = float(np.median(sp))
            rows.append(row)
    summary = pd.DataFrame(rows).sort_values(["scenario", "size", "method"])
    summary.to_csv(out_dir / "summary.csv", index=False)
    res = ok.groupby("method").agg(
        runs=("total_ms", "size"),
        total_ms_median=("total_ms", "median"),
        plan_ms_median=("plan_ms", "median"),
        remote_rpc_ms_median=("remote_rpc_ms", "median"),
        worker_read_ms_median=("worker_read_ms", "median"),
        local_read_ms_median=("local_read_ms", "median"),
        remote_bytes_median=("remote_bytes", "median"),
        remote_units_median=("remote_units", "median"),
        remote_assets_median=("remote_assets", "median"),
    ).reset_index()
    res.to_csv(out_dir / "resource_summary.csv", index=False)
    _render_dist_report(cfg, df, ok, summary, res, out_dir)
    return summary


def _render_dist_report(cfg, df, ok, summary, res, out_dir: Path) -> None:
    lines = ["# 分布式 E0（协调器 + 多个 worker）\n"]
    lines.append(f"- 协调器：`{socket.gethostname()}`")
    urls = cfg["distributed"].get("worker_urls") or {}
    lines.append(f"- workers：{', '.join(f'{k} ({v})' for k, v in urls.items()) or cfg['distributed'].get('worker_url')}")
    lines.append(f"- 配置：`{cfg.get('_config_path')}`")
    lines.append(f"- 数据分片：`{cfg['distributed']['dir']}/catalog.json`")
    lines.append(f"- 网络估计：RTT {cfg['distributed'].get('net_rtt_ms')} ms，"
                 f"带宽 {cfg['distributed'].get('net_mb_per_s')} MB/s")
    lines.append(f"- 运行：{len(df)} 行，正确 {len(ok)}；"
                 f"查询 {df['query_id'].nunique()} 个\n")
    lines.append("| 方法 | 中位 total ms | 规划 ms | 本地读 ms | 远程 RPC ms | worker 读 ms | 远程字节 MiB | 远程单元 | 远程资产 |")
    lines.append("|---|---:|---:|---:|---:|---:|---:|---:|---:|")
    for _, r in res.iterrows():
        lines.append(f"| {r['method']} | {r['total_ms_median']:.1f} | {r['plan_ms_median']:.2f} | "
                     f"{r['local_read_ms_median']:.1f} | {r['remote_rpc_ms_median']:.1f} | "
                     f"{r['worker_read_ms_median']:.1f} | {r['remote_bytes_median']/2**20:.2f} | "
                     f"{r['remote_units_median']:.0f} | {r['remote_assets_median']:.0f} |")
    lines.append("\n## 相对分布式 B3 的配对中位加速\n")
    lines.append("| 方法 | 场景 | 规模 | 中位加速 | batch |")
    lines.append("|---|---|---:|---:|---:|")
    sp = summary.dropna(subset=["speedup_median"]) if "speedup_median" in summary else pd.DataFrame()
    for _, r in sp.iterrows():
        lines.append(f"| {r['method']} | {r['scenario']} | {int(r['size'])} | "
                     f"{r['speedup_median']:.2f}× | {int(r['batches'])} |")
    lines.append("\n## 口径\n")
    lines.append("- 本地读 = 协调器直接读本节点 owned 分片；远程 = worker 读其本地分片并把数组回传。")
    lines.append("- `remote_rpc_ms` 含网络、worker 读、序列化；`worker_read_ms` 为 worker 内部读取。")
    lines.append("- `remote_bytes` 为 HTTP 响应体（数组），不是 COG 压缩字节；两者不能混称读放大率。")
    lines.append("- 每个 query 的同一方法在同一协调器上执行；分片归属固定，无动态迁移。")
    (out_dir / "distributed.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
