# H3 查询的原生栅格读取：COG 的精确块合并与性能边界

[论文 PDF](main.pdf) · [Typst 源稿](main.typ) · [主批运行清单](evidence/final/manifest.json) · [主批原始计时](evidence/final/trials.csv) · [主批按查询汇总](evidence/final/queries.json) · [.13 工作节点原始计时](evidence/mock-worker/trials.csv)

## 使用哪批证据

新工作树从单机基线 `7e45cbb` 出发。历史 E01–E32 属于其他代码与测量边界，不与本批合并：旧单机校准原始表有 B3/B4/B6，但没有自适应策略的同口径测量；部分旧版本仅存汇总。尤其不把逐窗重开的 B10 和本论文共享句柄的 B3 混用。原 `Ours` 依赖标定与混合候选；本研究改问“能否在不增加任何所需块的前提下减少调用，以及这何时更快”，不把旧代价模型的结果当作新算法证据。

`evidence/final/` 保存主批实际软件版本、输入和运行源码哈希、每轮方法顺序、分阶段纳秒值、接口调用数、接口像元量、原生输出摘要和状态。前序 `interrupted-340s/`、`local/`、`paired/` 保留但不用于论文：第一批被时限终止，第二批发现上一试次数组的释放计入下一试次，第三批启动后发现与第二批占用同一 CPU。主批在移出释放、停止前序进程后单独运行。不把接口像元量当成物理磁盘读取或解码量。

冻结公开对象为 Element 84 的 `S2A_52TER_20240615_0_L2A` B04。对象长度 `187353179` 字节，S3 ETag `8f0dba3336d5172c39c17eeb54a91a85-23`（用 8 MiB 分段核对），SHA-256 `2be31d13967c737d0f7cf71d7f47fd9b0f570926d9c3448b17d0739c24abb832`。影像不入库。两份合成 COG 每次通过固定生成器写出，几何与像元相同，块大小不同。

`.16` 协调器的 `/health` 返回 COG/PostgreSQL 模式；`.13/.14` 是工作节点。节点侧诊断只通过现有 SSH 配置在 `.13` 读取 `D0_M/r00` 的 `s10_2005_Albedo.tif` 和 `s10_2005_NDVI.tif`，不改动正式目录、配置或服务。`evidence/mock-worker/` 保存相同执行器的独立结果与环境。没有用这些数据测量协调器和 RPC 的端到端耗时。

## 再跑一批

从仓库根目录执行。使用 Python 3.11、Typst 0.13.1、Noto Serif/Sans CJK SC 字体。`CPU` 为当前机器可用的一个逻辑 CPU；归档批使用 4。复跑写新目录，不覆盖已归档的样本。

```bash
cd dggs_adaptive_access
python3.11 -m venv .venv
.venv/bin/python -m pip install -e . -r ../paper/requirements.txt
mkdir -p data/paper
curl -fL --retry 3 \
  'https://sentinel-cogs.s3.us-west-2.amazonaws.com/sentinel-s2-l2a-cogs/52/T/ER/2024/6/S2A_52TER_20240615_0_L2A/B04.tif' \
  -o data/paper/S2A_52TER_20240615_0_L2A_B04.tif
.venv/bin/python -m pytest -q -p no:cacheprovider \
  tests/test_paper_executors.py tests/test_methods.py tests/test_v12_oracle.py
PYTHONPATH=src:scripts/paper OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 \
  taskset -c "${CPU:-4}" .venv/bin/python scripts/paper/experiment.py \
  --data data/paper --out results/paper-reproduction
.venv/bin/python scripts/paper/report.py results/paper-reproduction results/paper-figures
```

从已归档的试次生成论文表图和 PDF，而不重跑计时：

```bash
cd dggs_adaptive_access
.venv/bin/python scripts/paper/report.py ../paper/evidence/final ../paper/generated \
  --worker ../paper/evidence/mock-worker
cd ..
typst compile paper/main.typ paper/main.pdf
```

`report.py` 先核对配对完整性、输出摘要、每种方法的读取次数，以及 B6 和 EXACT 的 API 像元量相等，再生成论文表图。图上的点对应查询实例；多轮仅用于同查询内的配对统计。

## 工作节点复现

从 `.16` 把本工作树 `dggs_adaptive_access/src/dggs_aa/` 及 `scripts/paper/{experiment,executors,workloads}.py` 按原目录层级复制到 `.13` 临时目录；不复制数据。执行后取回 `manifest.json` 和 `trials.csv`，保留日志。`CUBE` 指工作节点已有研究包目录（包含 `.venv` 和 `data/cog_v14/`）。

```bash
export PYTHONPATH=src:scripts/paper OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1
taskset -c "${CPU:-4}" "$CUBE/.venv/bin/python" -B scripts/paper/experiment.py \
  --mock "$CUBE/data/cog_v14/D0_M/r00/s10_2005_Albedo.tif" \
         "$CUBE/data/cog_v14/D0_M/r00/s10_2005_NDVI.tif" \
  --mock-sha256 33fc28c9fdeafc0eb89705f92f4539dfd3685ca44fb747608ea06d897ecbd313 \
                676c31b40f9100645a58fa67bd62f2e01727abbe56da46b44d6eb17b24873340 \
  --out worker-output
```
