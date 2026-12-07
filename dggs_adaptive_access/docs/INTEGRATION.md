# 系统接入说明（DGGS Cube Service）

> 本文描述研究仓的服务与接口。正式服务的地址、登记和查询参见 [正式三节点的分组查询](FORMAL_FACTOR_PLAN_API.md)。

本文件面向后续业务系统接入。实验代码不删，但对接只需使用稳定服务层。

## 1. 目录与数据契约

一个可服务的 cube 目录至少包含：

```
<dataset>/
  assets.csv                 # 资产主表（asset_id, variable, year, uri, crs, transform, ...）
  layouts.parquet            # 布局表（layout_id, crs, affine[6], width, height, bbox, footprint_wkb）
  cell_layout_r8.parquet     # (cell_id, layout_id, r0,c0,r1,c1) 预计算原生窗口
  aoi/*.geojson              # 可选：AOI 边界
```

`assets.csv` 字段沿用 `dggs_aa.core.Asset`；`layouts.parquet` 由 `v14-cog`/`v14-map` 或等价流程生成。
`cell_layout_r8.parquet` 是性能关键：每个 H3 r8 cell 对每个覆盖它的 layout 只存一个原生窗口。

## 2. Python API

```python
from dggs_aa.service import CubeService, QuerySpec

svc = CubeService.from_dataset("data/cog_v14/D0_M")

# 1) 资产检索（T_asset）
spec = QuerySpec(cells=["8831851401fffff", "..."], years=[2020], variables=["NDVI"])
assets = svc.retrieve(spec)

# 2) 访问清单（T_plan）
records = svc.plan(spec)          # list[AccessRecord]
# AccessRecord: cell_id, asset_id, band, r0,c0,r1,c1, uri

# 3) 执行（默认 OursV2R；可选 B3/B5/B6/OursV2）
result = svc.execute(records, method="OursV2")
```

也可以直接传 AOI：

```python
spec = QuerySpec(aoi={"type": "Polygon", "coordinates": [[[...]]]},
                 years=[2018, 2019, 2020, 2021],
                 variables=["NDVI", "TGSI", "Albedo"])
assets = svc.retrieve(spec)
records = svc.plan(spec)
```

`retrieve` 的生产路径是 **layout R-tree + 精确几何 + 预计算 cell 窗口**（I5）；这是 V1.4 中查询最快、索引最小的方案。若 cell 不在预计算映射内，会回退到 R-tree。

## 3. HTTP API

启动：

```bash
PYTHONPATH=src python -m dggs_aa.cli serve --dataset data/cog_v14/D0_M --host 0.0.0.0 --port 8080
```

端点：

| 方法 | 路径 | 请求体 | 返回 |
|---|---|---|---|
| GET | `/health` | — | `{ok, assets, layouts, windows, cells}` |
| POST | `/retrieve` | `{cells, years, variables, aoi?}` | `{assets: [...]}` |
| POST | `/plan` | 同上 + `acq_limit?` | `{records: [...], count}` |
| POST | `/execute` | 同上 + `method?` | `{method,total_ms,plan_ms,read_ms,...}` |

示例：

```bash
curl -s http://127.0.0.1:8080/health
curl -s -X POST http://127.0.0.1:8080/plan \
  -H 'Content-Type: application/json' \
  -d '{"cells":["8831851401fffff"],"years":[2020],"variables":["NDVI"]}'
```

## 4. 生产建议

- 索引：优先使用 `cell_layout_r8.parquet` + layout R-tree；不要把 1M 资产的 cell→asset 映射全量物化。
- 访问：默认 `OursV2R`（放宽 block/pixel/span 约束的 V2）；如果业务只做单年小批量，用 `B6` 或 `B3` 更稳。
- 分布式：块去重必须 worker 本地重构（B6R）；不要回传整块。远程 repeated/scattered 负载不要用 V2 的块计划。
- 缓存：`CubeService(cache_mib=..., threads=...)`；生产可接对象存储/HTTP Range，Reader 已支持 GDAL VFS 选项。
- 并发：`CubeService` 只读；每个进程独立实例，不要跨线程共享 `Reader`。

## 5. 已冻结的数据与结果

- 实验数据：`data/cog_v14/D0_M`、`D0_L`；真实数据 `data/real_v14/D2`。
- 结果与报告：`results/v14`、`reports/v14`。
- 归档：`archive/v14_*.tar.gz`（不含影像）。
