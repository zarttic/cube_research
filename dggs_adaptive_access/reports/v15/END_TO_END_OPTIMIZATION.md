# COG + PostgreSQL 全链路优化实验

基线为当前系统的 COG、PostgreSQL 和原生像元处理。查询和读取使用已有冻结输入。PostgreSQL 实验通过正式协调器的数据库隧道执行只读查询。读取实验在 `.13` 执行。结果为同一案例内重复运行的中位数。

| 阶段 | 对照 | 已测结果 |
|---|---|---|
| 查询 | PostgreSQL 按窗口逐条查与批量查 | 真实 D2 的 84 个窗口，单、双 worker 对应的请求从 106.05–107.94 ms 降到 7.44–7.47 ms。512 个已存窗口从 675.85 ms 降到 33.80 ms。 |
| 读取与掩膜 | 固定读取器，按窗口生成几何掩膜与查询内复用几何掩膜 | D0-M 从 9.00 秒降到 2.64 秒，D2 从 6.20 秒降到 3.79 秒，D0-L 从 8.67 秒降到 2.24 秒。 |
| 计算 | 正式分数面积权重的现有整表清空与按字节限额的 LRU | 144 个 H3 r6 窗口连续三遍，从 10.18 秒降到 3.41 秒。D2 的 84 个窗口两组均约 0.98 秒。 |
| 存储 | 两张真实 D2 COG 的 512 与 256 像元块，固定 DEFLATE | Albedo 的读取和掩膜从 16.56 ms 降到 8.74 ms，NDVI 从 17.57 ms 降到 8.86 ms。两张副本的文件体积变化均小于 1%。 |

## 查询

用 `unnest` 将 `(layout_id, cell_id)` 键对一次传给 PostgreSQL，使用已有复合主键连接窗口表。逐条和批量查询共 126 次，行数及有序内容哈希相同。这批键均命中已存窗口，逐条对照也复用同一条连接。优化覆盖窗口目录查询，完整 API 延迟需另测。

