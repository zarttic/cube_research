# 共享空间布局与版本化统计复用的三节点实验

## 研究判断

协调器先匹配已有统计，再把缺失部分发给 worker。worker 对未命中的统计复用几何关系，并从对应资产实际读取像元和有效性掩膜。同一空间布局下的变量和时相共用原生窗口与分数面积权重。统计以资产内容、空间选择、波段及统计规则的版本为键。

**已有统计和已有几何映射各自部分命中时，联合计划能减少重复读算。** 新增同布局变量、替换同布局资产和新增同布局时相给出可重复收益。全部统计可用时直接返回已发布结果。没有匹配布局、首次查询或范围变更时，重复计算与目录查询的开销仍在。

## 实验口径

.16 组织实验、查询目录、合并结果，并向 .13、.14 派发任务。D2 使用真实 Landsat NDVI 和 Albedo。worker 以 SSH 常驻进程接收任务，新增文档、脚本、清单及结果归档在 .16。已验收的 .16:8101 正式服务另作现行系统对照。

四路消融由同一原生窗口读取器执行，分别是全量重算、只复用几何、只复用统计、联合复用。轮换执行顺序。可用状态由该方法在本轮前序查询中实算产生。计时包括协调器的键构造、PostgreSQL 查找、worker 请求和结果写回。连接建立及初始资产内容哈希核验在计时前完成。几何缓存按 worker 限制权重数组总量为 32 MiB。统计写入 PostgreSQL 临时表，实验结束时由会话清除。

参考路径读取源影像并逐像元与格网或区域多边形相交，校验像元计数、有效面积、加权和，均值可从后两项得到。像元计数要求精确一致，双精度统计使用相对容差 10⁻⁸、绝对容差 10⁻⁷。NoData 和 GDAL 有效性掩膜按资产应用。S2 与 rHEALPix 使用冻结适配器导出的区域边界。

## 读算与增量

下表为完整请求的中位数，单位毫秒，每行五次配对。加速比先逐对计算，再取中位数。主样本使用 96 个 H3 请求，留出样本使用另一组 Landsat 场景和 31 个 H3 请求。

| 场景 | 全量重算 | 只复用几何 | 只复用统计 | 联合复用 | 相对只复用统计的配对加速比 |
|---|---:|---:|---:|---:|---:|
| 主样本首次 | 995.5 | 989.5 | 1,032.1 | 1,040.6 | 0.99× |
| 主样本重复 | 991.6 | 133.3 | 28.4 | 28.7 | 1.00× |
| 主样本新增 Albedo | 1,039.0 | 178.2 | 965.5 | 101.1 | 9.62× |
| 主样本换资产内容 | 1,050.4 | 180.8 | 962.3 | 102.4 | 9.42× |
| 主样本追加新布局时相 | 1,977.4 | 1,119.2 | 994.3 | 990.4 | 1.01× |
| 主样本修改范围 | 256.3 | 257.1 | 263.2 | 262.7 | 1.01× |
| 留出样本新增 Albedo | 366.7 | 66.0 | 350.4 | 45.9 | 7.56× |
| 留出样本换资产内容 | 359.5 | 61.0 | 341.2 | 41.2 | 8.28× |
| 留出样本追加时相 | 390.6 | 88.2 | 352.9 | 55.0 | 6.40× |

主样本新增变量命中 288 条旧统计和 96 个共享几何。留出样本追加时相命中 93 条旧统计和 31 个几何映射，同一请求也包含 .14 上的新布局。主样本追加时相命中 384 条旧统计，新布局仍需现场计算。替换实验使用冻结的另一份真实影像内容模拟同一逻辑资产变更，变化资产的旧统计失效。范围修改时旧范围的几何和统计均未命中。主样本联合首次查询中位数开销约 4.5%。联合方案在主样本和留出样本实测进程峰值分别约 212 MiB、187 MiB，包含运行环境和此前参考阶段。实际保留的几何权重数组量不超过 3.2 MiB。两组各 140 次均通过校验。 [主样本](../../results/v15/raw/cube_reuse_versions_20261204T153702Z/raw.jsonl) · [留出样本](../../results/v15/raw/cube_reuse_holdout_20261204T155459Z/raw.jsonl)

每轮取两个单项方案中的较快者作为更严格的对照。新增变量和内容替换在两个样本中的配对中位加速比为 **1.44–1.77 倍**，留出样本时相追加为 **1.61 倍**，主样本新布局追加约 **1.01 倍**。论文优先报告这组数字，同时列出按机制比较的数据。

