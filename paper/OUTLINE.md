# 期刊稿提纲与贡献声明（M6 草案）

- 项目：`cube_research` / 方法应用类（M）
- 阶段：M6（论文写作与应用价值），本文件只是**提纲与主张草案**，不代表阶段通过
- 依据：`thesis/` 中文全文、`docs/实验记录.md` E01–E32、`dggs_adaptive_access/results/v15/raw/`
- 目标期刊与语言：**AUTHOR_INPUT_NEEDED**（下面按英文方法/系统类论文假设）

## 1. 一句话贡献声明

**English (paper-ready):**

> We show that treating the strict native spatial layout—not the DGGS cell—as the unit of geometric sharing, and separating content/region versions from geometry, yields a DGGS-organized cube that preserves native pixels, supports incremental registration, and makes every reuse decision auditable; on frozen inputs we quantify where layout sharing and versioned statistics pay off and where they do not.

**中文对照：**

> 本文表明：把“严格原生空间布局”而非 DGGS 单元作为几何共享单位，并把内容版本、区域版本与几何分离，可以在保留原生像元的条件下得到可增量登记、且每次复用都可审计的 DGGS 立方体；在冻结输入上给出布局共享与版本化统计各自有效与失效的边界。

要点：主张的是**组织单位与复用条件**，不是“首个 DGGS 立方体”，也不是“普遍加速”。

## 2. 题目候选（3 个）

1. *Preserving native pixels in a DGGS-organized remote sensing cube: strict-layout sharing, plan compilation, and versioned reuse*
2. *Layout-first access to native-pixel cubes over discrete global grids*
3. *When does reuse pay off? A measurement study of DGGS-organized native-pixel cubes*

第 3 个偏 measurement study，适合结果以边界为主的稿；第 1 个最稳。

## 3. 摘要骨架（六步，不填未核实数字）

| 步 | 内容 | 证据 |
|---|---|---|
| 问题 | 多传感器/多时相影像保留原生投影与分块，跨数据集访问缺少统一空间维 | 绪论 |
| 缺口 | 现有立方体把观测重采样到目标网格或 DGGS 单元，原生窗口与版本语义丢失 | 背景第 1、5 节 |
| 方法 | 严格布局共享；布局优先索引；平面/分组计划；几何键与统计键分离 | 第 3 章 |
| 验证 | 冻结 Landsat + 合成目录；隔离三节点；同输出核验先于计时 | 第 4 章 |
| 结果 | 方向性结论 + 中位数 + 自助 CI（见 `stats/PAIRED_CI.md`） | E19–E32 |
| 边界 | 单一拓扑、技术重复、exactextract 首算更快、同 ID 编辑仍失效 | 结论第 2 节 |

## 4. 章节提纲（按 9,000 词英文稿估）

| 节 | 词数 | 内容 | 来源 | 关键图表 |
|---|---:|---|---|---|
| 1 Introduction | 1,200 | 原生像元与统一空间维的矛盾；三个 RQ；贡献句 | 绪论 | — |
| 2 Related work | 1,700 | 按输出语义组织：物化网格 / 按需网格 / DGGS 表示 / 原生栅格统计；定位段 | 背景第 1–5 节 + `POSITIONING.md` | T1 |
| 3 Model | 1,700 | 严格布局等价；窗口与物理分块；两级筛选；平面/分组计划；几何键 vs 统计键 | 第 3 章 | F1（需批准）、F2 |
| 4 Implementation | 800 | 协调器/worker、PostgreSQL、COG、版本发布事务 | 第 4.1 节 | T3 |
| 5 Evaluation | 2,300 | 设计、数据集、计时边界；构建、定位、读算、版本四组结果；负结果单列 | 第 4 章 | F3、F4、F5 |
| 6 Discussion | 800 | 何时复用有效；与 gdalcubes/ODC 的不可比性；效度威胁 | 第 5 章 | — |
| 7 Conclusion | 300 | 回答三问，不引入新证据 | 第 5 章 | — |

## 5. 主张—证据账本（claim ledger）

