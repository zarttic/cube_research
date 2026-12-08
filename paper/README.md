# 基于离散全球格网的遥感时空数据立方体：构建、检索、访问与计算优化

[论文 PDF](main.pdf) · [Typst 源稿](main.typ) · [冻结 Landsat 输入](inputs/landsat.json) · [冻结 mock 输入](inputs/mock.json) · [校验清单](evidence/SHA256SUMS)

## 研究范围和运行证据

从 `main` 的 `7e45cbb` 建立本分支。`dggs_aa.cube` 建立持久 H3 × 年份 × 变量逻辑立方体，保留原生 COG；同一坐标可关联多个资产。先比较平铺布局与严格等布局共享，再分别比较批量检索、因子化访问计划／按文件归组、不可变资产事实复用。上轮 COG 块合并稿的结论和实验没有转入本论文。

| 批次 | 数据 | 原始证据 |
|---|---|---|
| C01 | .13 上冻结的 Landsat D2 样本 | [构建与追加](evidence/landsat/build/build.jsonl) · [检索、访问和计算](evidence/landsat/stages/stages.jsonl) · [局部性诊断](evidence/landsat/locality/trials.jsonl) |
| C02 | .13 上已有 D0-M r00 mock 样本 | [构建与追加](evidence/mock/build/build.jsonl) · [检索、访问和计算](evidence/mock/stages/stages.jsonl) · [局部性诊断](evidence/mock/locality/trials.jsonl) |
| C03 | `.16` 协调，`.13/.14` 读取 D0-M 分片 | [2/10 份资产](evidence/three-node/skewed/trials.jsonl) · [6/6 份资产](evidence/three-node/balanced/trials.jsonl) |
| C04 | 正式服务的已发布事实只读复放 | [冻结查询](evidence/three-node/formal/selection.json) · [逐请求计时](evidence/three-node/formal/raw.jsonl) · [汇总](evidence/three-node/formal/summary.json) |

C01/C02 从 `.16` 组织，通过 SSH 在 `.13` 临时目录读取原位置 COG，计时范围为节点本地。C03 使用持久 SSH 会话，计时从协调节点检索开始，到接收并还原完整结果为止。C04 调用正式 HTTP 接口，只复放 `materialize=false` 的已发布事实。应用打开和窗口读取次数按调用层计。历史 E24/E25/E26/E31 使用各自的系统和计时范围。

## 使用立方体

在 `dggs_adaptive_access/` 安装 Python 3.11+ 研究包。资产清单为 JSON：`{"cells":["有效的 H3 ID"],"assets":[{"id":"不可变资产版本 ID","year":2020,"variable":"NDVI","path":"example.tif"}]}`。`path` 相对清单；追加清单不需要 `cells`。变更后的源文件必须使用新位置和新 ID，且保留旧文件；目录不会自动监测原地覆盖。不支持同 ID 替换或扩展固定格网域。`Cube.read` 提供带有效掩膜的原生窗口数组，CLI 查询提供展开计划、因子化计划和统计。

```bash
python -m pip install -e . pytest
dggs-aa cube-build --db cube.sqlite --manifest base.json
dggs-aa cube-append --db cube.sqlite --manifest incoming.json
dggs-aa cube-query --db cube.sqlite --cells "$CELL" --years 2020 2021 \
  --variables Albedo NDVI --output stats --reuse
python -m pytest -q -p no:cacheprovider \
  tests/test_cube.py tests/test_cube_geometry.py tests/test_cube_optimizations.py
```

## 在影像节点复跑

将本工作树 `dggs_adaptive_access/src/`、`dggs_adaptive_access/scripts/{freeze_cube,benchmark_cube,benchmark_cube_stages,benchmark_cube_locality}.py` 和 `paper/inputs/` 按目录结构复制到节点临时目录，不复制源影像。以下从复制后的工作树根目录运行；`CUBE` 指 `.13` 已有研究包目录，`RUN` 必须是新输出路径。两个数据集顺序单独运行。

```bash
export OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1
for data in landsat mock; do
  for arm in cube cube_stages cube_locality; do
    taskset -c 4 "$CUBE/.venv/bin/python" -B \
      "dggs_adaptive_access/scripts/benchmark_${arm}.py" \
      --manifest "paper/inputs/$data.json" --root "$CUBE" --out "$RUN/$data/$arm"
  done
done
```

局部性脚本从冻结格网中找出至少三个匹配同一组文件的格网，登记实际查询和结果，不修改归档输入。其余两个脚本验证归档 SHA-256 后，以五轮运行构建和访问对照。构建脚本的临时数据库含本机源路径，不随文本证据发布。

## 三节点复跑

C03 使用 [冻结 mock 清单](inputs/mock.json) 中 s11 的 2000–2002 年共 12 份 COG。将这 12 份文件放在协调端的 `--root` 下，保留清单中的相对路径，用于建目录和直接读算参考。将 `cube_worker.py` 放入两台工作节点各自的临时目录。在每个临时目录中创建 `assets-skewed.json` 和 `assets-balanced.json`，按该批 `manifest.json` 中的分片放置将资产 ID 映射到节点本地文件路径。复跑前按冻结清单核对文件 SHA-256。两台工作节点使用同版本的系统 Python、H3、Rasterio、GDAL、Shapely 和 NumPy，版本实录随批归档。

```bash
python dggs_adaptive_access/scripts/benchmark_cube_distributed.py \
  --manifest paper/inputs/mock.json --root "$COORDINATOR_INPUT_ROOT" \
  --host13 10.136.1.13 --host14 10.136.1.14 \
  --stage13 "$WORKER13_STAGE" --stage14 "$WORKER14_STAGE" \
  --placement balanced --out "$RUN/balanced"
```

另用 `--placement skewed --out "$RUN/skewed"` 运行倾斜放置。持久 SSH 的连接建立、搬运分片和参考读算在计时外。论文表中的四组结果分别覆盖一个与六个有覆盖格网。正式服务复放的命令参数见 [回放驱动](evidence/three-node/formal/replay_published.py)，使用部署环境中的既有认证配置。

## 重建论文

运行 `python paper/render_results.py` 从归档 JSONL 复算表格；然后用 Typst 0.13.1 和 Noto CJK 字体执行 `typst compile paper/main.typ paper/main.pdf`。从工作树根目录执行 `sha256sum -c paper/evidence/SHA256SUMS` 检查冻结稿件、输入及原始记录。
