# 基线实现与实验执行规划（基于 V1.1 实验计划）

> 本文保留 V1.1 阶段的实验设计。现行路线和新增结果见 [研究路线](../../docs/研究路线.md) 与 [实验记录](../../docs/实验记录.md)。

> 范围：先把 B0、B1、B9、B10、B2、B3、B4、B11、B5 做正确，再实现 B6 与 Ours，
> 完成 E0 预实验；E1–E7 在 E0 通过分级验收后再展开。B3+、B7、B8 为增强/探索项，不阻塞主线。

## 0. 环境与数据盘点（已核实）

| 项 | slave01 / 10.136.1.13 | slave02 / 10.136.1.14 |
|---|---|---|
| CPU / RAM | 64 逻辑核 / 251 GiB | 同左 |
| 根分区 | 1.1 TiB，可用 ~748 GiB | 1.1 TiB，可用 ~484 GiB |
| OS | Ubuntu 20.04.6（kernel 5.15） | 同左 |
| 项目 Python | 3.12.14（uv venv） | 同左（本脚本按需创建） |
| GDAL / rasterio | 3.12.2 / 1.5.2 | 同左 |
| h3 / shapely / pyproj | 4.5.1 / 2.2.0 / 3.8.0 | 同左 |
| SSH | `sshpass` 可用；node14 可免密口令登录 | — |
| 节点间 RTT | ~0.25 ms（同交换机） | 同左 |
| 共享文件系统 | 无（`/mnt/sandfs` 为空） | 同左 |

已有工作：`~/cube-store-test` 是另一条研究线（格网事实存储），其 venv/依赖可参考，
**不复用其数据与结论**；`~/cube_exp_round*` 为历史实验目录，只读，不覆盖。

可用真实数据：目前未在 home 下发现覆盖科尔沁的完整年度 TIFF 产品；现有 `scene_*.tif`
均为历史合成数据。因此本阶段按计划使用 **rasterio 生成的大规模 mock 数据**：

- 2×2 景，4096×4096，30 m，EPSG:32652，512 px 重叠；4 种纹理（gradient/noise/constant/gradient）。
- 3 个年份（2000/2010/2020）× 3 个变量（NDVI/TGSI/Albedo）= 36 个 COG，512 block，DEFLATE，约 0.95 GiB。
- 像素值为 `row*width+col` 斜坡（gradient）或固定/伪随机值，可逐窗口校验映射正确性。
- AOI 为镶嵌范围中心 76% 的矩形，H3 r8 覆盖约 5.5 万格；查询规模 10/50/100。

真实 D1/D2 数据接入时，只需替换 `data/cog` 与 `assets.csv`，映射/查询/基线代码不变；
`mock` 命令不参与真实数据流程。

## 1. 分层基线矩阵与实现状态

| 编号 | 方法 | 实现位置 | 状态 | 说明 |
|---|---|---|---|---|
| B0 | 整景读取后裁切 | `methods.py: run_method("B0")` | 已实现 | 每批每资产整景读一次；用于 oracle 交叉检查与低覆盖率上界 |
| B1 | 实体格网剖分 | `physical.py` | 已实现（子集） | 逐 cell 写无损 COG，记录存储/读取；主实验按 30 格样本 |
| B9 | 清单线性扫描 | `benchmark.py: retrieval_benchmark` | 已实现 | 时间/变量过滤 + footprint 遍历 |
| B10 | 逐请求独立 open/read/close | `methods.py` + `reader.py: read_fresh` | 已实现 | 不人为禁用 GDAL 缓存；句柄开销单列 |
| B2 | STRtree 足迹索引 + 标准窗口读 | `benchmark.py: retrieval_benchmark` | 已实现（检索） | 与 B3 使用相同窗口读取后端 |
| B3 | DGGS 映射 + 独立窗口读 | `methods.py` | 已实现 | 核心对照；oracle 即 B3 |
| B4 | 每资产全局 MBR | `methods.py` (`mbr`) | 已实现 | 过度合并/读放大上界 |
| B11 | 固定 k 分组 MBR | `methods.py` (`batch_mbr`) | 已实现 | k=8，校准集可选；确定性排序 |
| B5 | 固定面积比邻接合并 | `methods.py` (`threshold`) | 已实现 | ratio=1.25，校准集可选 |
| B6 | 唯一物理块去重 + 重构 | `methods.py` (`block`) | 已实现 | 与 Ours 共享执行器 |
| Ours | DGGS-AA | `planner.py` (`adaptive`) | 已实现 v0 | 三种候选计划按校准模型选择，含内存约束与规划计时 |
| B3+ | GDAL 调优 | — | 未实现 | 等 E0/远程环境稳定后再做 |
| B7 | gdalcubes | — | 未实现 | 仅规则立方体、语义可对齐时尝试 |
| B8 | VirtualiZarr/fsspec | — | 未实现 | 需要真实字节区间后端，后置 |

### 1.1 统一语义

