# 分布式 E0（协调器 + 多个 worker）

- 协调器：`inspur-PR2510R`
- workers：slave01 (http://127.0.0.1:18765), slave02 (http://127.0.0.1:28765)
- 配置：`/home/liyajun/projects/cube_research/dggs_adaptive_access/configs/dist_coord.yaml`
- 数据分片：`data/dist/catalog.json`
- 网络估计：RTT 0.3 ms，带宽 100.0 MB/s
- 运行：1516 行，正确 1508；查询 19 个

| 方法 | 中位 total ms | 规划 ms | 本地读 ms | 远程 RPC ms | worker 读 ms | 远程字节 MiB | 远程单元 | 远程资产 |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| B3 | 1083.9 | 1.09 | 0.0 | 432.9 | 142.3 | 0.38 | 100 | 5 |
| B5 | 1089.8 | 15.78 | 0.0 | 418.1 | 136.9 | 0.37 | 99 | 5 |
| B6 | 1439.6 | 1.58 | 0.0 | 960.7 | 34.6 | 9.00 | 11 | 5 |
| B6R | 1079.1 | 1.44 | 0.0 | 346.0 | 33.1 | 0.38 | 100 | 6 |
| OursV2 | 1089.7 | 12.85 | 0.0 | 378.1 | 33.1 | 0.44 | 8 | 5 |
| OursV2R | 1101.8 | 12.54 | 0.0 | 449.1 | 30.9 | 1.53 | 8 | 6 |

## 相对分布式 B3 的配对中位加速

| 方法 | 场景 | 规模 | 中位加速 | batch |
|---|---|---:|---:|---:|
| B5 | clustered | 10 | 1.00× | 1 |
| B6 | clustered | 10 | 0.44× | 1 |
| B6R | clustered | 10 | 0.96× | 1 |
| OursV2 | clustered | 10 | 0.99× | 1 |
| OursV2R | clustered | 10 | 0.96× | 1 |
| B5 | clustered | 50 | 1.04× | 1 |
| B6 | clustered | 50 | 0.51× | 1 |
| B6R | clustered | 50 | 1.03× | 1 |
| OursV2 | clustered | 50 | 1.03× | 1 |
| OursV2R | clustered | 50 | 1.03× | 1 |
| B5 | clustered | 100 | 0.97× | 1 |
| B6 | clustered | 100 | 0.37× | 1 |
| B6R | clustered | 100 | 1.03× | 1 |
| OursV2 | clustered | 100 | 0.36× | 1 |
| OursV2R | clustered | 100 | 0.58× | 1 |
| B5 | clustered | 500 | 0.97× | 1 |
| B6 | clustered | 500 | 0.72× | 1 |
| B6R | clustered | 500 | 1.10× | 1 |
| OursV2 | clustered | 500 | 0.99× | 1 |
| OursV2R | clustered | 500 | 1.11× | 1 |
| B5 | clustered | 1000 | 0.96× | 1 |
| B6 | clustered | 1000 | 0.87× | 1 |
| B6R | clustered | 1000 | 1.10× | 1 |
| OursV2 | clustered | 1000 | 1.05× | 1 |
| OursV2R | clustered | 1000 | 1.09× | 1 |
| B5 | continuous | 10 | 0.91× | 1 |
| B6 | continuous | 10 | 0.56× | 1 |
| B6R | continuous | 10 | 0.40× | 1 |
| OursV2 | continuous | 10 | 1.02× | 1 |
| OursV2R | continuous | 10 | 0.37× | 1 |
| B5 | continuous | 50 | 1.02× | 1 |
| B6 | continuous | 50 | 0.88× | 1 |
| B6R | continuous | 50 | 0.58× | 1 |
| OursV2 | continuous | 50 | 1.12× | 1 |
| OursV2R | continuous | 50 | 0.59× | 1 |
| B5 | continuous | 500 | 0.97× | 1 |
| B6 | continuous | 500 | 1.15× | 1 |
| B6R | continuous | 500 | 1.01× | 1 |
| OursV2 | continuous | 500 | 1.20× | 1 |
| OursV2R | continuous | 500 | 0.98× | 1 |
| B5 | continuous | 1000 | 0.98× | 1 |
| B6 | continuous | 1000 | 1.18× | 1 |
| B6R | continuous | 1000 | 1.01× | 1 |
| OursV2 | continuous | 1000 | 1.20× | 1 |
| OursV2R | continuous | 1000 | 1.01× | 1 |
| B5 | repeated | 10 | 1.13× | 1 |
| B6 | repeated | 10 | 0.36× | 1 |
| B6R | repeated | 10 | 1.00× | 1 |
| OursV2 | repeated | 10 | 1.02× | 1 |
| OursV2R | repeated | 10 | 1.00× | 1 |
| B5 | repeated | 50 | 0.98× | 1 |
| B6 | repeated | 50 | 0.23× | 1 |
| B6R | repeated | 50 | 1.02× | 1 |
| OursV2 | repeated | 50 | 0.99× | 1 |
| OursV2R | repeated | 50 | 0.96× | 1 |
| B5 | repeated | 100 | 1.01× | 1 |
| B6 | repeated | 100 | 0.26× | 1 |
| B6R | repeated | 100 | 1.05× | 1 |
| OursV2 | repeated | 100 | 0.99× | 1 |
| OursV2R | repeated | 100 | 0.95× | 1 |
| B5 | repeated | 500 | 1.04× | 1 |
| B6 | repeated | 500 | 1.14× | 1 |
| B6R | repeated | 500 | 1.37× | 1 |
| OursV2 | repeated | 500 | 1.13× | 1 |
| OursV2R | repeated | 500 | 0.70× | 1 |
| B5 | repeated | 1000 | 0.99× | 1 |
| B6 | repeated | 1000 | 1.11× | 1 |
| B6R | repeated | 1000 | 1.22× | 1 |
| OursV2 | repeated | 1000 | 1.11× | 1 |
| OursV2R | repeated | 1000 | 0.72× | 1 |
| B5 | scattered | 10 | 0.93× | 1 |
| B6 | scattered | 10 | 0.25× | 1 |
| B6R | scattered | 10 | 0.91× | 1 |
| OursV2 | scattered | 10 | 0.96× | 1 |
| OursV2R | scattered | 10 | 0.87× | 1 |
| B5 | scattered | 50 | 1.00× | 1 |
| B6 | scattered | 50 | 0.22× | 1 |
| B6R | scattered | 50 | 1.00× | 1 |
| OursV2 | scattered | 50 | 0.99× | 1 |
| OursV2R | scattered | 50 | 0.88× | 1 |
| B5 | scattered | 100 | 1.00× | 1 |
| B6 | scattered | 100 | 0.31× | 1 |
| B6R | scattered | 100 | 1.01× | 1 |
| OursV2 | scattered | 100 | 0.99× | 1 |
| OursV2R | scattered | 100 | 0.97× | 1 |
| B5 | scattered | 500 | 0.99× | 1 |
| B6 | scattered | 500 | 1.01× | 1 |
| B6R | scattered | 500 | 1.33× | 1 |
| OursV2 | scattered | 500 | 1.04× | 1 |
| OursV2R | scattered | 500 | 0.60× | 1 |
| B5 | scattered | 1000 | 0.99× | 1 |
| B6 | scattered | 1000 | 1.27× | 1 |
| B6R | scattered | 1000 | 1.52× | 1 |
| OursV2 | scattered | 1000 | 1.26× | 1 |
| OursV2R | scattered | 1000 | 0.84× | 1 |

## 口径

- 本地读 = 协调器直接读本节点 owned 分片；远程 = worker 读其本地分片并把数组回传。
- `remote_rpc_ms` 含网络、worker 读、序列化；`worker_read_ms` 为 worker 内部读取。
- `remote_bytes` 为 HTTP 响应体（数组），不是 COG 压缩字节；两者不能混称读放大率。
- 每个 query 的同一方法在同一协调器上执行；分片归属固定，无动态迁移。
