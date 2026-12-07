# 布局适配 DGGS 索引对照

在 `.13` 上，以布局 STRtree（I5）、固定层 Roaring postings（I7）和标准 compact 树为对照。候选方法把每套布局的格网覆盖存成半开区间。时间×变量先筛选布局，再搜索相交区间，返回资产、逐格关联或按布局分组的访问计划。任意 AOI 走布局 STRtree 精确相交。三种 DGGS 方法的空间候选覆盖与最终几何过滤一致。

## 结果

| 目录 | 格网 | 查询 | 独立参考一致 | I7 字节 | compact 字节 | 区间索引字节 |
|---|---|---:|---:|---:|---:|---:|
| 10,000 资产 | S2 L14 | 36 | 432/432 | 37,859,810 | 1,822,790 | 385,092 |
| 100,000 资产 | S2 L14 | 44 | 528/528 | 244,442,710 | 13,592,314 | 2,898,600 |
| D2，213 资产 | H3 r8 | 24 | 288/288 | 35,903,698 | 1,819,258 | 1,436,056 |

每条查询、每种输出及每种方法重复计时 3 次并取中位数。表中的正确性计数比较每条查询的资产行、逐格布局集合和分组计划。参考路径独立扫描布局几何和时间变量字段，窗口计算使用同一像元规则。字节口径为区间数组大小、I7/compact 的 Roaring 长度加格网键，公共资产和布局表不计。compact 的运行时树链接未计入，I5 的运行时树占用也未纳入比较。

| 100k 格网输入，毫秒 P50/P95 | I5 | I7 | compact | 区间索引 |
|---|---:|---:|---:|---:|
| 唯一资产 | 5.489 / 144.543 | 4.161 / 125.571 | 4.477 / 144.920 | 6.804 / 131.528 |
| 逐格关联 | 4.201 / 137.632 | 3.615 / 137.069 | 4.173 / 153.647 | 6.351 / 145.842 |
| 分组窗口计划 | 9.231 / 276.996 | 7.742 / 272.980 | 8.110 / 297.253 | 10.334 / 284.673 |

100k 格网对照有 38 条查询。区间索引比 compact 少约 79% 的索引字节，三个输出的 P50 都高于 I7 和 compact。D2 的分组窗口计划 P50 为 14.727 ms，I7 为 12.927 ms。当前区间方法的实证优势是空间占用，延迟门槛尚未达到。100k 共 6 条任意 AOI，I5 的唯一资产和分组窗口计划 P50 分别为 0.111 和 0.251 ms。此场景保留几何查询路径。

首轮 10k S2 实验发现 3 个真实相交的格网与布局关联落在球面候选覆盖外，涉及两条散布查询。I7、compact、区间索引均受影响。复测将候选覆盖改为加边距的经纬度外包矩形，使用同一精确相交规则过滤。首轮记录保留，修复前后的时间和索引大小不混用。D2 的这一轮沿用 71 个目录布局 ID，严格几何合并由原生窗口读取实验单独验证。

## 复现

使用已冻结的 `manifests/v15/queries/layout_index_fixed_M2_s2.json`、`layout_index_fixed_M3_s2.json` 和 `layout_index_D2_h3.json`。原始文件包括失败批次 `layout_index_fixed_M2_s2_20261204T063243Z.json`，以及 `layout_index_fixed_M2_s2_20261204T063509Z.json`、`layout_index_fixed_M3_s2_20261204T063610Z.json`、`layout_index_D2_h3_20261204T063610Z.json`。均保存在 `results/v15/raw/`。

```bash
export PYTHONPATH=src PYTHONDONTWRITEBYTECODE=1 OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1
stamp=$(date -u +%Y%m%dT%H%M%SZ)
for dataset in fixed_M2 fixed_M3 D2; do
  if [ "$dataset" = D2 ]; then grid=h3; level=8; else grid=s2; level=14; fi
  .venv/bin/python scripts/benchmark_layout_index.py --dataset "$dataset" \
    --grid "$grid" --level "$level" --repeats 3 \
    --query-manifest "manifests/v15/queries/layout_index_${dataset}_${grid}.json" \
    --out "results/v15/raw/layout_index_${dataset}_${grid}_${stamp}.json"
done
```