- `S1`：每个 `(cell, asset, band)` 返回**原生窗口数组 + 掩膜**。所有方法输出必须逐元素一致。
- 精确掩膜：cell 多边形投影到资产 CRS 后，以像素中心规则 `rasterize(all_touched=False)`；
  不做中心点覆盖的近似。
- 资产选择：同一 cell 可能命中多景，按 `(cell, year, variable)` 确定性选一个资产；
  跨景重叠作为后续 E1/E6 场景。

### 1.2 正确性 Oracle

1. 每批查询先用 B3 读取全部请求，作为 oracle（同窗口、同 mask、同 dtype）。
2. 各方法输出按 `req_id` 排序，比较 shape、dtype、值（`np.array_equal`）与 mask。
3. 聚合 `output_hash = sha256(req_id, dtype, shape, values, mask)`，写入测量表。
4. 任一方法不一致即标记 `status=incorrect`，不进入性能汇总（但保留原始行）。
5. 单元测试另用独立手工构造的窗口/块/像素中心包含判断交叉验证（`tests/`）。

### 1.3 指标与日志

每次运行写入 `results/raw/measurements_<run_id>.csv|parquet`，字段按计划 §11.2：
`total_ms/index_ms/plan_ms/open_ms/read_ms/reconstruct_ms/mask_ms`、
`logical_read_calls/required_unique_blocks/planned_blocks`、
`estimated_decode_bytes/required_valid_pixel_bytes`、
`local_read_bytes/local_rchar_bytes/peak_rss_bytes/correctness_pass/output_hash`。
不可观测字段（HTTP、解码耗时）保留 null，不用 0 代替。
`results/raw/run_<run_id>.json` 记录配置哈希、数据/查询清单哈希、依赖版本、主机与负载。

## 2. 方法实现细节

### 2.1 映射与块索引

```
cell --(pyproj)--> 资产 CRS 多边形 --(逆仿射, floor/ceil)--> 保守窗口 [r0,r1)×[c0,c1)
B(window) = { (br,bc) | br∈[r0//bh,(r1-1)//bh], bc∈[c0//bw,(c1-1)//bw] }
decode_estimate = Σ area(block ∩ raster)
```
边界块裁剪到影像范围；空窗口直接返回；分类产品禁用双线性（后续 S2）。

### 2.2 成本模型

```
T_hat = a·N_calls + b·V_decoded + c·V_read    (候选计划间 V_output 相同，故略去)
```
- 特征取自**计划**：`N_calls` 为实际 read 次数；`V_decoded` 为计划块面积；
  `V_read` 为计划实际读入（含合并窗口额外像元）面积；
- 在独立校准集（每个 scenario/size 的 batch 0）上测 B3/B4/B5/B6/B11，3 次重复取中位，
  鲁棒最小二乘（剔除 >3 MAD）拟合；
- 输出像元数在**同一查询的各候选计划间是常数**，加入模型会与 `N_calls` 共线并导致系数爆炸
  （实测 a=0、c=0.037 ms/px、RMSE 2306 ms），因此从拟合中剔除；
- 保存系数、样本数、RMSE；测试集不重新拟合；
- 已知偏差：本地 GDAL 块缓存使 B3 的重复窗口读比模型假设便宜，模型系统性高估 B3；
  E4 需按环境校准（本地/远程分别拟合），报告预测误差与选择 regret。
- 规划开销保护：当窗口共享块比例 < 0.5（近似离散负载）时不构造贪心候选，
  只在“独立窗口 / 块去重”中选择，避免为无收益查询支付规划时间。

### 2.3 Ours v0

1. 按 `(asset, band)` 分组；
2. 候选一：每请求独立窗口；
3. 候选二：唯一块去重（B6 等价）；
4. 候选三：共享块/邻接块候选上的贪心合并（带版本堆、缓存 decode、内存上限）；
5. 选预测成本最低者执行；`plan_ms` 与候选成本写入 `plan_notes`；
6. 合并后按 request 精确裁回，mask 与值逐元素校验。

不做全局最优声明；候选数、堆操作、规划耗时均记录。

## 3. E0 执行与验收

### 3.1 当前 E0 配置

- 场景：continuous / clustered / scattered / repeated（Q5 的重复子集）；
- 规模：10 / 50 / 100；每场景 3 个独立 batch（batch 0 校准，其余测试）；
- 环境：本地 SSD，单线程，GDAL_CACHEMAX=32 MiB，内存预算 256 MiB；
- 缓存：每次方法运行前对本查询 COG 执行 `posix_fadvise(DONTNEED)`（近似进程冷缓存）；
- 重复：3 次，按 query batch 取中位；方法顺序每重复随机化。

### 3.2 验收口径（研发门槛，不是论文结论）

- **必须**：全部正确性通过；同一查询、同一输出、同一资源口径。
- **基础通过**：至少一种有意义负载相对 B3 或 B5/B11 有可重复端到端改善（参考 10%），
  或显著降低读取字节/请求且耗时不明显恶化。
