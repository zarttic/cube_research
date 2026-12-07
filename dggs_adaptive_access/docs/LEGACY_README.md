# dggs_adaptive_access — DGGS 遥感数据立方体逻辑组织与自适应访问（基线版）

> 2026-12-01 的基线阶段入口，保留原始工作目录和启动方式供追溯。当前入口为 [研究工程](../README.md)，正式三节点和归档约定见 [复现与运行](../../docs/复现与运行.md)。

本目录是《DGGS遥感数据立方体_硕士论文实验计划_V1.1》的工程落地骨架。目标不是一次性完成论文，
而是先把**传统 / 常规基线**做正确、可复现、可配对比较，再用 E0 预实验判断方法是否值得继续。

## 当前状态（2026-12-01）

| 内容 | 状态 |
|---|---|
| 合成数据（rasterio 生成 COG，D0/D1/D2 替身） | 936 个 2048² COG（3×3 景、26 年、4 变量），5.44 GiB |
| H3 覆盖、原生像元窗口、精确 mask | 已完成 |
| 物理块索引（window → TIFF block） | 已完成 |
| B0 / B10 / B3 / B4 / B11 / B5 / B6 / Ours | 已实现并通过正确性测试 |
| B1 实体格网剖分 | 已实测（30 格：tile 1.82 ms vs 虚拟 1.35 ms，存储 1.74×） |
| B9 / B2 资产检索微基准 | 已实测：0.347 / 0.031 / 0.0045 ms（B9/B2/DGGS，30 次中位） |
| E0 预实验（本地 SSD，process-cold + fadvise） | 已跑通：20 个测试 query（规模到 1000），480/480 正确；见 `reports/pilot.md` |
| 两节点分片（历史） | 已归档：`results/distributed_v1_3node/` |
| 分布式 2 worker + 协调器 | 已实测 3 节点（直连）：B6 每 query 传 11.5 MiB、整体最差；B3/B5 强；Ours 在 n500/1000 最好，中小规模有退化 |
| E5 消融 / E3 块大小 / B3+ | 已跑：A3/A4/A5/A6、128–1024 block、B3P；见 `reports/e5_ablation.md`、`reports/e3_blocksize.md` |
| B7 gdalcubes / B8 VirtualiZarr | 未实现（计划允许可选） |

## 安装

```bash
cd dggs_adaptive_access
uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python -i https://mirrors.aliyun.com/pypi/simple/ \
  numpy rasterio h3 pyproj shapely pandas pyarrow pyyaml psutil pytest matplotlib
```

或 `uv pip install -e .`。测试：`.venv/bin/python -m pytest -q`。

## 一键复现（单节点）

```bash
export PYTHONPATH=src
python -m dggs_aa.cli prepare   --config configs/pilot.yaml          # 生成 COG + 清单 + 映射 + 查询
python -m dggs_aa.cli calibrate --config configs/pilot.yaml          # 独立校准集，拟合成本模型
python -m dggs_aa.cli benchmark --config configs/pilot.yaml --experiment E0
python -m dggs_aa.cli summary   --config configs/pilot.yaml          # reports/pilot.md
```

其他命令：

```bash
python -m dggs_aa.cli validate  --config configs/pilot.yaml --limit 2 # 正确性冒烟
python -m dggs_aa.cli retrieval --config configs/pilot.yaml          # B9/B2/DGGS 检索
python -m dggs_aa.cli physical  --config configs/pilot.yaml --cells 30
```

## 两节点运行

```bash
NODE2_PASS=*** ./scripts/run_two_node.sh configs/pilot.yaml
```

流程：rsync 代码 → node14 建 uv venv → 两端确定性生成同一份 mock 数据并校验
`mock_manifest.json` 的 sha256 → node13 校准并复制模型 → 两端按 `--shard 0/1` 并行
跑 E0 → 拉回测量表 → 合并汇总。每个 query 的全部方法在同一节点上运行，配对比较不受
跨节点差异影响。若两端 manifest 不一致，脚本在任何性能比较前中止。

## 分布式运行（两 worker + 协调器）

- 10.136.1.13 / 10.136.1.14：worker，各持一半资产；
- 10.136.1.16：协调器，只保留 catalog/query/校准与 oracle 全量副本；
- 防火墙限制下，协调器用 SSH 隧道（18765/28765）对称访问两个 worker。

