# 三节点分布式设计与执行说明

> 本文保留早期分布式研究执行器的拓扑、启动方式和结果。现行正式服务见 [复现与运行](../../docs/复现与运行.md)。

> 目标：10.136.1.13 和 10.136.1.14 作为 **worker** 物理存放数据，10.136.1.16 作为
> **协调器**；协调器只保留目录、查询、校准与一份只用于正确性 oracle 的全量副本。
> 分布式调度本身不作为创新点，研究点是块/网络感知的访问计划。

## 1. 拓扑

```text
                    10.136.1.16  (inspur-PR2510R, 8C/62G)
                    ┌──────────────────────────────────┐
                    │ coordinator                      │
                    │  catalog / query / planner        │
                    │  correctness oracle (local copy) │
                    │  SSH tunnels :18765 / :28765     │
                    └──────────┬───────────────┬───────┘
                       HTTP via SSH          HTTP via SSH
                    ┌──────────▼─────┐   ┌────▼───────────┐
                    │ worker slave01 │   │ worker slave02 │
                    │ 10.136.1.13    │   │ 10.136.1.14    │
                    │ s00,s10 (18)   │   │ s01,s11 (18)   │
                    │ data/dist/...  │   │ data/dist/...  │
                    └────────────────┘   └────────────────┘
```

- 资产按 **scene** 整体分片：每 worker 18 个 COG，同一 COG 不跨节点。
- 协调器不拥有数据分片；`local_node` 不在 catalog 的 ownership 中，所有查询资产都走远程。
- 协调器保留 `data/cog` 全量副本，仅用于 **oracle**（独立逐窗口读取），不参与被测方法。
- **防火墙**：10.136.1.13 对其它主机的 8765 端口不可达（22 可达），10.136.1.14 的 8765
  可达。为让两个 worker 走对称路径，协调器对 **两个 worker 都用 SSH 本地转发**：
  `127.0.0.1:18765 → slave01:8765`、`127.0.0.1:28765 → slave02:8765`。
  这样避免一个 worker 直连、另一个走隧道造成的方法偏差；隧道开销计入所有方法。

## 2. 目录与分片

`dist-prepare` 在 worker 上执行：

- 生成 `data/dist/catalog.json`（资产 → owner / rel / 元数据），两个 worker 哈希一致；
- 在本地创建 `data/dist/<hostname>/cog`（hardlink 到 `data/cog`），只含本节点资产；
- 生成 `data/dist/<hostname>/assets.csv`，worker 只服务该子集；请求非本分片资产返回 400。

协调器只复制 `catalog.json`、`assets.csv`、`queries.json`、`calibration.json` 和 oracle 全量
COG，不生成自己的分片。

## 3. 协议

```text
POST /read
{"asset_id": "...", "band": 1,
 "units": [{"id": 0, "window": [r0,c0,r1,c1]}, ...]}

200 application/octet-stream
uint32 header_len | JSON header | raw int32 arrays (concatenated)
header: dtype, items[{id,shape,offset,nbytes}], read_calls, pixels,
        read_ms, open_ms, wall_ms, node
```

- 一次 RPC 批量发送一个 `(asset, plan)` 的所有读取单元；
- worker 串行读（`threading.Lock`），使用与单机相同的 `Reader` 和 GDAL 缓存参数；
- worker 启动时预热所有资产的句柄/首块，避免第一个被测方法承担 open 开销。

## 4. 网络感知 Ours

```text
T_local  = a·calls + b·decode_pixels + c·read_pixels
T_remote = T_local + rtt + call_cost·calls + read_bytes·ms_per_byte
```

- `net_rtt_ms=0.3`、`net_mb_per_s=100`、`net_call_ms=2.0` 由配置给出，仅用于计划估计；
- 贪心合并的增益也加入网络项：少一次远程读有收益，但合并导致读入字节增加会被惩罚；
- 因此远程资产上“整块去重（B6）”会因 512²×4 B/块的回传而变差，计划应转向窗口合并。

## 5. 方法

| 方法 | 说明 |
|---|---|
| B3 | 独立窗口；协调器把每个资产的窗口批量发给 owner worker |
| B5 | 固定面积比邻域合并，再远程读取 |
| B6 | 唯一物理块去重；远程回传整块数组 |
| Ours | 独立/块去重/贪心合并三候选 + 网络项选择 |

## 6. 指标与公平性

- 记录 `total_ms`、`plan_ms`、`mask_ms`、`remote_rpc_ms`、`worker_read_ms`、
  `remote_calls`、`remote_units`、`remote_bytes`、`remote_assets`、`chosen`、正确性。
- 协调器没有本地分片，`local_read_ms=0`；所有方法走同一条 SSH 隧道到各自 worker。
- oracle 在协调器本地全量数据上独立执行 B3，不经过 worker，避免与被测路径共用错误。
- `remote_bytes` 是 HTTP 响应体（解压后的数组），不是 COG 压缩块字节，不能称读放大率。

