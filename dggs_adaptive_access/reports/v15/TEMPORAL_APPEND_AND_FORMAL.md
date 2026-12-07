# 新增时相与正式系统验收

## 新增时相

在 `.13` 留出每套目录最后一年。空间布局按 CRS、仿射变换和宽高归并。对比向现有联合 postings 追加时相与从同一资产序列全量构建，均执行 5 次并交替方法顺序。两条路径的布局编号、资产行号和联合 postings 一致。每套目录另做 64 项独立筛选对照，覆盖时间、变量、传感器、布局子集和空命中。

| 目录 | 留出年 | 新资产 | 复用已有空间布局的资产 | 新空间布局 | 追加 P50 ms | 重建 P50 ms | 独立对照 |
|---|---:|---:|---:|---:|---:|---:|---:|
| D0_M | 2025 | 144 | 144 | 0 | 45.56 | 232.32 | 64 |
| D0_L | 2025 | 576 | 576 | 0 | 150.70 | 411.91 | 64 |
| D2 | 2021 | 60 | 9 | 14 | 10.32 | 21.99 | 64 |
| fixed_M3 | 2025 | 3828 | 3828 | 0 | 956.36 | 1642.77 | 64 |

时间包括资产目录和联合 postings 的更新。新布局的空间覆盖和窗口构建另计。D2 此处按 61 套严格空间布局归并，先前记录采用 71 个目录布局 ID。

原始文件 `results/v15/raw/temporal_append_20261204T071030Z.json` 包含种子、查询及全部重复测量。

```bash
export PYTHONPATH=src PYTHONDONTWRITEBYTECODE=1 OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1
.venv/bin/python scripts/benchmark_temporal_append.py --out results/v15/raw/temporal_append_recheck.json
.venv/bin/python -m pytest tests/test_v15_temporal_append.py tests/test_v15_layout_query.py
```

## 块结构复用预实验

对三套目录各六条 N10 冻结查询，以同样的窗口到块映射缓存配对测试 B6 和 V2。每条查询重复七次，缓存每次重建，所得计划几何和块结构与原实现一致。

| 目录 | B6 规划时间下降中位数 | V2 规划时间下降中位数 |
|---|---:|---:|
| D0_L | 25.9% | 18.1% |
| D0_M | 34.7% | 16.3% |
| D2 | 15.3% | 15.1% |

B6 同样受益，V3 的比较需包含复用相同块映射的 B6-C。表中为规划时间。端到端采纳判断另用成对的完整查询测量。原始文件为 `results/v15/raw/block_reuse_*_20261204T064720Z.json`。

```bash
stamp=$(date -u +%Y%m%dT%H%M%SZ)
for name in D0_M D0_L D2; do
  .venv/bin/python scripts/profile_block_reuse.py \
    --manifest "manifests/v15/queries/indexed_read_${name}.json" --repeats 7 \
    --out "results/v15/raw/block_reuse_${name}_${stamp}.json"
done
```

## 正式三节点系统

`.16:8101` 正式 sandcube API 增加布局分组计划，worker 按切片读取并使用计划中的共享窗口。平台回归 22 项通过。真实 D2 和合成 D0-M 均覆盖单 worker 和双 worker、原生格网和混合层级。正式验收的 8 个查询共运行 24 次，分组计划按切片顺序展开后与平面计划逐条一致。统计与升级前一致，双 worker 结果按源资产映射后与单 worker 一致。系统采用布局 STRtree 与 H3 窗口。研究仓的 S2 区间索引作为独立实验成果。

升级前后结果为 `results/v15/raw/factorized_formal_before_20261204T070458Z.json` 和 `results/v15/raw/factorized_formal_20261204T070458Z.json`。代码及专用测试归档于 `archive/system_factorized_20261204/`。部署时 engine.py 的 SHA-256 为 `bb9b4ae1973986fa7ccaeff3251daa0ef9996db498d7abd24ed73a7662a1b354`。

在正式协调器上使用已配置的 `SANDCUBE_TOKEN` 及平台 Python 环境复测。

```bash
/home/liyajun/projects/sand_platform/.venv/bin/python scripts/verify_formal_factorized.py \
  --storage-run results/v15/raw/storage_formal_20261204T055212Z.json \
  --before results/v15/raw/factorized_formal_before_20261204T070458Z.json \
  --out /tmp/factorized_formal_recheck.json
```