多格网批次共 132 次通过。全量重算与联合复用在 S2 的重复查询分别为 188.8 ms、13.1 ms，在 rHEALPix 分别为 237.3 ms、14.1 ms。两个格网分别用 21 个由相同地理锚点获得的区域，重复查询全部事实命中，协调器直接返回，两台 worker 均无调用。追加时相相对全量重算分别约 1.9 倍，表现与只复用统计的路径相近。首次的 rHEALPix 联合方案中位数约 280 ms，全量重算约 233 ms，三次样本用于报告观察值。 [多格网与 AOI](../../results/v15/raw/cube_reuse_multigrid_20261204T153146Z/raw.jsonl)

四组简单对照保留为全图、逐窗重开、逐窗共享句柄、外包窗口。96 次主对照和 36 次按块诊断通过。重叠查询中，强制按块让 .13 的应用层读取调用从 192 次降至 32 次，worker 用时从约 1,036 ms 变为 1,041 ms。该案例的返回应用字节约从 1.49 MB 增到 35.16 MB，主要开销仍是几何准备。块触及计数由请求坐标计算，应用逻辑读取量包括返回的像元与掩膜。实际磁盘字节和物理解码次数尚无记录。固定块流式无稳定总耗时优势。 [四基线](../../results/v15/raw/cube_execution_20261204T143053Z/summary.json) · [块流式消融](../../results/v15/raw/cube_execution_block_20261204T143336Z/summary.json)

## 正式 API 对照与吞吐

正式服务用同一批已登记的 D0-M 和 D2 资产比较完整重算、直接读取已发布结果、已有时相取回加新增时相重算。三个方法的统计哈希与既有验收相同。4 个资产布置组合各跑 15 次。同一个正式 API 在 D2 双 worker 上中位数分别为 397.3、45.2、221.3 ms，worker 读调用分别为 92、0、22。用相同冻结 D2 查询做并发测试，每组五轮。单请求时直接取已发布结果约 20.76 次/秒，重算约 2.49 次/秒。并发度 4 时分别约 15.53 和 2.55 次/秒。并发结果限于同一查询的短批次。正式 API 与 SSH 联合复用实验采用的输入、响应内容和传输方式不同，两批数据各自计算加速比。 [正式 API 结果](../../results/v15/raw/cube_formal_facts_repeated_20261204T155459Z.jsonl)

## 目录和像元后端

从正式目录的 177 条资产记录扩展出 1 万、10 万资产，分别用 PostgreSQL 复合索引和排序 Parquet 文件执行同谓词查找。初始 1 万和 10 万分别追加 500 与 5,000 条新时相记录。各查询采用相同 Python 筛选结果验真。PyArrow、DuckDB 及 DuckDB 独立复跑各通过 740 次。以下为国内镜像安装的 DuckDB 1.3.2 对照。PostgreSQL 16.10 经 Unix socket 和 SSH 访问 .13，DuckDB 在 .16 进程内执行。目录用临时表或两个本地文件。写入时长不含跨进程提交、并发写和生产持久化开销。

| 10 万资产，另追加 5,000 条 | PostgreSQL | DuckDB / Parquet |
|---|---:|---:|
| 点查 P50 / P95 | 1.79 / 4.98 ms | 5.69 / 6.89 ms |
| 区域过滤 P50 / P95 | 3.45 / 4.57 ms | 12.13 / 13.81 ms |
| 广域批查 P50 / P95 | 248.45 / 350.33 ms | 54.26 / 68.36 ms |
| 已追加时相查询 P50 | 117.19 ms | 18.19 ms |
| 追加操作，含索引更新及分析或文件落盘 | 116.59 ms | 10.28 ms |
| 同批目录字节 | 10,272,768 B | 377,956 B |

目录结果支持以 PostgreSQL 处理在线点查和版本管理，Parquet 更适合冻结快照和大批次筛选。目录计时包含把匹配资产 ID 和字段全部返回给 Python。广域结果的差异同时受处理路径和连接方式影响。初始预装 DuckDB 导入失败并留存日志，后续使用国内镜像安装兼容版完成测试。 [DuckDB 主批次](../../results/v15/raw/cube_catalog_duckdb_20261204T153544Z/summary.json) · [DuckDB 复跑](../../results/v15/raw/cube_catalog_20261204T153658Z/summary.json) · [PyArrow 对照](../../results/v15/raw/cube_catalog_arrow_20261204T153324Z/summary.json) · [首次导入失败](../../results/v15/raw/cube_catalog_20261204T151740Z/import-failure.log)

四张同布局的真实 COG 对应两日期和两变量。以原始 COG 为独立像元和掩膜参考，比较 256 分块的 COG 和 Zarr v3。Zarr 空间子块 256×256，分片大小 1024×1024，每片含同一时相的两变量，有效性写入独立数组。两种格式使用级别 6 的无损压缩。30 次读取的像元和掩膜哈希全相同。以下为 .16 本地文件计时。首次转换和追加各计一次，窗口查询各五次。

