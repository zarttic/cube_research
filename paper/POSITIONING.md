# 与 gdalcubes / ODC 的定位段（可直接改写入稿）

证据标签：外部系统能力依据 `thesis/references.bib` 所列文献（已核实到引用层面），**未在本机安装对照**（待核实）。本文自身数字来自 E19–E32 冻结结果。

## 1. 可直接使用的英文段落（Related Work 末尾）

> Target-grid cube systems and the native-pixel access layer answer different questions. gdalcubes constructs cubes on demand, but its output is defined on a target grid: source scenes are cropped, reprojected, and resampled at read time [appel2019gdalcubes]. AGDC/ODC-style archives materialize analysis-ready data on a common grid and expose them by product and slice [lewis2017agdc]. Both change the pixel grid, so an end-to-end timing comparison against our planner would compare different outputs and would conflate resampling with catalog and window work. DGGS-native routes make the grid explicit: Béjar et al. materialize rHEALPix cells before array processing [bejar2023dggs], and XDGGS exposes DGGS identifiers as array indices [kmoch2024xdggs]; these are complementary data models rather than competing access layers. The closest same-semantics comparison is at the zonal-statistics layer. Raptor and exactextract read native rasters directly [singla2020raptor, exactextract], and we use exactextract as a numerical and first-compute reference (E27, E32). We therefore position our contribution as an access and maintenance layer that keeps native pixels and makes reuse conditions explicit, and we compare it with same-output alternatives—asset-level spatial trees, on-demand window derivation, and full rebuild—rather than claiming end-to-end superiority over target-grid cube systems.

## 2. 中文说明（给作者，不进稿）

- 这段的作用是**先承认不可比，再给出可比层**，避免审稿人要求“跑 gdalcubes”。
- 关键措辞：`would compare different outputs`、`conflate resampling with catalog and window work`、`same-output alternatives`。
- 只主张到“访问与维护层”，不主张“比 ODC/gdalcubes 快”。

## 3. 如果审稿人坚持要外部基线：公平对照协议（提案，未执行）

| 臂 | 输出语义 | 计时边界 | 能回答什么 |
|---|---|---|---|
| A 本文 | 原生窗口 + 计划 | 请求到计划返回 | 目录/窗口/计划成本 |
| B gdalcubes | 目标网格像元 | 视图创建 + 读取到数组 | 按需重采样总成本 |
| B′ gdalcubes + 显式重采样回原生分辨率 | 近似原生像元 | 同 B，另计逆变换 | 仅作语义近似，不可宣称逐像元一致 |
| C 全量重建 | 原生窗口 + 计划 | 登记 + 首查 | 增量收益（已有 E24–E26） |

协议要求：

1. 先做**输出等价核验**：A 与 B 只在“同一目标网格、同一边界、同一掩膜”下比较像元值与统计量；不一致就不报时延。
2. 分开报告**构建/登记**与**查询**，不得把重采样成本藏进预处理。
3. 固定输入、缓存状态、软件版本；预热与文件缓存策略先声明。
4. 若只能做单机小规模，明确标注为“可行性对照”，不进入主结果表。
5. 任何“B 更快/更慢”的结论必须附输出差异度量（例如逐像元 MAE、有效像元数差异）。

## 4. 可主张 / 不可主张清单

| 可说 | 不可说 |
|---|---|
| gdalcubes 的输出定义在目标网格上（文献依据） | “gdalcubes 不支持原生窗口”作为实现缺陷 |
| 与目标网格系统做端到端时延比较会混淆重采样成本 | “本文比 gdalcubes 快 N 倍” |
| exactextract 在同边界首算中更快（E32 实测） | “本文统计实现更优” |
| XDGGS 与本文互补 | “XDGGS 不能做目录” |
| 本文与资产级空间树、按需推导、全量重建同输出可比 | “本文优于所有 DGGS 立方体” |

## 5. 与论文现有对比表的关系

`thesis/chapter-background.tex` 的表 `tab:related-comparison` 已按“输出语义 / 原生像元 / 更新单位 / 可比性”给出 7 行。投稿版建议：

1. 保留四列语义，删去“系统排名”式措辞；
2. 增加一列 `Compared in this paper?`，取值 `same-output baseline` / `semantic only` / `not executed`；
3. 把 exactextract 从“相关工作”移到“评测基线”，避免读者误以为它是完整立方体系统。

## 6. 待核实项

- gdalcubes 当前版本是否支持“只返回原生窗口”的模式：**待核实**（需查官方文档/源码，不应据旧论文推断）。
- ODC 的“数据集/切片”组织在不同部署中差异较大：**待核实**（引用原始文献与官方文档后再写具体断言）。
- 若后续补跑外部基线，需记录版本、安装方式与缓存状态，并回填到 `stats/provenance.json` 同类记录。