| # | 主张 | 证据 | 允许的强度 | 禁止写法 |
|---|---|---|---|---|
| C1 | 严格布局共享减少重复窗口与定位工作 | E03/E20/E21；D2 四类输入 1.19–1.95×，查询级 CI 见 CSV | 冻结目录上的配对描述 | “普遍 2×”“任意目录可外推” |
| C2 | 因子化计划主要减少响应体，不普遍降低 HTTP 延迟 | E19；宽空间 31.53× 字节，延迟 1.027× [1.008, 1.045] | 响应体缩减成立；延迟仅固定请求 | “端到端加速 31×” |
| C3 | 增量登记复用已有布局，终态与全量重建一致 | E24/E25/E26；14.17×/4.24×、1.81×、11.98×/10.54× | 隔离或内存环境、含首查 | “线上增量快 N 倍” |
| C4 | 窗口持久化不自动摊销；批量查窗在固定负载下有效 | E29/E31；2.78× [2.49, 3.03]、2.44× [2.34, 2.77] | 特定负载与实验开关 | “持久窗口总是更快” |
| C5 | 几何与统计可分离复用，但同 ID 编辑仍返回旧权重 | E12/E28/E30 | 新 ID/隔离防护成立；同 ID 为**已知缺陷** | “版本复用已全部正确” |
| C6 | 分数面积统计与 exactextract 数值一致；首算更慢 | E27/E32；6 组 5.53–7.39×，总体 6.52× [6.36, 6.85] | 固定软件栈与输入 | “本方法统计更快” |

## 6. 图表计划（按 SCI-Skills 图件门槛）

| 编号 | 类型 | 内容 | 状态/门槛 |
|---|---|---|---|
| T1 | 表 | 相关工作按输出语义对照（7 行，改自论文表） | 已有，需英文化 |
| T2 | 表 | 主结果配对效应量与 95% CI | **已生成**：`stats/PAPER_TABLE.md` |
| T3 | 表 | 实验编号、输入、n、拓扑 | 由 `stats/provenance.json` 与清单生成 |
| F1 | EXPLANATORY | 模型总览 + 模块拆图 | **需作者确认图位与拆图后再画** |
| F2 | RESULT | 布局共享窗口/定位（现有 `location-layout-sharing.pdf`） | 真实数据已核验，可复用 |
| F3 | RESULT | 窗口目录与缺失推导（现有 `location-window-behavior.pdf`） | 真实数据已核验，可复用 |
| F4 | RESULT | 增量构建配对分布（E24/E25/E26） | 需从 raw 重绘，走结果图门槛 |
| F5 | RESULT | exactextract 首算负结果（E32） | 需从 raw 重绘 |

两幅 AI 生成的 PNG（`sunburst-*.png`）只能作 `EXPLANATORY` 示意，图注必须写明“生成示意图，非测量结果”；不得进入结果面板。

## 7. 文献扩充计划（17 → 45–60）

不虚构条目，只列检索簇：

1. DGGS 标准与实现：OGC DGGS 抽象规范、H3/S2/rHEALPix 文档（已有 3 条）。
2. 立方体系统：gdalcubes、AGDC/ODC、xarray 生态（已有 2 条，需补 ODC 原始文献）。
3. 原生栅格访问：COG 规范、Zarr 分片、Raptor、exactextract、xagg（已有 4 条）。
4. 版本化与物化视图：Gupta & Mumick（已有），补数据版本/血缘 2–3 条。
5. 基准方法学：Dusella 等（已有），补系统评测与可复现性 3–5 条。
6. 应用背景：Landsat ARD、雪/植被指数案例 3–5 条。

## 8. 审稿风险登记

| 风险 | 严重度 | 最小修复 |
|---|---|---|
| 贡献被判 incremental integration | 高 | 用 C1/C5 的“单位与条件”主张替代“系统集成”；引言与讨论各一段定位 |
| 无 gdalcubes/ODC 实测 | 高 | 先给不可比论证 + 公平对照协议（`POSITIONING.md` 第 3 节）；有条件再补一轮 |
| 统计只有中位数 | 中 | 已补自助 CI 与符号检验；正文明确技术重复 |
| 可获取性 | 高 | 仓库公开范围、LICENSE、依赖锁定、数据声明（M7 前完成） |
| 同 ID 编辑缺陷被忽略 | 中 | 作为 limitation 明写，勿等审稿人发现 |
| 文献 17 条 | 中 | 按第 7 节扩充到 45+ |

## 9. 本阶段结论

- M6 产物状态：**提纲与主张草案完成（PROVISIONAL）**，英文正文未开始。
- 可否进入预审：可以，但先补齐目标期刊、公开范围与外部基线决策。
- 未通过项：英文稿、T1 英文化、F1/F4/F5 渲染与图位批准。