- **增强通过**：至少一种代表场景相对 B6 或 B3+ 有可解释收益；未达到则如实报告 B6 优势场景。
- **继续条件**：正确性通过且常规对照有实用价值；若仅领先 B0/B10，先诊断再决定。

### 3.3 产物

`reports/pilot.md`、`reports/pilot_decision.md`、`reports/pilot_correctness.json`、
`results/summaries/summary.csv`、`results/summaries/resource_summary.csv`、
`results/summaries/pilot_results.parquet`、`results/calibration/calibration.json`。

> **2026-12-01 更新（按用户要求）**：分布式拓扑改为 **10.136.1.13 / 10.136.1.14 两个 worker
> + 10.136.1.16 协调器**。协调器不持有分片，只保留 catalog/query/校准与 oracle 副本；
> 详见 `docs/DISTRIBUTED_DESIGN.md`，下文两节点描述保留为早期方案记录。

## 4. 两节点分工（早期方案，已被三节点取代）

节点同构、无共享盘，采用“代码 rsync + 数据确定性生成 + 查询分片”：

1. `scripts/run_two_node.sh` 将 `src/configs/tests/scripts` rsync 到 node14；
2. node14 创建 uv venv 并安装依赖（阿里云镜像）；
3. 两端各自执行 `mock` / `prepare`，比较 `data/inventory/mock_manifest.json` 的逐文件 sha256
   （确定性生成，理论上完全一致；不一致则停止）；
4. 校准在 node13 完成，`results/calibration/calibration.json` 复制到 node14，保证同一模型；
5. 测试查询按 `--shard 0/1 --shards 2` 分片，两端并行；
6. node14 的 `measurements_*.csv` 拉回 node13，`summary` 合并；按 query_id 配对汇总，
   不把节点差异当算法差异（同配置、同数据、同查询）。

注意：
- 不在共享主机上修改全局网络/缓存设置；
- 两端结果各自带 `hostname`、`config_hash`、`data_manifest_sha256`，汇总时校验一致；
- 若两端数据 manifest 不一致，先修数据再跑，不合并结果。

## 5. 后续排期（在 E0 通过后）

| 阶段 | 工作 | 关键产物 |
|---|---|---|
| E0 后 | 修参数/候选；补 B1 全量小样本；B3+ 试一档 | 修订 pilot 报告 |
| E1 | B1/B9/B2/B3/DGGS 入库、存储、索引延迟 | `reports/e1.md`、存储/索引图表 |
| E2 | 批量访问主实验，规模 10–500，30+ batch | `reports/e2.md` |
| E3 | 块大小 128/256/512/1024 × H3 6/7/8 代表负载 | 热力图 |
| E4 | 远程 HTTP Range 服务（node14 提供 COG），RTT/带宽 6 组合 | 环境切换图、预测误差 |
| E5 | 消融 A0–A6、内存/候选上限敏感性 | 消融表 |
| E6 | 资产/时间/变量扩展，边界与失败 | 扩展曲线 |
| E7 | 真实科尔沁 D1/D2（需用户提供） | 应用准备耗时与一致性 |

远程实验的最小实现：在 node14 用 Range-capable HTTP 服务暴露 `data/cog`，node13 通过
`/vsicurl/http://10.136.1.14:PORT/...` 读取；用独立 HTTP 日志记录 Range/206/响应字节；
用 `tc netem` 需 root，若不可用则用应用层延迟代理并明确其不等价于真实 WAN。

## 6. 风险与决策点

| 现象 | 处理 |
|---|---|
| B3 与 Ours 几乎相同 | 检查 GDAL 块缓存/页缓存；若冷缓存仍无差异，收缩“重复读取优化”主张 |
| B6 更快 | 把 B6 作为默认候选；Ours 只在自适应选择/远程字节区间场景保留增量价值 |
| 合并减少调用但增加传输 | 用真实块字节与请求成本重估；限制合并跨度；报告退化场景 |
| 规划过慢（n=100 时 >10 ms） | 限制候选、按块分区、记录潜在损失；必要时只对连续/聚簇启用贪心 |
| 远程 206 不可观测 | 先修服务/日志，禁止用逻辑 read 代替物理请求 |
| 边界像元不一致 | 保守候选 + 精确求交 + 统一 mask/舍入规则；停止性能测试先修正确性 |
| 找不到真实数据 | 用合成数据完成方法/工程验收；E7 标注未验证，不声称应用结论 |

## 7. 本轮交付清单

- [x] 独立项目目录与配置、测试、实验日志
- [x] 确定性 mock COG 数据集与 manifest
- [x] H3 映射、精确 mask、块索引
- [x] B0/B1/B9/B10/B2/B3/B4/B11/B5/B6/Ours 可运行
- [x] 正确性 Oracle 与 pytest
- [x] E0 测量表、校准、`pilot.md` / `pilot_decision.md`
- [x] 两节点分片脚本
- [ ] 真实 D1/D2、B3+、B7/B8、远程 Range（后续）
