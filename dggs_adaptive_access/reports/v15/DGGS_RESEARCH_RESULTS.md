# DGGS 遥感时空数据立方体研究成果与工程验收

研究仓位于 `10.136.1.13:~/projects/cube_research/dggs_adaptive_access`。实验以 D0-M、D0-L 的合成多时相 COG 和 D2 的真实遥感 COG 为主要读取数据。10k、100k 目录用于索引对照。正式系统运行于 `.16:8101`，由 `.13`、`.14` 的 worker 读取各自的本地 COG。

## 1. 基于 DGGS 和空间布局共享的逻辑数据立方体

空间布局以 CRS、完整仿射参数和影像尺寸识别。资产版本、时相、变量、物理块布局和有效性随资产处理。相同几何布局共享格网到原生窗口的映射。D0-M、D0-L、D2 的共享窗口 Parquet 分别是逐资产方案的 1/69.76、1/65.90、1/3.42。该比较固定字段、压缩算法和行组大小，度量窗口元数据。影像使用 COG 保存，正式系统使用 PostgreSQL 管理资产、布局、窗口和统计结果。 [窗口实际存储量](WINDOW_STORAGE_PARQUET.md) [正式 PostgreSQL 验收](POSTGRESQL_FORMAL.md)

留出最后一年后加入该年资产。D0-M 的 144 张和 D0-L 的 576 张全部复用已有布局。D2 的 60 张中有 9 张复用，另形成 14 套严格空间布局。四套目录共通过 256 项独立筛选对照。D2 的目录和联合 postings 增量更新时间为 10.32 ms，重建为 21.99 ms，均为五次中位数。新空间布局的覆盖和窗口构建需要另行计时。 [新增时相报告](TEMPORAL_APPEND_AND_FORMAL.md)

首次 72 次窗口与像元抽检沿用原始结果。扩展到 288 次后，窗口和布局均一致，同一边界像元在两张资产中出现投影多边形对照差异。像元中心距离投影边缘约 1.8 mm，以 H3 点归属独立核对后与生产掩膜一致。 [原始抽检](../../results/v15/raw/layout_storage_20261204T060804Z.json) [扩展审计](../../results/v15/raw/layout_storage_goal_20261204T062522Z.json) [边界复核](../../results/v15/raw/layout_storage_goal_20261204T062522Z_boundary.json)

## 2. 面向多尺度、多时相的布局适配索引

格网覆盖关联共享布局，布局内使用时间×变量联合 postings 定位实际资产。索引支持混合层级，提供唯一资产、逐格关联、分组窗口计划三种输出。对照 I5 布局 STRtree、I7 固定层倒排和标准 compact。10k S2、100k S2 和真实 D2 H3 合计 1,248 次查询、方法和输出组合与独立参考一致。首轮 S2 候选覆盖漏掉的 3 个格网与布局关联已记录，由同一几何规则复测。 [布局索引报告与复现命令](LAYOUT_INDEX_PAIRED.md)

100k 的区间索引约 2.90 MB，标准 compact 约 13.59 MB，索引独有字节下降约 79%。100k 三种输出的 P50 均高于 I7 和 compact。本轮区间索引的工程价值是压缩空间索引与直接生成分组计划。正式系统采用 I5 及 H3 窗口，任意 AOI 继续走精确几何相交。旧 AHDI 摘要在稳定负载上约改善 1–2%，低于既有 10% 门槛，空间负载漂移后摘要命中降为零。 [索引评估](LAYOUT_INDEX_PAIRED.md) [AHDI 摘要与漂移记录](EXPERIMENT_RESULTS.md)

## 3. 多维因子化访问计划

从匹配布局、格网窗口和时相资产直接构建分组计划。读取器按资产消费共享窗口，逐资产应用掩膜。N10 使用含重复请求的 H3 r8 冻结查询，覆盖多区域、多时相和多变量。混合层级由索引和正式系统实验验证。N10 用同一个 B6 读取器比较平面批处理、平面流式和直接因子化流式，按查询和重复配对。参考路径独立关联原始资产表和窗口表，再按原生窗口直接读取。哈希纳入资产与请求顺序、原生像元及有效掩膜。掩膜函数由两条路径共用，像元归属另由组织审计核查。

