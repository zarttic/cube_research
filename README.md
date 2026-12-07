# DGGS 遥感数据立方体：单机基线

`main` 保留最小可复现链路：生成合成 COG → 建立资产清单与 H3 到原生窗口的关系 → 生成工作负载 → 校准并比较窗口读取策略。格网仅用于定位，不重采样像元。基准用同一批窗口和掩膜验证各方法的输出，再比较耗时、读调用和估计解码量。

本分支无需真实影像、数据库、SSH 或线上服务。论文、E01–E32、v14/v15 扩展和正式部署证据位于 `research/thesis`，同级工作树为 `../cube_research-thesis`。原工作区和历史初始快照保存在 `snapshot/original`。本分支不包含实验归档，不应拿冒烟输出替代论文数字。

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
