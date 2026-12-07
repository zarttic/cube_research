"""Audit frozen native-read runs and render paired N10/N11 results."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
from statistics import median, quantiles

DATASETS = ("D0_M", "D2", "D0_L")
N10_ARMS = (
    ("flat_batch", "B6"),
    ("flat_stream", "B6"),
    ("factorized_stream", "B6"),
    ("factorized_stream", "B3"),
    ("factorized_stream", "OursV2"),
)
N11_ARMS = ("B6", "B6-C", "V2", "V3-window")
PHASES = ("retrieval_ms", "plan_ms", "materialize_requests_ms", "block_plan_ms",
          "open_ms", "read_ms", "reconstruct_ms", "mask_ms", "sink_ms")
RAW = Path("results/v15/raw")
SUMMARIES = Path("results/v15/summaries")
MANIFESTS = Path("manifests/v15/queries")


def require(condition, label):
    if not condition:
        raise ValueError(label)


def read_results(name, expected_count):
    raw_path = RAW / f"{name}.jsonl"
    summary_path = SUMMARIES / f"{name}.json"
    rows = [json.loads(line) for line in raw_path.read_text().splitlines()]
    summary = json.loads(summary_path.read_text())
    require(summary["rows"] == len(rows) == expected_count, f"{name}: incomplete matrix")
    require(summary["correct"] == sum(row["correct"] for row in rows) == len(rows),
            f"{name}: failed results are retained in {raw_path}")
    return rows


def require_unique(entries, label):
    data = dict(entries)
    require(len(data) == len(entries), f"{label}: duplicate result key")
    return data


def audit_n10(dataset, stamp):
    manifest = (MANIFESTS / f"indexed_read_{dataset}.json").read_bytes()
    metadata = json.loads(manifest)
    queries = [query["id"] for query in metadata["queries"]]
    manifest_hash = hashlib.sha256(manifest).hexdigest()
    rows = read_results(f"indexed_read_{dataset}_{stamp}", len(queries) * (1 + 3 * len(N10_ARMS)))
    references = require_unique([(row["query"], row) for row in rows if row["mode"] == "reference"], dataset)
    trials = require_unique([
        ((row["query"], row["mode"], row["method"], row["repeat"]), row)
        for row in rows if row["mode"] != "reference"
    ], dataset)
    require(set(references) == set(queries), f"{dataset}: missing or unexpected reference")
    require(set(trials) == {(q, mode, method, i) for q in queries for mode, method in N10_ARMS for i in range(3)},
            f"{dataset}: incomplete repeat pairing")
    for row in rows:
        ref = references[row["query"]]
        require(row["dataset"] == metadata["dataset"], f"{dataset}: different input dataset")
        require(row["query_manifest_sha256"] == manifest_hash, f"{dataset}: different frozen query")
        require(row["output_sha256"] == ref["output_sha256"] and row["requests"] == ref["requests"]
                and row["output_bytes"] == ref["output_bytes"], f"{dataset}: different output")
        require(row["wall_ms"] > 0 and row["peak_rss_bytes"] >= row["setup_peak_rss_bytes"],
                f"{dataset}: invalid time or RSS measurement")
    return queries, references, trials


def audit_n11(stamp, n10):
    rows = read_results(f"block_reuse_e2e_{stamp}", 72)
    trials = require_unique([
        ((row["dataset_key"], row["query"], row["arm"], row["repeat"]), row) for row in rows
    ], "N11")
    queries = ("n10-0-1", "n10-1-0")
    require(set(trials) == {(d, q, arm, i) for d in DATASETS for q in queries for arm in N11_ARMS for i in range(3)},
            "N11: incomplete repeat pairing")
    for row in rows:
        ref = n10[row["dataset_key"]][1][row["query"]]
        require(all(row[field] == ref[field] for field in
                    ("dataset", "query_manifest_sha256", "requests", "output_sha256", "output_bytes")),
                "N11: output differs from independent N10 reference")
        if row["arm"] in ("B6-C", "V3-window"):
            require(row["block_cache"]["hits"] > 0, "N11: no cache reuse observed")
    return queries, trials


def pct(reference, candidate):
    return 100 * (1 - candidate / reference)


def trial_median(trials, key, field):
    return median(trials[(*key, repeat)][field] for repeat in range(3))


def render(stamp, n10, n11, partial):
    lines = [
        "# N10 与 N11 配对实验",
        "",
        f"运行编号 `{stamp}`。" + (
            "本阶段报告仅纳入已有完整原始记录和汇总文件的目录。" if partial else
            "本报告包含三套目录的 N10 及全部 N11 复用对照。"
        ),
        "",
        "## N10 查询与读取",
        "",
        "三种计划方式使用同一个 B6 读取器，另用因子化流式路径比较 B3、B6 和 V2。"
        "每个方案独立进程、每条冻结查询三次，交替执行顺序。参考路径逐窗直接读取，"
        "逐条核对请求数、输出字节和结果哈希。磁盘缓存按实际运行状态记录。"
        "时间包含检索、规划、真实读取、重构、掩膜与输出摘要。RSS 为进程峰值，包含索引预载与运行时占用。",
        "",
        "| 目录 | 查询 | 请求 | B6 平面批处理 ms | B6 平面流式 ms | B6 因子化流式 ms | B3 ms | V2 ms | B6 批处理 / 流式 / 因子化 RSS MiB |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for dataset, (queries, references, trials) in n10.items():
        for query in queries:
            times = [trial_median(trials, (query, *arm), "wall_ms") for arm in N10_ARMS]
            rss = [trial_median(trials, (query, *arm), "peak_rss_bytes") / 2**20 for arm in N10_ARMS[:3]]
            lines.append("| " + " | ".join([
                dataset, query, str(references[query]["requests"]),
                *[f"{time:.2f}" for time in times], " / ".join(f"{v:.1f}" for v in rss),
            ]) + " |")
    lines += [
        "", "时间和 RSS 为各查询三次重复的中位数。",
        "", "### 查询内配对结果", "",
        "| 目录 | 参考 / 实测通过数 | 因子化相对平面批处理延迟变化 | 因子化相对平面流式延迟变化 | 因子化相对平面批处理 RSS 变化 | V2 相对 B3 延迟变化 | V2 相对 B6 延迟变化 |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for dataset, (queries, _, trials) in n10.items():
        tests = [
            (N10_ARMS[0], N10_ARMS[2], "wall_ms"),
            (N10_ARMS[1], N10_ARMS[2], "wall_ms"),
            (N10_ARMS[0], N10_ARMS[2], "peak_rss_bytes"),
            (N10_ARMS[3], N10_ARMS[4], "wall_ms"),
            (N10_ARMS[2], N10_ARMS[4], "wall_ms"),
        ]
        reductions = [median(median(pct(trials[(q, *old, i)][metric], trials[(q, *new, i)][metric])
                                    for i in range(3)) for q in queries)
                      for old, new, metric in tests]
        lines.append(f"| {dataset} | {len(queries)} / {len(trials)} | "
                     + " | ".join(f"{v:+.2f}%" for v in reductions) + " |")
    lines += ["", "正值表示下降。先在同一查询、同一重复间计算变化，再取查询内中位数和跨查询中位数。",
              "", "### 按目录汇总的时延",
              "",
              "| 目录 | 平面批处理 B6 | 平面流式 B6 | 因子化流式 B6 | 因子化 B3 | 因子化 V2 |",
              "|---|---:|---:|---:|---:|---:|"]
    for dataset, (queries, _, trials) in n10.items():
        cells = []
        for arm in N10_ARMS:
            values = [trial_median(trials, (q, *arm), "wall_ms") for q in queries]
            p95 = quantiles(values, n=20, method="inclusive")[-1]
            cells.append(f"{median(values):.2f} / {p95:.2f}")
        lines.append(f"| {dataset} | " + " | ".join(cells) + " |")
    lines += ["", "单位为毫秒，按各查询三次测量的中位数计算 P50 / P95。每个目录有六条形态不同的查询，"
              "P95 描述该固定样本的高延迟区间。",
              "", "### 阶段耗时与读取量", "",
              "下表列出因子化 B6。每列为先按查询取三次中位数，再跨查询取中位数。"
              "读取器字节是传给读取器上层的像元数据量，掩膜读取单独计数。",
              "", "| 目录 | 检索 | 初始计划 | 请求物化 | 块规划 | 打开 | 数据读取 | 重构 | 掩膜 | 输出摘要 | 数据读取调用 | 掩膜读取调用 | 读取器像元 MiB |",
              "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|"]
    for dataset, (queries, _, trials) in n10.items():
        vals = [median(trial_median(trials, (q, *N10_ARMS[2]), field) for q in queries)
                for field in (*PHASES, "reads", "mask_reads", "reader_bytes")]
        vals[-1] /= 2**20
        lines.append(f"| {dataset} | " + " | ".join(f"{v:.2f}" for v in vals) + " |")
    lines += ["", "前九个指标单位为毫秒。完整阶段及逻辑字节、估计块和峰值 RSS 见原始记录。"]
    lines += [
        "", "### 读取量核对", "",
        "固定 B6，分别比较三种计划的读调用、读取器像元字节、掩膜读调用和输出字节。"
        "每条查询的三个方案、三次重复均须具有相同计数，才计入一致。",
        "",
        "| 目录 | 读取与输出计数一致的查询 | 数据读取与掩膜占总时间 P50 | 块规划占总时间 P50 |",
        "|---|---:|---:|---:|",
    ]
    io_fields = ("reads", "reader_bytes", "mask_reads", "output_bytes")
    for dataset, (queries, _, trials) in n10.items():
        pairs = [[trials[q, *arm, rep] for arm in N10_ARMS[:3] for rep in range(3)] for q in queries]
        matching = sum(len({tuple(row[field] for field in io_fields) for row in rows}) == 1 for rows in pairs)
        reading = median(median(100 * (r["read_ms"] + r["mask_ms"]) / r["wall_ms"] for r in rows)
                         for rows in pairs)
        planning = median(median(100 * r["block_plan_ms"] / r["wall_ms"] for r in rows) for rows in pairs)
        lines.append(f"| {dataset} | {matching}/{len(queries)} | {reading:.2f}% | {planning:.2f}% |")
    lines += ["", "相同的读取计数支持把计划方式与读取策略的效果分开报告。"]
    if n11:
        queries, trials = n11
        lines += [
            "", "## N11 窗口到块映射复用", "",
            "两种缓存方案均在查询内复用窗口到块映射，资产级代价评估与重构仍逐资产执行。"
            "每组 3 次独立进程，使用 N10 的直接逐窗读取作为参考。",
            "", "| 目录 | 查询 | B6 ms | B6-C ms | V2 ms | V3-window ms | V3 相对 V2 块规划时间下降 | V3 相对 V2 总延迟下降 | V3 相对 B6-C 总延迟下降 |",
            "|---|---|---:|---:|---:|---:|---:|---:|---:|",
        ]
        across = []
        for dataset in DATASETS:
            for query in queries:
                vals = [trial_median(trials, (dataset, query, arm), "wall_ms") for arm in N11_ARMS]
                deltas = [
                    median(pct(trials[(dataset, query, old, i)][field], trials[(dataset, query, "V3-window", i)][field])
                           for i in range(3))
                    for old, field in (("V2", "block_plan_ms"), ("V2", "wall_ms"), ("B6-C", "wall_ms"))
                ]
                across.append(deltas)
                lines.append(f"| {dataset} | {query} | " + " | ".join([
                    *[f"{v:.2f}" for v in vals], *[f"{v:+.2f}%" for v in deltas],
                ]) + " |")
        planning, e2e, vs_b6c = map(median, zip(*across))
        beats_both = sum(vs_v2 > 0 and vs_b6 > 0 for _, vs_v2, vs_b6 in across)
        lines += [
            "",
            f"通过独立参考校验 {len(trials)}/{len(trials)}。跨案例配对中位数显示，"
            f"V3-window 相对 V2 的块规划时间下降 {planning:+.2f}%，总延迟下降 {e2e:+.2f}%。"
            f"相对共享同一块映射的 B6-C，总延迟下降 {vs_b6c:+.2f}%。",
            f"完整查询中，V3-window 同时快于 V2 与 B6-C 的案例为 {beats_both}/{len(across)}。",
        ]
        lines += ["", "| 目录 | 查询 | B6-C 块映射缓存命中率 | V3-window 块映射缓存命中率 | V2 块规划占总时间 |",
                  "|---|---|---:|---:|---:|"]
        shares = []
        for dataset in DATASETS:
            for query in queries:
                hit_rates = []
                for arm in ("B6-C", "V3-window"):
                    caches = [trials[dataset, query, arm, i]["block_cache"] for i in range(3)]
                    hit_rates.append(median(100 * c["hits"] / (c["hits"] + c["misses"]) for c in caches))
                plan_share = median(100 * trials[dataset, query, "V2", i]["block_plan_ms"]
                                    / trials[dataset, query, "V2", i]["wall_ms"] for i in range(3))
                shares.append(plan_share)
                lines.append(f"| {dataset} | {query} | {hit_rates[0]:.2f}% | {hit_rates[1]:.2f}%"
                             f" | {plan_share:.2f}% |")
        peak_share = max(shares)
        lines += ["",
                  f"V2 块规划占总时间的案例中位数最高为 {peak_share:.2f}%。"
                  "窗口到块映射属于块规划的一部分。既有方案以可复用几何或候选规划占完整查询时间"
                  "超过 10% 作为扩大 V3 实现的门槛。"]
        if peak_share <= 10:
            lines.append("本轮保留 V3-window 预实验，维持现有块访问部署。")
        elif e2e <= 0 or vs_b6c <= 0 or beats_both < len(across):
            lines.append("完整查询和 B6-C 对照支持将 V3-window 保留为规划优化候选。")
        else:
            lines.append("完整查询结果支持在同类工作负载下继续试验，并进一步量化可复用的规划占比。")
    else:
        missing = [d for d in DATASETS if d not in n10]
        lines += ["", "## 待核验批次", "", "、".join([*missing, "N11 完整查询复用对照"]) + "。"]
    lines += [
        "", "## 复现与原始记录", "",
        "现有配对运行的原始记录和摘要按 `indexed_read_<目录>_<运行编号>` 编号。"
        "N11 使用同一运行编号的 `block_reuse_e2e_<运行编号>`。"
        "冻结查询保存在 `manifests/v15/queries/indexed_read_<目录>.json`。",
        "", "```bash",
        "export PYTHONPATH=src PYTHONDONTWRITEBYTECODE=1 OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1",
        "run=$(date -u +%Y%m%dT%H%M%SZ)",
        "for data in D0_M D2 D0_L; do",
        "  .venv/bin/python scripts/run_indexed_read_matrix.py --repeats 3 \\",
        "    --manifest manifests/v15/queries/indexed_read_$data.json \\",
        "    --out results/v15/raw/indexed_read_${data}_$run.jsonl \\",
        "    --summary results/v15/summaries/indexed_read_${data}_$run.json",
        "done",
        ".venv/bin/python scripts/benchmark_block_reuse_e2e.py --n10-run \"$run\" \\",
        "  --out results/v15/raw/block_reuse_e2e_$run.jsonl \\",
        "  --summary results/v15/summaries/block_reuse_e2e_$run.json",
        ".venv/bin/python scripts/report_indexed_read_matrix.py --run \"$run\" \\",
        "  --out reports/v15/N10_N11_$run.md",
        "```", "",
    ]
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run", required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--partial", action="store_true")
    args = parser.parse_args()
    n10 = {dataset: audit_n10(dataset, args.run) for dataset in DATASETS
           if not args.partial or (SUMMARIES / f"indexed_read_{dataset}_{args.run}.json").is_file()}
    require(n10, "No completed N10 dataset")
    n11 = audit_n11(args.run, n10) if not args.partial else None
    report = render(args.run, n10, n11, args.partial)
    with args.out.open("x", encoding="utf-8") as stream:
        stream.write(report)
    print(f"{args.out}: N10 {sum(len(case[2]) for case in n10.values())} validated trials"
          + (f", N11 {len(n11[1])} validated trials" if n11 else ""), flush=True)


if __name__ == "__main__":
    main()