集成时应分开处理已有窗口和首次查询。先批量读取，按布局计算缺失窗口，批量写回，并保持下游请求顺序。按阶段记录等待连接、SQL 往返、缺失窗口计算和序列化。验证全命中、混合命中、范围外和冷目录。 [窗口查询原始记录](../../results/v15/raw/catalog_window_batch_20261204T121206Z.json) · [PostgreSQL 16 数组函数](https://www.postgresql.org/docs/16/functions-array.html)

## 读取与计算

研究读取对每套目录使用已有 `n10-1-0` 查询，一共 18 次对照。原生像元、有效掩膜、请求顺序和输出字节与逐窗直读参考一致。D2 的几何掩膜计算从 2,499 次降到 624 次，时间从 3.03 秒降到 0.78 秒。资产有效性仍按原 COG 逐窗检查，复用后 D2 还有约 2.22 秒花在资产掩膜读取上。下一步可按 GDAL 掩膜类型分别测试，尤其是内部掩膜、独立掩膜和 NoData。资产掩膜的语义仍按 GDAL/Rasterio 定义核对。 [掩膜对照原始记录](../../results/v15/raw/geometry_reuse_20261204T120948Z.jsonl) · [Rasterio 掩膜规则](https://rasterio.readthedocs.io/en/stable/topics/masks.html)

正式服务按原生 CRS 计算像元相交面积。重放其生产权重函数，共 12 次，权重数组和元数据哈希一致。144 个窗口案例的 432 次请求中，限额 LRU 命中 288 次，权重数组峰值约 1.95 MiB。当前缓存超过 128 条时整表清空，顺序遍历 144 个不同窗口的场景失去跨遍复用。84 个窗口可留在现有缓存中，两组表现相同。复测只计权重计算和缓存访问。集成时应将实际范围几何版本纳入键，并验证范围替换、边界像元和 NoData。对于冷查询，可对照 exactextract 的逐环遍历和边界像元覆盖算法。 [分数面积权重原始记录](../../results/v15/raw/fractional_weight_reuse_20261204T121440Z.json) · [exactextract 算法](https://isciences.github.io/exactextract/background.html#algorithm)

## COG 分块

两张不同日期、内容不同的 Landsat D2 COG，各读同一条冻结查询得出的 48 个不同窗口。256 和 512 分块分别写为 DEFLATE level 6、单线程、无概览的临时 COG。五组配对均与原 COG 的像元和掩膜字节相同。256 分块的名义块覆盖为 327,680 像元，512 分块为 786,432 像元。实测为本地盘样本的窗口和值掩膜读取时间，包括 GDAL 解码，实际磁盘字节未采集。当前结论适用于这两个原生小窗口案例。扩展时应覆盖散点、大 AOI、冷缓存和 HTTP Range，再决定新资产的分块默认值。

首轮两个不同变量名的文件内容完全相同，记录留存。正式对照换为两张有有效像元的资产，并检查文件哈希不同。 [首轮记录](../../results/v15/raw/cog_tile_sizes_20261204T121557Z.json) · [复测原始记录](../../results/v15/raw/cog_tile_sizes_20261204T121753Z.json) · [GDAL COG 分块选项](https://gdal.org/en/stable/drivers/raster/cog.html#creation-options)

## 集成实验顺序

1. 先集成 PostgreSQL 窗口批取和带几何版本的权重缓存。以现有正式系统对照，分别开启两项改动并测完整端到端延迟。覆盖首算、重复查询及 AOI 变更。冻结查询和输出哈希，记录 P50/P95、峰值 RSS、SQL 往返和各阶段耗时。
2. 随后测已有统计事实复用。当前 `materialize: false` 可读取已发布结果，`stats` 的默认路径会计算。验证只计算缺失或失效的切片与格网，并使用资产版本、范围版本和统计算法版本核对失效规则。对重复时序、追加一个时相和范围变更分别计时。
3. 大负载再测每个 worker 的请求并发和块先行聚合。现有协调器顺序等待各 worker。冻结单、双节点任务，比对跨节点关键路径、吞吐和结果哈希。Raptor 提供从栅格和矢量连接到分布式分区统计的对照方法，可用于比较格网逐窗与按块复用的计算组织。 [Raptor Zonal Statistics 论文](https://doi.org/10.1109/BigData50022.2020.9377907)

## 复现命令

在 `.13` 研究仓运行读取和存储实验。

```bash
export PYTHONPATH=src PYTHONDONTWRITEBYTECODE=1 OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1
run=$(date -u +%Y%m%dT%H%M%SZ)
.venv/bin/python scripts/profile_geometry_reuse.py \
  --manifests manifests/v15/queries/indexed_read_{D0_M,D2,D0_L}.json \
  --out "results/v15/raw/geometry_reuse_$run.jsonl"
.venv/bin/python scripts/profile_cog_tiles.py \
  --manifest manifests/v15/queries/indexed_read_D2.json \
  --out "results/v15/raw/cog_tile_sizes_$run.json"
```

在 `.16` 研究仓运行目录和精确权重实验。使用平台现有的 PostgreSQL 连接配置。

```bash
platform=/home/liyajun/projects/sand_platform
set -a
source "$platform/.env"
set +a
export PYTHONPATH="$platform/packages/sandcube/src" PYTHONDONTWRITEBYTECODE=1
run=$(date -u +%Y%m%dT%H%M%SZ)
formal=results/v15/raw/factorized_formal_postgresql_20261204T085730Z.json
"$platform/.venv/bin/python" scripts/profile_catalog_windows.py --formal-run "$formal" \
  --out "results/v15/raw/catalog_window_batch_$run.json"
"$platform/.venv/bin/python" scripts/profile_fractional_weights.py --formal-run "$formal" \
  --out "results/v15/raw/fractional_weight_reuse_$run.json"
```
