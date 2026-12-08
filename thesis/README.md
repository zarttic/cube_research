# 硕士论文整稿

[项目首页](../README.md) · [研究路线](../docs/研究路线.md) · [实验记录](../docs/实验记录.md)

《基于离散全球格网的遥感时空数据立方体构建与访问优化》包括中英文摘要、五章正文、实验复现附录及参考文献。使用通用中文硕士论文版式；正式提交前按学校模板替换封面、声明及版式，核验署名信息和数据共享权限。

| 文件 | 用途 |
|---|---|
| [thesis.tex](thesis.tex) · [thesis.pdf](thesis.pdf) | 整稿编译入口与 PDF |
| [thesis-abstract.tex](thesis-abstract.tex) | 中英文摘要和关键词 |
| [chapter-introduction.tex](chapter-introduction.tex) · [chapter-background.tex](chapter-background.tex) | 绪论、理论基础与相关工作 |
| [chapter-cube.tex](chapter-cube.tex) · [chapter-evaluation.tex](chapter-evaluation.tex) | 方法、原型、实验设计和结果 |
| [chapter-conclusion.tex](chapter-conclusion.tex) · [appendix-reproduction.tex](appendix-reproduction.tex) | 讨论与结论、实验归档与复现 |
| [chapter-preview.tex](chapter-preview.tex) · [chapter-preview.pdf](chapter-preview.pdf) | 仅编译方法与验证两章，保留其在整稿中的章节编号 |
| [references.bib](references.bib) | 参考文献 |
| [多时相叠层 PNG](figures/sunburst-temporal-stack.png) · [原生影像底纹 PNG](figures/sunburst-native-texture.png) | 两幅原始生成素材，用于构建部分的切片图和像元布局图 |
| [多格网与布局覆盖](location-spatial-example.pdf) · [布局共享定位对照](location-layout-sharing.pdf) · [查窗与窗口缺失](location-window-behavior.pdf) | PDF 矢量图，见 [绘图脚本](plot-location-results.py) |
| [formal-access.pdf](formal-access.pdf) · [plot-formal-access.py](plot-formal-access.py) | 前版正式统计接口图及脚本（已归档，未编入整稿） |

## 图表与实验对应