D0-M、D2、D0-L 合计 18 条查询、270 次实测，与 18 个参考结果逐条一致。固定 B6 时，所有查询的三种计划具有一致的数据读取调用、读取器像元字节、掩膜读调用和输出字节。因子化相对平面批处理的配对延迟中位数在 D0-M 下降 0.79%，在 D2 和 D0-L 分别上升 0.67%、0.36%。三套目录的峰值 RSS 配对中位数变化均小于 0.1%。贡献范围为计划分组和读取器直接消费。完整路径中，读取与掩膜阶段占总延迟的中位数为 77.26–94.11%。 [N10 配对结果](N10_N11_20261204T064312Z.md#n10-查询与读取)

## 4. 块感知自适应访问

V1.4 的真实 D2 E7 两类查询中，B3 耗时为 V2 的 8.92× 和 8.87×，B6 为 1.00× 和 1.03×。V1.4 E3 的 512、1024 像元块场景中，B6 分别用时 264.2、476.6 ms，V2 分别用时 276.2、644.0 ms。N10 中，V2 相对 B3 的延迟在 D2 和 D0-L 分别下降 10.91% 和 2.15%，在 D0-M 上升 3.82%。相对 B6 的配对延迟中位数在三套目录上均稍高，对应差值为 D0-M 2.26%、D2 0.25%、D0-L 0.52%。这些数值来自各自冻结负载和计时范围。 [V1.4 实验边界](../v14/EXPERIMENT_CONCLUSIONS.md) [N10 配对结果](N10_N11_20261204T064312Z.md#n10-查询与读取)

V3-window 与 B6-C 使用同样的查询内窗口到块映射缓存。V2 每个资产的成本估计和重构保留独立执行。三套目录各 6 条查询的预实验中，缓存让 V2 的块规划时间中位数减少 15.1–18.1%，也让 B6 减少 15.3–34.7%。N11 的 72 次完整查询全部通过参考校验。V3-window 相对 V2 的块规划时间下降 11.35%，总延迟下降 0.46%，相对 B6-C 的总延迟只下降 0.12%，六个案例中有三个同时快于两者。V2 全部块规划占总时间的案例中位数最高为 2.20%，低于方案中 10% 的可复用规划门槛。V3-window 归档为预实验。 [复用微基准](TEMPORAL_APPEND_AND_FORMAL.md) [N11 配对结果](N10_N11_20261204T064312Z.md#n11-窗口到块映射复用)

## 5. 正式的遥感时空数据立方体原型

复用已登记的 D0-M 和 D2 资产，从正式 API 执行检索、分组计划、真实读取和格网统计。8 个案例覆盖单 worker、双 worker、原生 H3 和混合层级 H3，共 24 次。分组计划展开与平面计划逐条相同，正式升级前后统计哈希一致，单、双 worker 按源资产对齐后结果一致。含 RPC 计时的复核再次完成 24 次、36 个 worker 调用。各案例三次端到端延迟的中位数为 323.45–583.00 ms。该批每个案例有 32 或 96 个请求，用于功能与时序验收。 [正式 API 复现](../../docs/FORMAL_FACTOR_PLAN_API.md) [RPC 计时](FORMAL_RPC_TIMING.md) [三节点存储原始记录](../../results/v15/raw/storage_formal_20261204T055212Z.json)

覆盖外补充用例中，两种计划在四个案例中返回相同的 32 条缺测记录，覆盖内的计划窗口逐条相同。正式批次使用 worker 本地 COG。HTTP Range 通过回环验证。V1.4 原生窗口 RPC 的 6 个归档批次提供独立 B6R 远程对照，每批 B3、B6、B6R 各 38 次通过。跨节点格网统计和远程原生窗口回传使用各自接口及其计量记录。 [缺测验收](../../results/v15/raw/factorized_formal_no_coverage_20261204T074910Z.json) [HTTP Range 原始记录](../../results/v15/raw/storage_20261204T053317Z.json) [B6R 证据](B6R_REMOTE_EVIDENCE.md)

PostgreSQL 迁移后复测原来的 8 个案例、24 次查询。分组计划、统计结果和单、双 worker 对照与迁移前一致。协调器的 177 条切片、1,153 条格网窗口和 64,477 条格网统计连同其余目录表均通过行数和内容哈希核验。 [迁移与三节点复测](POSTGRESQL_FORMAL.md)

## 复现与归档

在 `.13` 研究仓执行下列组织基线复核、测试和交付证据审计。新增时相、窗口存储量、索引、N10、N11 和正式 API 的复测命令位于上文各报告。每次复测使用独立输出名。

```bash
cd ~/projects/cube_research/dggs_adaptive_access
export PYTHONPATH=src PYTHONDONTWRITEBYTECODE=1 OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1
run=$(date -u +%Y%m%dT%H%M%SZ)
.venv/bin/python scripts/audit_layout_storage.py \
  data/cog_v14/D0_M data/cog_v14/D0_L data/real_v14/D2 \
  --out "results/v15/raw/layout_storage_recheck_$run.json"
.venv/bin/python -m pytest -q -p no:cacheprovider
.venv/bin/python scripts/audit_goal_artifacts.py --require-complete \
  --out "manifests/v15/goal_evidence_recheck_$run.json"
```

冻结查询位于 `manifests/v15/queries/`，配置位于 `configs/`，原始结果与汇总位于 `results/v15/raw/` 和 `results/v15/summaries/`。正式代码和专用测试快照位于 `archive/system_factorized_20261204/`。研究仓 35 项测试通过，正式平台回归 22 项通过。 [交付证据及 SHA-256 清单](../../manifests/v15/goal_evidence_final_20261204T064312Z.json)
