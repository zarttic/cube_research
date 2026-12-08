# SCI 论文工作区（M6）

分支：`paper/sci-evaluation`（源自 `research/thesis`）。本目录只放期刊稿的规划与统计产物，不改动论文正文。

| 文件 | 作用 | 状态 |
|---|---|---|
| `OUTLINE.md` | 期刊稿提纲、题目候选、一句话贡献、主张账本、图表计划、审稿风险 | 草案（PROVISIONAL） |
| `POSITIONING.md` | 与 gdalcubes / ODC / DGGS 路线的定位段与公平对照协议 | 草案，外部系统能力待核实 |
| `stats/paired_ci.py` | 从冻结 JSONL 重算配对效应量、自助 CI、符号检验 | 可执行 |
| `stats/paired_ci.csv` | 40 行完整统计（9 个实验/条件族） | 已生成 |
| `stats/PAIRED_CI.md` | 同一结果的可读表与解释边界 | 已生成 |
| `stats/PAPER_TABLE.md` | 论文主表（T2）候选，含与正文的一致性核验 | 已生成 |
| `stats/provenance.json` | 输入 SHA256、脚本 SHA256、Python/numpy 版本、随机种子 | 已生成 |

## 重算

在本 worktree 根目录执行（需要 numpy）：

```bash
python3 paper/stats/paired_ci.py
```

`.16` 上可用主工作区的现成环境：

```bash
/home/liyajun/projects/cube_research/dggs_adaptive_access/.venv/bin/python paper/stats/paired_ci.py
```

脚本只读 `dggs_adaptive_access/results/v15/raw/`，不新增测量，不写回结果目录。

## 证据状态

- **已核实**：所有比值均由归档原始 JSONL 重算；E32 的 48 组配对在脚本内校验 `compare.matched`，全部为真。
- **已核实**：重算中位数与论文正文/实验记录的全部主数字一致（见 `stats/PAPER_TABLE.md` 末表）。
- **待核实**：gdalcubes/ODC 的版本相关能力（`POSITIONING.md` 第 6 节）。
- **AI 推断**：期刊适配度、审稿风险等级；未做目标期刊核验。

## 统计口径（务必随稿说明）

- 比值 = 对照 / 目标，>1 表示目标更快或更小。
- CI 为配对轮次中位数的百分位自助区间（20,000 次，种子 20261208），**不是总体置信区间**。
- 符号检验只检验方向一致性；n=5 时双侧最小 p=0.0625。
- E19 的响应体与延迟分别报告，不互相换算。

## 专家返回契约（摘要）

```yaml
contract_version: "1.0"
expert_skill: sci-skills-manuscript-writing
project_id: cube_research/sci-paper
paper_family: M
stage_id: M6
task_id: M6-outline-20261208
task_status: PARTIAL
inputs_reviewed:
  - thesis/thesis.tex, thesis/chapter-*.tex
  - docs/实验记录.md, docs/研究路线.md
  - dggs_adaptive_access/results/v15/raw/ (E19-E32)
outputs:
  - paper/OUTLINE.md
  - paper/POSITIONING.md
evidence_status:
  - verified: 章节结构与 E 编号映射
  - verified: 贡献句与主张账本基于已完成实验
  - pending: 目标期刊、语言、公开范围
assumptions:
  - 目标为英文方法/系统类期刊论文，而非学位论文
author_input_needed:
  - 目标期刊与文章类型
  - 中文稿还是英文稿
  - 代码/数据公开范围与许可证
  - 是否补跑 gdalcubes/ODC 公平对照
manual_actions: []
quality_checks:
  - 每个主张均绑定 E 编号与边界
  - 未使用未执行的外部基线数字
  - 图件区分 RESULT 与 EXPLANATORY
conflicts: []
conflict_resolution_status: NOT_REQUIRED
merge_permission: orchestrator_only
recommended_next_action: 确认目标期刊与公开范围后，写引言与方法节英文初稿
stage_acceptance_recommendation: REPAIR
```

```yaml
contract_version: "1.0"
expert_skill: sci-skills-statistical-reporting
project_id: cube_research/sci-paper
paper_family: M
stage_id: M5
task_id: M5-paired-ci-20261208
task_status: COMPLETE
inputs_reviewed:
  - location_shared_20261205T081031Z/D2.raw.jsonl
  - formal_location_20261205T080640Z/raw.jsonl
  - incremental_cube_build_20261207T073421Z/measurements/build.jsonl
  - mock_incremental_cube_build_20261207T074845Z/measurements/D0_L.build.jsonl
  - formal_incremental_build_20261207T101041Z/measurements/raw.jsonl
  - formal_window_batch_20261207T104022Z/measurements/raw.jsonl
  - exactextract_matched_e32_20261207T125029Z/measurements/{w13,w14}.jsonl
outputs:
  - paper/stats/paired_ci.csv
  - paper/stats/PAIRED_CI.md
  - paper/stats/PAPER_TABLE.md
  - paper/stats/provenance.json
evidence_status:
  - verified: 40 行统计全部由原始 JSONL 计算
  - verified: 重算值与论文主数字一致
  - verified: E32 正确性字段全通过
assumptions:
  - 单位是冻结批次内的配对轮次，不构成独立样本
author_input_needed:
  - 是否需要在正文报告效应量差值而非比值
manual_actions: []
quality_checks:
  - 自助区间与符号检验均固定种子
  - 未将技术重复表述为独立样本
  - 未把非显著写成无效应
conflicts:
  - n=5 的全同向结果无法达到 p<0.05，正文只能写方向一致
conflict_resolution_status: RESOLVED_BY_ORCHESTRATOR
merge_permission: orchestrator_only
recommended_next_action: 将 PAPER_TABLE.md 的 19 行主表并入评测章英文稿
stage_acceptance_recommendation: PASS_CANDIDATE
```

## 下一步

1. 作者确认：目标期刊/文章类型、语言、公开范围、是否补外部基线。
2. 按 `OUTLINE.md` 写英文引言与方法节（先 1,000 词试段，不整稿翻译）。
3. 图件：确认 F1 图位与拆图后渲染；F4/F5 从 raw 重绘并做视觉 QA。
4. 完成后进入 `sci-skills-presubmission-review`，再谈期刊推荐。