| 正文结果 | 冻结证据 |
|---|---|
| 窗口组织、真实布局覆盖与多格网定位 | [E03](../docs/实验记录.md#e03) · [E11](../docs/实验记录.md#e11) · [E20](../docs/实验记录.md#e20) |
| 内存增量构建、规模复测与三节点等量追加 | [E24](../docs/实验记录.md#e24) · [E25](../docs/实验记录.md#e25) · [E26](../docs/实验记录.md#e26) |
| 格网索引与时相维护 | [E21](../docs/实验记录.md#e21) |
| 正式 HTTP 定位和只读窗口诊断 | [E19](../docs/实验记录.md#e19) · [E22](../docs/实验记录.md#e22) |
| 工作节点执行、统计复用与版本发布 | [E10](../docs/实验记录.md#e10) · [E12](../docs/实验记录.md#e12) · [E14](../docs/实验记录.md#e14) · [E18](../docs/实验记录.md#e18) · [E23](../docs/实验记录.md#e23) |
| 外部统计基准、同边界首算、按需与批量查窗、范围失效边界 | [E27](../docs/实验记录.md#e27) · [E32](../docs/实验记录.md#e32) · [E28](../docs/实验记录.md#e28) · [E29](../docs/实验记录.md#e29) · [E30](../docs/实验记录.md#e30) · [E31](../docs/实验记录.md#e31) |

### 图件的冻结输入与复现边界

三张定位图由 `plot-location-results.py` 从归档结果绘制；`formal-access.pdf` 由 `plot-formal-access.py` 绘制但未编入整稿。多格网与布局覆盖图是真实数据的地理示意，不是定量性能结果：输入为 `../dggs_adaptive_access/archive/location_metadata_20261205.tar.gz` 的成员 `data/real_v14/D2/layouts.parquet`，以及 `../dggs_adaptive_access/results/v15/raw/cube_reuse_multigrid_20261204T153146Z/raw.jsonl`（E11）的首条记录。布局覆盖来自真实 D2 元数据；S2 与 rHEALPix 边界为冻结 WKB；H3 边界由冻结格网编码在绘图时重建，并非三套边界都来自序列化几何。

布局共享定位对照图对应 E20 的元数据同输出对照，读取 `../dggs_adaptive_access/results/v15/raw/location_shared_20261205T081031Z/{D2,D0_M,D0_L}.raw.jsonl`，不是 HTTP 或栅格执行。图中真实 D2 与合成 D0-M、D0-L 分列标注；90 个不同请求的 270 个四臂组和 1,080 条测量按输出哈希核验一致。

查窗与窗口缺失图读取 `../dggs_adaptive_access/results/v15/raw/location_catalog_20261205T081152Z/summary.json` 和 `../dggs_adaptive_access/results/v15/raw/location_window_state_20261205T082700Z/summary.json`，对应两个独立的 E22 只读规划回放，不是正式 HTTP 结果，也不是 E31。两个子图来自独立对照，柱高不应作为同一受控实验的绝对量比较。

早期 `formal-access.pdf` 读取 `../dggs_adaptive_access/results/v15/raw/cube_formal_facts_repeated_20261204T155459Z.jsonl`（E14），使用 60 条 `trial` 记录（四种数据集/部署组合 × 三种模式 × 五轮），绘制 `wall_ms` 与 worker 读取调用中位数，不是物理 I/O；该图已归档但未编入整稿。两幅 PNG 为生成示意，不是测量证据。

E32 的同边界首算数值来自[复跑输出](../dggs_adaptive_access/results/v15/raw/exactextract_matched_e32_20261207T125029Z/measurements/)与[冻结清单](../dggs_adaptive_access/manifests/v15/exactextract_matched_e32_20261207T125029Z.json)。E32 不新增图件。

输入完整性由 `../dggs_adaptive_access/manifests/v15/` 下的 `location_20261205.sha256`、`paper_experiments.sha256` 和 `thesis_supplement_20261207.sha256` 抽查核对。三张定位 PDF 已在 Python 3.12.14、Matplotlib 3.11.2 的现有 `sand_platform` 虚拟环境中于临时目录重绘两次，均与仓库文件经 `cmp` 和 SHA-256 核对为逐字节一致，图件未改；Matplotlib 3.10.9 下布局与现有 PDF 不同，复现需固定上述版本。`formal-access.pdf` 不在该核验范围，未作逐字节验证。

历史清单 `paper_experiments.sha256` 中的 `PAPER_EVALUATION_PROTOCOL.md` 与现版评测说明的摘要不同；保留原清单，不将该差异记作通过。其余条目通过校验；定位、E24、E25、E26–E31 及 E32 复跑清单分别完整通过。

## 编译与绘图

在本目录用含 `ctex`、`gbt7714`、TikZ 的 TeX Live 和 Noto CJK 字体编译。

```bash
latexmk -xelatex -halt-on-error -interaction=nonstopmode thesis.tex
latexmk -xelatex -halt-on-error -interaction=nonstopmode chapter-preview.tex
```

重绘使用 Matplotlib、Droid Sans Fallback 字体，以及本机已有的 H3、Shapely、pandas 和 PyArrow。脚本读取项目归档的元数据和冻结结果，保存三张矢量图。正式 API 与只读规划的复现入口见 [数据定位与索引补测](../docs/复现与运行.md#数据定位与索引补测)。

```bash
python plot-location-results.py
```

该命令会重绘并覆盖本目录下的三张定位 PDF，不是只校验模式；核对既有图件时应在独立临时目录运行。

### 概念图素材

两幅 PNG 由 Pixel API 的国内入口通过 `POST /v1/images/generations` 生成。请求模型为 `gpt-image-2.6-sunburst`，质量为 `high`，尺寸为 `3840×2160`。输出均为 3840×2160 的 24 位 RGB PNG。 [多时相叠层提示词](figure-prompts/temporal-stack.txt) · [像元布局底纹提示词](figure-prompts/native-texture.txt)

底纹和叠层展示假想遥感地貌。原生空间布局示意图用同一格网边界、半像元原点位移及边界点所在像元说明布局差异，标注在方法章 TeX 源码中。真实覆盖和实验结果按上表所列冻结证据绘制。
