# DGGS 遥感时空数据立方体

本项目以离散全球格网（DGGS）组织多时相、多变量遥感观测。格网和空间布局关联原生像元，查询经候选筛选、分组规划、窗口或数据块读取，最终返回原生像元或分区统计。

| 要找什么 | 从哪里开始 |
|---|---|
| 五项研究成果、技术路线与尚待验证的问题 | [研究路线](docs/研究路线.md) |
| 实验怎么做、结果怎样、能写到论文什么程度 | [实验记录](docs/实验记录.md) |
| 正式三节点配置、测试和批次复现 | [复现与运行](docs/复现与运行.md) |
| 工程接口、实验代码及历史报告 | [研究工程](dggs_adaptive_access/README.md) · [归档索引](dggs_adaptive_access/reports/README.md) |
| 硕士论文核心章节 | [论文目录说明](thesis/README.md) · [PDF 预览](thesis/chapter-preview.pdf) |
| 工作和归档约定 | [AGENTS.md](AGENTS.md) |

正式服务由 `.16` 协调、`.13/.14` 执行。正式存储目前使用 COG 和 PostgreSQL，研究对照覆盖其他目录及影像后端。后续结果从 [实验记录](docs/实验记录.md) 追加。历史计划、阶段报告和冻结清单从 [归档索引](dggs_adaptive_access/reports/README.md) 查阅。
