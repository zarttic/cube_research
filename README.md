# DGGS 遥感数据立方体：H3／COG 单机研究

**本工作树：** [论文 PDF](paper/main.pdf) · [论文源稿](paper/main.typ) · [证据与复现](paper/README.md)。研究范围为原生窗口执行与 COG 块合并，不使用正式集群。

`main` 保留最小可复现链路：生成合成 COG → 建立资产清单与 H3 到原生窗口的关系 → 生成工作负载 → 校准并比较窗口读取策略。格网仅用于定位，不重采样像元。基准用同一批窗口和掩膜验证各方法的输出，再比较耗时、读调用和估计解码量。

`main` 的单机基线不依赖真实影像、数据库、SSH 或线上服务。本分支另使用一景公开 Sentinel-2 COG，测量从已知 H3 原生窗口到返回像元数组的单机执行。E01–E32、v14/v15 扩展和正式部署证据仍位于 `research/thesis`；旧结果不用于填充本论文。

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