```bash
# worker 侧（.13/.14）
PYTHONPATH=src python -m dggs_aa.cli dist-prepare --config configs/dist.yaml
PYTHONPATH=src python -m dggs_aa.cli dist-serve  --config configs/dist.yaml
# 协调器（.16）
PYTHONPATH=src python -m dggs_aa.cli dist-health    --config configs/dist_coord.yaml
PYTHONPATH=src python -m dggs_aa.cli dist-benchmark --config configs/dist_coord.yaml   --require-remote --methods B3,B5,B6,Ours
PYTHONPATH=src python -m dggs_aa.cli dist-summary   --config configs/dist_coord.yaml
```

或 `W13_PASS=*** W14_PASS=*** COORD_PASS=*** ./scripts/run_distributed_3node.sh`。
架构、协议、网络感知 Ours、3 节点结果与限制见 `docs/DISTRIBUTED_DESIGN.md`。

## 设计要点

1. **不重采样**：H3 cell 只作为空间键，映射到每个资产的保守原生像元窗口；
   `M(cell) -> (asset, window)`，查询时按像素中心规则重新栅格化 cell mask。
2. **物理块是成本单位**：`B(window)` 是窗口覆盖的 TIFF block 集合。80×80 的 cell window
   仍会解码 512×512 block，因此 `estimated_decode_bytes = 计划块面积 × itemsize`。
3. **所有方法同一执行器**：同一个 `Reader`、同一 GDAL 缓存预算、同一线程数、同一输出协议
   （每个 request 返回原生窗口数组 + mask）；正确性先于性能。
4. **Ours = 候选计划选择**：独立窗口 / 唯一块去重 / 块感知贪心合并，用校准成本模型
   选择预测最低者；规划耗时计入 `plan_ms`。不做全窗口 O(n²) 枚举，使用共享块倒排
   （按块截断）+ 邻接候选 + 带版本堆；共享块比例 < 0.5 时跳过贪心，避免无效规划开销。
5. **观测与估计分列**：`read_calls`、`pixels_read`、`/proc/self/io` 为观测；
   `estimated_decode_bytes`、`planned_blocks` 为计划估计，论文中不混称实测。

## 目录

```
configs/                 pilot.yaml
src/dggs_aa/
  core.py                数据类型、窗口、计时、/proc io
  mock.py                rasterio 合成 COG + manifest
  inventory.py           资产清单、COG 布局检查
  grid.py                H3 覆盖、窗口映射、mask
  blocks.py              window ↔ block
  reader.py              统一读取器与计数
  planner.py             成本模型、候选、贪心
  methods.py             B0/B3/B4/B5/B6/B10/B11/Ours
  physical.py            B1 实体剖分
  benchmark.py           校准、Oracle、计时、指标、检索
  queries.py             Q1/Q2/Q3/Q5 + 物化
  summarize.py           pilot.md / pilot_results.parquet
  cli.py                 命令入口
tests/                   块、映射、方法等价、规划器
scripts/                 单节点、两节点脚本
data/                    cog / inventory / grid / queries（生成物）
results/                 raw / calibration / summaries
reports/                 pilot.md / pilot_decision.md / experiment_log.md
```

## 公平性约定

- 所有方法读取同一批 `Request`（cell、asset、window、mask 完全一致）。
- `B10` 每次 open/read/close，但**不关闭 GDAL 缓存**；其句柄差异单独标注，不归因于算法。
- 合并方法（B4/B11/B5/B6/Ours）必须裁回精确 request 并逐元素与 oracle 比较。
- `B0` 每批每资产整景只读一次；大图超预算时记录失败，不静默跳过。
- 校准集（每个 scenario/size 的第 0 个 batch）与测试集分离；测试集不调参。
- 默认 `drop_page_cache: true` 时只对本查询涉及的 COG 执行 `posix_fadvise(DONTNEED)`，
  不触碰系统全局 `drop_caches`。

## 已知限制

- 合成数据不等于真实科尔沁影像；应用验证（E7）需接入真实 D1/D2。
- 本地页缓存无法完全受控；`process_cold_fadvise` 只是近似冷缓存。
- GDAL 内部解码字节无法直接观测；`decode_ms` 为 null，`estimated_decode_bytes` 是估计。
- 远程对象存储（206/Range）尚未接入；B3+、B7、B8 未验证，不形成结论。
- 成本模型对本地“缓存命中后的重复窗口读取”存在系统性高估（见 calibration 的 RMSE），
  报告必须单列预测误差，不能用模型代替实测。
