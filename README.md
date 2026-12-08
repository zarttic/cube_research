# 基于 DGGS 的遥感时空数据立方体

[论文 PDF](paper/main.pdf) · [源稿](paper/main.typ) · [立方体使用与实验复现](paper/README.md)

本分支提供持久化 H3 × 年份 × 变量立方体：原生 COG 不重采样，允许同一坐标有多资产或无覆盖。`dggs-aa cube-build`、`cube-append`、`cube-query` 分别构建、追加和查询。检索、访问与统计复用对照使用同一立方体；原始结果位于 `paper/evidence/`。

`main` 保留最小可复现链路：生成合成 COG → 建立资产清单与 H3 到原生窗口的关系 → 生成工作负载 → 校准并比较窗口读取策略。格网仅用于定位，不重采样像元。基准用同一批窗口和掩膜验证各方法的输出，再比较耗时、读调用和估计解码量。

下面保留 `main` 的单机基线复现。历史 E01–E32 和正式部署证据仍在 `research/thesis`，不与本分支的实测混用。

## 快速复现

需要 Python 3.11 或以上。从仓库根目录执行：

```bash
cd dggs_adaptive_access
python3 -m venv .venv
.venv/bin/python -m pip install -e . pytest
.venv/bin/python -m pytest -q -p no:cacheprovider
bash scripts/run_pilot.sh configs/smoke.yaml
```

[smoke.yaml](dggs_adaptive_access/configs/smoke.yaml) 只生成四份小栅格并跑两种工作负载。完整原单机配置为 [pilot.yaml](dggs_adaptive_access/configs/pilot.yaml)，会生成 936 份 COG，运行与存储开销明显更高。运行产物写入本工作树的 `dggs_adaptive_access/data/`、`results/` 和 `reports/`，不会进入 Git。

- [研究实现](dggs_adaptive_access/src/dggs_aa/) · [测试](dggs_adaptive_access/tests/)
- `dggs-aa --help` 列出本分支的单机命令；`prepare`、`calibrate`、`benchmark`、`summary` 也可分别运行。
