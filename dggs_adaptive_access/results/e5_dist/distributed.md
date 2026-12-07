# 分布式 E0（协调器 + 多个 worker）

- 协调器：`inspur-PR2510R`
- workers：slave01 (http://10.136.1.13:8765), slave02 (http://10.136.1.14:8765)
- 配置：`/home/liyajun/projects/cube_research/dggs_adaptive_access/configs/e5_dist.yaml`
- 数据分片：`data/dist/catalog.json`
- 网络估计：RTT 0.3 ms，带宽 100.0 MB/s
- 运行：285 行，正确 285；查询 19 个

| 方法 | 中位 total ms | 规划 ms | 本地读 ms | 远程 RPC ms | worker 读 ms | 远程字节 MiB | 远程单元 | 远程资产 |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| B3 | 390.6 | 1.01 | 0.0 | 171.7 | 144.9 | 0.38 | 100 | 6 |
| B5 | 399.1 | 15.68 | 0.0 | 171.3 | 140.3 | 0.37 | 99 | 6 |
| B6 | 1120.0 | 1.48 | 0.0 | 163.8 | 35.4 | 11.00 | 11 | 6 |
| Ours | 391.4 | 6.97 | 0.0 | 98.4 | 33.2 | 0.99 | 10 | 6 |
| OursA5 | 1109.4 | 7.30 | 0.0 | 126.7 | 36.4 | 9.00 | 9 | 6 |

## 相对分布式 B3 的配对中位加速

| 方法 | 场景 | 规模 | 中位加速 | batch |
|---|---|---:|---:|---:|
| B5 | clustered | 10 | 1.04× | 1 |
| B6 | clustered | 10 | 0.55× | 1 |
| Ours | clustered | 10 | 1.01× | 1 |
| OursA5 | clustered | 10 | 0.54× | 1 |
| B5 | clustered | 50 | 1.01× | 1 |
| B6 | clustered | 50 | 0.79× | 1 |
| Ours | clustered | 50 | 1.13× | 1 |
| OursA5 | clustered | 50 | 0.86× | 1 |
| B5 | clustered | 100 | 0.98× | 1 |
| B6 | clustered | 100 | 0.76× | 1 |
| Ours | clustered | 100 | 0.76× | 1 |
| OursA5 | clustered | 100 | 0.76× | 1 |
| B5 | clustered | 500 | 0.98× | 1 |
| B6 | clustered | 500 | 1.06× | 1 |
| Ours | clustered | 500 | 1.15× | 1 |
| OursA5 | clustered | 500 | 1.12× | 1 |
| B5 | clustered | 1000 | 0.95× | 1 |
| B6 | clustered | 1000 | 1.10× | 1 |
| Ours | clustered | 1000 | 1.14× | 1 |
| OursA5 | clustered | 1000 | 1.14× | 1 |
| B5 | continuous | 10 | 1.02× | 1 |
| B6 | continuous | 10 | 0.72× | 1 |
| Ours | continuous | 10 | 1.18× | 1 |
| OursA5 | continuous | 10 | 0.92× | 1 |
| B5 | continuous | 50 | 0.97× | 1 |
| B6 | continuous | 50 | 0.91× | 1 |
| Ours | continuous | 50 | 1.05× | 1 |
| OursA5 | continuous | 50 | 0.91× | 1 |
| B5 | continuous | 500 | 0.98× | 1 |
| B6 | continuous | 500 | 1.17× | 1 |
| Ours | continuous | 500 | 1.21× | 1 |
| OursA5 | continuous | 500 | 1.18× | 1 |
| B5 | continuous | 1000 | 0.97× | 1 |
| B6 | continuous | 1000 | 1.18× | 1 |
| Ours | continuous | 1000 | 1.21× | 1 |
| OursA5 | continuous | 1000 | 1.21× | 1 |
| B5 | repeated | 10 | 0.92× | 1 |
| B6 | repeated | 10 | 0.43× | 1 |
| Ours | repeated | 10 | 0.95× | 1 |
| OursA5 | repeated | 10 | 0.43× | 1 |
| B5 | repeated | 50 | 0.98× | 1 |
| B6 | repeated | 50 | 0.37× | 1 |
| Ours | repeated | 50 | 1.01× | 1 |
| OursA5 | repeated | 50 | 0.36× | 1 |
| B5 | repeated | 100 | 1.02× | 1 |
| B6 | repeated | 100 | 0.45× | 1 |
| Ours | repeated | 100 | 0.98× | 1 |
| OursA5 | repeated | 100 | 0.47× | 1 |
| B5 | repeated | 500 | 1.06× | 1 |
| B6 | repeated | 500 | 0.86× | 1 |
| Ours | repeated | 500 | 0.85× | 1 |
| OursA5 | repeated | 500 | 0.85× | 1 |
| B5 | repeated | 1000 | 0.99× | 1 |
| B6 | repeated | 1000 | 0.89× | 1 |
| Ours | repeated | 1000 | 0.87× | 1 |
| OursA5 | repeated | 1000 | 0.88× | 1 |
| B5 | scattered | 10 | 0.92× | 1 |
| B6 | scattered | 10 | 0.39× | 1 |
| Ours | scattered | 10 | 0.96× | 1 |
| OursA5 | scattered | 10 | 0.42× | 1 |
| B5 | scattered | 50 | 1.00× | 1 |
| B6 | scattered | 50 | 0.39× | 1 |
| Ours | scattered | 50 | 0.95× | 1 |
| OursA5 | scattered | 50 | 0.39× | 1 |
| B5 | scattered | 100 | 0.98× | 1 |
| B6 | scattered | 100 | 0.30× | 1 |
| Ours | scattered | 100 | 1.00× | 1 |
| OursA5 | scattered | 100 | 0.30× | 1 |
| B5 | scattered | 500 | 0.99× | 1 |
| B6 | scattered | 500 | 0.75× | 1 |
| Ours | scattered | 500 | 0.78× | 1 |
| OursA5 | scattered | 500 | 0.75× | 1 |
| B5 | scattered | 1000 | 0.98× | 1 |
| B6 | scattered | 1000 | 1.07× | 1 |
| Ours | scattered | 1000 | 1.07× | 1 |
| OursA5 | scattered | 1000 | 1.07× | 1 |

## 口径

- 本地读 = 协调器直接读本节点 owned 分片；远程 = worker 读其本地分片并把数组回传。
- `remote_rpc_ms` 含网络、worker 读、序列化；`worker_read_ms` 为 worker 内部读取。
- `remote_bytes` 为 HTTP 响应体（数组），不是 COG 压缩字节；两者不能混称读放大率。
- 每个 query 的同一方法在同一协调器上执行；分片归属固定，无动态迁移。
