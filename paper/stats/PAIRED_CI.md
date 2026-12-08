# 配对效应量与自助置信区间（基于 v15 冻结原始结果）

由 `paired_ci.py` 从归档 JSONL 重算；不新增测量。

**口径**：比值 = 对照 / 目标（大于 1 表示目标更快/更小）。CI 为配对轮次中位数的
百分位自助区间（20000 次重采样，种子 20261208）。`sign_p` 为双侧精确符号检验，
只检验方向一致性，不提供总体推断。轮次是同一拓扑上的技术重复，不是独立样本。

| 实验 | 条件 | 指标 | n | 中位数 | 95% CI | 方向 (>/<) | 符号检验 p | 范围 |
|---|---|---|---:|---:|---|---:|---:|---|
| E20 | D2/aoi | `asset_tree_ms / layout_tree_ms` | 18 | 1.905 | 1.178–3.011 | 17/1 | 0.0001 | 0.992–3.243 |
| E20 | D2/h3 | `asset_tree_ms / layout_tree_ms` | 24 | 1.949 | 1.131–2.169 | 23/1 | 0.0000 | 0.986–2.938 |
| E20 | D2/rhealpix | `asset_tree_ms / layout_tree_ms` | 24 | 1.191 | 1.042–1.349 | 24/0 | 0.0000 | 1.005–2.214 |
| E20 | D2/s2 | `asset_tree_ms / layout_tree_ms` | 24 | 1.503 | 1.115–2.095 | 23/1 | 0.0000 | 0.978–2.929 |
| E20 | D2/all | `asset_tree_ms / layout_tree_ms` | 90 | 1.309 | 1.148–1.790 | 87/3 | 0.0000 | 0.978–3.243 |
| E20q | D2/aoi | `asset_tree_ms / layout_tree_ms` | 6 | 1.912 | 1.086–3.112 | 6/0 | 0.0312 | 1.022–3.204 |
| E20q | D2/h3 | `asset_tree_ms / layout_tree_ms` | 8 | 1.731 | 1.119–2.517 | 8/0 | 0.0078 | 1.003–2.813 |
| E20q | D2/rhealpix | `asset_tree_ms / layout_tree_ms` | 8 | 1.178 | 1.022–1.534 | 8/0 | 0.0078 | 1.020–1.958 |
| E20q | D2/s2 | `asset_tree_ms / layout_tree_ms` | 8 | 1.494 | 1.031–2.575 | 8/0 | 0.0078 | 1.016–2.907 |
| E19 | formal/mixed_missing | `flat_bytes / factorized_bytes` | 20 | 4.847 | 4.841–4.854 | 20/0 | 0.0000 | 4.826–4.919 |
| E19 | formal/small | `flat_bytes / factorized_bytes` | 20 | 3.680 | 3.679–3.680 | 20/0 | 0.0000 | 3.679–3.682 |
| E19 | formal/wide_space | `flat_bytes / factorized_bytes` | 20 | 31.534 | 31.531–31.536 | 20/0 | 0.0000 | 31.490–31.542 |
| E19 | formal/wide_time | `flat_bytes / factorized_bytes` | 20 | 7.860 | 7.846–7.875 | 20/0 | 0.0000 | 7.808–8.026 |
| E19 | formal/mixed_missing | `flat_http_ms / factorized_http_ms` | 20 | 1.012 | 0.986–1.019 | 11/9 | 0.8238 | 0.614–1.053 |
| E19 | formal/small | `flat_http_ms / factorized_http_ms` | 20 | 0.993 | 0.966–1.010 | 9/11 | 0.8238 | 0.930–1.035 |
| E19 | formal/wide_space | `flat_http_ms / factorized_http_ms` | 20 | 1.027 | 1.008–1.045 | 16/4 | 0.0118 | 0.989–1.371 |
| E19 | formal/wide_time | `flat_http_ms / factorized_http_ms` | 20 | 1.014 | 1.007–1.020 | 17/3 | 0.0026 | 0.969–1.068 |
| E24 | D2/existing_layout | `rebuild_build / incremental_build` | 5 | 14.166 | 13.122–15.210 | 5/0 | 0.0625 | 13.122–15.210 |
| E24 | D2/existing_layout | `rebuild_build+plan / incremental_build+plan` | 5 | 8.503 | 8.021–8.810 | 5/0 | 0.0625 | 8.021–8.810 |
| E24 | D2/new_layout | `rebuild_build / incremental_build` | 5 | 4.244 | 4.118–4.267 | 5/0 | 0.0625 | 4.118–4.267 |
| E24 | D2/new_layout | `rebuild_build+plan / incremental_build+plan` | 5 | 3.688 | 3.574–3.715 | 5/0 | 0.0625 | 3.574–3.715 |
| E25 | D0-L/annual_existing | `rebuild_build / incremental_build` | 5 | 3.293 | 2.695–3.369 | 5/0 | 0.0625 | 2.695–3.369 |
| E25 | D0-L/annual_existing | `rebuild_build+plan / incremental_build+plan` | 5 | 1.811 | 1.652–1.826 | 5/0 | 0.0625 | 1.652–1.826 |
| E25 | D0-L/matched_existing | `rebuild_build / incremental_build` | 5 | 3.321 | 3.270–3.324 | 5/0 | 0.0625 | 3.270–3.324 |
| E25 | D0-L/matched_existing | `rebuild_build+plan / incremental_build+plan` | 5 | 1.801 | 1.784–1.883 | 5/0 | 0.0625 | 1.784–1.883 |
| E25 | D0-L/matched_new | `rebuild_build / incremental_build` | 5 | 2.975 | 2.960–3.100 | 5/0 | 0.0625 | 2.960–3.100 |
| E25 | D0-L/matched_new | `rebuild_build+plan / incremental_build+plan` | 5 | 1.768 | 1.749–1.800 | 5/0 | 0.0625 | 1.749–1.800 |
| E26 | 3-node/existing_layout | `rebuild_register+first_plan / incremental_register+first_plan` | 5 | 11.982 | 11.579–14.056 | 5/0 | 0.0625 | 11.579–14.056 |
| E26 | 3-node/new_layout | `rebuild_register+first_plan / incremental_register+first_plan` | 5 | 10.540 | 9.710–12.135 | 5/0 | 0.0625 | 9.710–12.135 |
| E31 | baseline/batch_vs_on_demand | `on_demand_ms / batch_ms` | 6 | 2.776 | 2.494–3.031 | 6/0 | 0.0312 | 2.399–3.154 |
| E31 | baseline/point_vs_batch | `point_ms / batch_ms` | 6 | 3.080 | 2.657–3.464 | 6/0 | 0.0312 | 2.578–3.605 |
| E31 | after_append/batch_vs_on_demand | `on_demand_ms / batch_ms` | 6 | 2.439 | 2.342–2.770 | 6/0 | 0.0312 | 2.313–3.054 |
| E31 | after_append/point_vs_batch | `point_ms / batch_ms` | 6 | 2.685 | 2.481–3.060 | 6/0 | 0.0312 | 2.439–3.328 |
| E32 | w13/w13_high_mask | `project_ms / exactextract_ms` | 8 | 6.924 | 6.370–7.686 | 8/0 | 0.0078 | 6.310–8.406 |
| E32 | w13/w13_overlap_nested | `project_ms / exactextract_ms` | 8 | 7.387 | 6.801–8.061 | 8/0 | 0.0078 | 6.729–8.170 |
| E32 | w13/w13_sparse_disjoint | `project_ms / exactextract_ms` | 8 | 5.902 | 5.286–6.448 | 8/0 | 0.0078 | 5.225–6.496 |
| E32 | w14/w14_high_mask | `project_ms / exactextract_ms` | 8 | 6.639 | 6.055–7.385 | 8/0 | 0.0078 | 5.479–7.423 |
| E32 | w14/w14_overlap_nested | `project_ms / exactextract_ms` | 8 | 7.066 | 6.604–7.876 | 8/0 | 0.0078 | 6.513–7.946 |
| E32 | w14/w14_sparse_disjoint | `project_ms / exactextract_ms` | 8 | 5.528 | 5.136–6.009 | 8/0 | 0.0078 | 4.970–6.064 |
| E32 | all-groups | `project_ms / exactextract_ms` | 48 | 6.517 | 6.360–6.848 | 48/0 | 0.0000 | 4.970–8.406 |

## 解释边界

- E20 的查询在 30 条独立空间输入上重复三轮；`E20` 行为轮级配对，`E20q` 行为每条查询先取三轮中位数后的查询级配对。
- E19 每个形态含 4 个产品 × 5 轮；响应体比值与 HTTP 延迟比值不是同一量，不能互相换算。
- E24/E25/E26 的配对轮次共享同一基态与目录，CI 只描述该批次的轮间波动。
- E31 每状态 6 轮，每轮为 3 个产品的顺序请求之和；首次批查含建窗写入，重复轮不含。
- E32 每轮为 3 或 4 个多边形的耗时之和；两节点共享部分影像与地理范围，重复轮不构成独立地域样本。