| 时序存储实验 | 原 COG | COG 256 | 分片 Zarr |
|---|---:|---:|---:|
| 单时相单变量 3 窗，中位数 | 13.72 ms | 7.62 ms | 52.81 ms |
| 两时相两变量 48 窗，中位数 | 128.63 ms | 79.67 ms | 2,580.05 ms |
| 首次建库 | 原文件 | 12.91 秒 | 50.62 秒 |
| 追加一时相 | 原文件 | 8.55 秒 | 37.06 秒 |
| 追加后格式字节 | 读取源资产 | 387,910,620 B | 388,941,782 B |

当前窗口负载选择 COG 256 继续研究，后端接口保留替换能力。结果对应 Python Zarr 3.1.3 与 Rasterio/GDAL 的具体读取实现、分片设置和本地文件。不同时间分块、远程存储和对象请求成本仍需专门评估。此前未分片实验保留了 NoData 样本和有有效像元样本，ZSTD 编码失败也记录在计划。分片试验的首次启动缺少本机冻结清单，核对源哈希后补齐。第二次启动缺少输出根目录，修正后完成。 [分片 Zarr 对照](../../results/v15/raw/cube_temporal_storage_20261204T154831Z.json)

## 论文表述

> 在 .16 协调、.13 和 .14 执行的两组真实 Landsat 实验中，遇到同布局的新增变量或资产替换时，相对每轮最快的单项复用方法，联合复用的配对中位加速比为 1.44–1.77 倍。含同布局资产的时相追加案例为 1.61 倍，新布局追加约 1.01 倍。首次查询和范围变更无复用收益。

该表述对应实验级完整请求。正式 HTTP API 的收益单独报告。论文的提速主张来自两组真实影像的布局复用及失效消融。固定块流式和通用文件格式优势目前只有条件性或负结果。相关论文的基线、指标与可引用数字见 [论文评测口径](PAPER_EVALUATION_PROTOCOL.md)。

## 复现

在 .16 执行。环境使用现有 SSH 公钥连接、正式 PostgreSQL 连接和正式 API 授权，与两台 worker 上已经存在的冻结影像及 Python 依赖。四组简单基线、未分片存储和块消融的命令见 [实验计划](../../../遥感数据立方体研究目标与三节点实验计划.md)。

```bash
cd /home/liyajun/projects/cube_research/dggs_adaptive_access
platform=/home/liyajun/projects/sand_platform
set -a
source "$platform/.env"
set +a
python_bin="$platform/.venv/bin/python"
run=$(date -u +%Y%m%dT%H%M%SZ)
raw=results/v15/raw
initial=manifests/v15/cube_execution_d2_initial.json
holdout=manifests/v15/cube_reuse_d2_holdout.json
"$python_bin" -B scripts/profile_cube_reuse.py --manifest "$initial" \
  --out "$raw/cube_reuse_multigrid_$run" --other-grids --coordinator-hits
"$python_bin" -B scripts/profile_cube_reuse.py --manifest "$initial" \
  --out "$raw/cube_reuse_versions_$run" --version-probe --coordinator-hits --repeats 5
"$python_bin" -B scripts/profile_cube_reuse.py --manifest "$holdout" \
  --out "$raw/cube_reuse_holdout_$run" --version-probe --coordinator-hits --repeats 5
"$python_bin" -B scripts/profile_formal_fact_reuse.py \
  --formal-run "$raw/factorized_formal_postgresql_20261204T085730Z.json" \
  --out "$raw/cube_formal_facts_repeated_$run.jsonl"
"$python_bin" -B scripts/profile_cube_catalog_backends.py --out "$raw/cube_catalog_arrow_$run"

deps=$(mktemp -d)
"$python_bin" -m pip install --index-url https://mirrors.aliyun.com/pypi/simple \
  --target "$deps" --no-deps duckdb==1.3.2 zarr==3.1.3 numcodecs==0.16.3 \
  donfig==0.8.1.post1 crc32c==2.8
PYTHONPATH="$deps" OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 \
  "$python_bin" -B scripts/profile_cube_catalog_backends.py --parquet-engine duckdb \
  --out "$raw/cube_catalog_duckdb_$run"
PYTHONPATH="$deps:$platform/packages/sandcube/src" OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 \
  "$python_bin" -B scripts/profile_cube_temporal_storage.py \
  --manifest manifests/v15/queries/indexed_read_D2.json \
  --out "$raw/cube_temporal_storage_$run.json"
```