## 7. 运行

```bash
# worker 侧（.13 / .14）
PYTHONPATH=src python -m dggs_aa.cli dist-prepare --config configs/dist.yaml
PYTHONPATH=src python -m dggs_aa.cli dist-serve  --config configs/dist.yaml

# 协调器（.16）：catalog / 查询 / 校准 / oracle 副本；隧道
ssh -L 18765:127.0.0.1:8765 liyajun@10.136.1.13
ssh -L 28765:127.0.0.1:8765 liyajun@10.136.1.14
PYTHONPATH=src python -m dggs_aa.cli dist-benchmark --config configs/dist_coord.yaml \
  --require-remote --methods B3,B5,B6,Ours
PYTHONPATH=src python -m dggs_aa.cli dist-summary  --config configs/dist_coord.yaml
```

一键（密码通过环境变量，不落盘）：

```bash
W13_PASS=*** W14_PASS=*** COORD_PASS=*** ./scripts/run_distributed_3node.sh
```

## 8. 扩大数据后的结果（v2, 2026-12-01）

数据集：3×3 景 × 2048² × 30 m，2000–2025 共 26 年，4 个变量（NDVI/TGSI/Albedo/
Desertification），936 个 COG、5.44 GiB；查询规模 10/50/100/500/1000，每个场景/规模
1 个测试 batch，共 20 个测试 query（19 个跨节点）。

### 8.1 单节点（.13 本地 SSD，8 方法 × 3 重复，480/480 正确）

| 方法 | 中位 total ms | 读取 ms | 规划 ms | 计划块数 |
|---|---:|---:|---:|---:|
| B0 | 543.8 | 153.1 | 0.4 | 88 |
| B10 | 585.9 | 343.3 | 0 | 11 |
| B11 | 330.3 | 80.9 | 0.4 | 12.5 |
| B3 | 304.4 | 157.8 | 0.3 | 11 |
| B4 | 307.1 | 59.6 | 0.4 | 13 |
| B5 | 263.8 | 116.0 | 6.6 | 11.5 |
| B6 | 259.3 | 35.3 | 0.3 | 11 |
| Ours | **246.3** | 41.9 | 2.2 | 11 |

- Ours 总体中位最好（246.3 vs B6 259.3 ms）；n500/1000 优势明显，
  只有 continuous n50 仍有 0.85× 的退化，其余场景 1.03–2.04×；
- Ours 相对 B3 为 0.85–2.04×；B0/B10 明显最差，B4/B6 是强基线。
- 计划选择 regret：中位 0.73%，P95 8.97%；预测相对误差中位 56.6%（模型仍有明显偏差）。

### 8.2 3 节点分布式（2 workers + coordinator，直连，4 方法 × 3 重复，228/228 正确）

| 方法 | 中位 total ms | 远程 RPC ms | worker 读 ms | 远程字节/query | 远程单元 |
|---|---:|---:|---:|---:|---:|
| B3 | 390.6 | 171.7 | 144.9 | 0.39 MiB | 100 |
| B5 | 399.1 | 171.3 | 140.3 | 0.39 MiB | 99 |
| B6 | 1120.0 | 163.8 | 35.4 | 11.54 MiB | 11 |
| Ours | 391.4 | 98.4 | 33.2 | 1.04 MiB | 10 |

- **B6 在分布式下严重退化**：整块回传 11.5 MiB/query，整体是 B3 的 1/3 左右；
  repeated/scattered n100 甚至 0.4–0.6×。
- B3/B5 是强基线：小窗口/合并窗口的传输字节小，整体最好。
- Ours 总体与 B3 基本持平（391.4 vs 390.6 ms）；在 clustered/continuous n500–1000 最好
  （例如 continuous n1000：Ours 2155 ms，B3 2600 ms，B6 2198 ms）；
  repeated/scattered 的中小规模仍有 0.85–0.95× 退化。
- Ours 需要继续修的地方：代价模型对“合并后读放大/大数组重构”估计不足，
  当前校准仍以小窗口为主；下一步应加入 read/重构项或限制合并跨度。
- 实测直连有效带宽约 90–100 MB/s（配置 100 MB/s），RTT 约 0.3 ms；
  SSH 隧道版本已归档，不再作为主结果。

## 9. 限制

- 只有两个 worker，无副本、迁移、容错；worker 失败会导致整批查询 error（保留记录）。
- 协调器 8 核，串行调度；并发查询、worker 多线程、背压未实现。
- SSH 隧道是防火墙约束下的部署选择，会低估裸 TCP 吞吐；两个 worker 条件对称。
- 回传解压数组，不是压缩块；后续可在 worker 侧做块级编码/压缩，但需重新定义测度。
- 尚未做带宽/RTT 扫描；LAN 结论不能外推 WAN。
- 分片按 scene 固定；cell/时间分片、数据本地性实验留到 E6。
