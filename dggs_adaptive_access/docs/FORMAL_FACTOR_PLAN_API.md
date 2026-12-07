# 正式三节点的分组查询复现

正式协调器在 `.16:8101`，以 `127.0.0.1` 访问。协调器通过本机的 `18201` 和 `18202` 转发到 `.13` 和 `.14`。资产 URI 是对应 worker 可以访问的版本化 COG 路径。PostgreSQL 保存产品、切片、布局、窗口和统计结果。协调器库在 `.13`，两个 worker 各使用本机库。下面命令在 `.16` 的平台目录执行，并使用已配置的 `SANDCUBE_TOKEN`。 [PostgreSQL 验收](../reports/v15/POSTGRESQL_FORMAL.md)

## 登记与执行

先用产品 ID 定义变量与波段取值规则。每个实际日期的 COG 分别登记为切片，登记记录里的 `period` 决定时相筛选。示例变量值来自本机环境，`COG_ON_W13` 与 `COG_ON_W14` 必须是已存在的路径，`QUERY_CELL` 必须是覆盖范围内的 H3 格网。

```bash
: "${COG_ON_W13:?Provide the raster path on w13}"
: "${COG_ON_W14:?Provide the raster path on w14}"
: "${QUERY_CELL:?Provide a covered H3 cell}"
export COG_ON_W13 COG_ON_W14 QUERY_CELL
.venv/bin/python - <<'PY'
import os
import httpx

headers = {"Authorization": "Bearer " + os.environ["SANDCUBE_TOKEN"]}
product_id = "example-factorized-ndvi"
with httpx.Client(base_url="http://127.0.0.1:8101", headers=headers, timeout=120, trust_env=False) as client:
    def post(path, payload):
        response = client.post("/v1/" + path, json=payload)
        response.raise_for_status()
        return response.json()["data"]

    post("products", {"productId": product_id, "variable": "NDVI", "kind": "continuous",
                      "spec": {"op": "band", "band": 1}})
    for year, port, name in (("2020", 18201, "COG_ON_W13"), ("2021", 18202, "COG_ON_W14")):
        post("slices", {"productId": product_id, "sliceId": product_id + "-" + year,
                        "period": year, "uri": os.environ[name], "digest": "full",
                        "worker": f"http://127.0.0.1:{port}"})
    query = {"productId": product_id, "periods": ["2020", "2021"], "cells": [os.environ["QUERY_CELL"]]}
    flat = post("query/plan", query)
    factorized = post("query/plan", {**query, "planFormat": "factorized"})
    assert flat["plan"] == factorized["plan"]
    result = post("cells/stats", query)
    assert result["run"]["status"] == "SUCCEEDED"
    print(result["plan"]["requests"], len(result["facts"]), result["run"]["id"])
PY
```

平面计划按 `records` 返回全部切片与窗口。分组计划用 `groups[].windows` 保存每套布局的窗口，用 `groups[].slices[].bands` 保存实际资产及其波段。使用 `sliceOrder` 可按原顺序展开，缺测位置见 `missing`。执行按切片消费共享窗口，数据读取与统计权重计算采用同一窗口。混合层级输入支持在同一请求里传入不同层级的 H3 单元。调用 `cells/stats` 时可以设置 `materialize: false` 读取已发布结果。

## 正式验收与远程基线

`scripts/verify_formal_factorized.py` 使用现有 D0-M 和 D2 实验产品复测，包含单 worker、双 worker、原生层级和混合层级。验收检查平面与因子化计划展开一致、升级前后统计哈希一致、单和双 worker 的格网统计一致。正式验收的请求与每轮执行记录在 `results/v15/raw/factorized_formal_20261204T070458Z.json`，升级前原始记录以 `factorized_formal_before_` 为前缀。

覆盖外格网的补充验收在每个数据集与 worker 布置下请求一个覆盖内格网和一个覆盖外格网。四个案例的两种计划一致报告 32 条 `no_coverage`，覆盖内的窗口逐条相等。复测可在 `.16` 的研究仓目录中使用冻结的四个请求。 [原始请求与响应](../results/v15/raw/factorized_formal_no_coverage_20261204T074910Z.json)

```bash
PYTHONPATH=scripts /home/liyajun/projects/sand_platform/.venv/bin/python - <<'PY'
import json
import os
from pathlib import Path

import httpx
from verify_formal_factorized import expand

evidence = json.loads(Path(
    "results/v15/raw/factorized_formal_no_coverage_20261204T074910Z.json"
).read_text())
headers = {"Authorization": "Bearer " + os.environ["SANDCUBE_TOKEN"]}
with httpx.Client(base_url=evidence["api"], headers=headers, timeout=30, trust_env=False) as client:
    for case in evidence["cases"]:
        query = case["query"]
        flat = client.post("/v1/query/plan", json=query).raise_for_status().json()["data"]
        grouped = client.post("/v1/query/plan", json={**query, "planFormat": "factorized"})
        grouped = grouped.raise_for_status().json()["data"]
        assert expand(grouped) == flat["records"] == case["flat_records"]
        assert grouped["missing"] == flat["missing"] == case["missing"]
PY
```

V1.4 的 B6R 代表块去重后在 worker 本地重构，只回传请求窗口。复用该报告的远程存储对照。当前正式系统对照记录 `remoteRuns` 的 worker 结果以及客户端端到端延迟。正式格网端点的统计响应和研究仓 V1.4 的原生窗口 RPC 是不同接口，应分别报告。

正式协调器恢复后由用户级 `sandcube-coordinator.service` 管理。健康检查使用 `/health`；平台 API 使用 `/api/v1/health`。服务采用本地 COG 和既有转发配置。
