# 分布式 E0（协调器 + 多个 worker）

- 协调器：`inspur-PR2510R`
- workers：slave01 (http://10.136.1.13:8765), slave02 (http://10.136.1.14:8765)
- 配置：`/home/liyajun/projects/cube_research/dggs_adaptive_access/configs/dist_direct.yaml`
- 数据分片：`data/dist/catalog.json`
- 网络估计：RTT 0.3 ms，带宽 100.0 MB/s
- 运行：228 行，正确 228；查询 19 个

| 方法 | 中位 total ms | 规划 ms | 本地读 ms | 远程 RPC ms | worker 读 ms | 远程字节 MiB | 远程单元 | 远程资产 |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| B3 | 382.9 | 1.26 | 0.0 | 168.2 | 141.4 | 0.38 | 100 | 6 |
| B5 | 397.7 | 15.48 | 0.0 | 174.2 | 140.7 | 0.37 | 99 | 6 |
| B6 | 1121.9 | 1.46 | 0.0 | 180.0 | 37.0 | 11.00 | 11 | 6 |
| Ours | 451.8 | 10.25 | 0.0 | 83.9 | 34.1 | 2.24 | 8 | 6 |

## 相对分布式 B3 的配对中位加速

| 方法 | 场景 | 规模 | 中位加速 | batch |
|---|---|---:|---:|---:|
| B5 | clustered | 10 | 0.99× | 1 |
| B6 | clustered | 10 | 0.49× | 1 |
| Ours | clustered | 10 | 0.98× | 1 |
| B5 | clustered | 50 | 1.00× | 1 |
| B6 | clustered | 50 | 0.76× | 1 |
| Ours | clustered | 50 | 1.00× | 1 |
| B5 | clustered | 100 | 0.98× | 1 |
| B6 | clustered | 100 | 0.75× | 1 |
| Ours | clustered | 100 | 0.94× | 1 |
| B5 | clustered | 500 | 0.98× | 1 |
| B6 | clustered | 500 | 1.06× | 1 |
| Ours | clustered | 500 | 1.18× | 1 |
| B5 | clustered | 1000 | 0.95× | 1 |
| B6 | clustered | 1000 | 1.09× | 1 |
| Ours | clustered | 1000 | 1.15× | 1 |
| B5 | continuous | 10 | 1.00× | 1 |
| B6 | continuous | 10 | 0.67× | 1 |
| Ours | continuous | 10 | 1.11× | 1 |
| B5 | continuous | 50 | 0.99× | 1 |
| B6 | continuous | 50 | 0.94× | 1 |
| Ours | continuous | 50 | 1.05× | 1 |
| B5 | continuous | 500 | 0.97× | 1 |
| B6 | continuous | 500 | 1.16× | 1 |
| Ours | continuous | 500 | 1.21× | 1 |
| B5 | continuous | 1000 | 0.96× | 1 |
| B6 | continuous | 1000 | 1.18× | 1 |
| Ours | continuous | 1000 | 1.24× | 1 |
| B5 | repeated | 10 | 1.04× | 1 |
| B6 | repeated | 10 | 0.43× | 1 |
| Ours | repeated | 10 | 0.99× | 1 |
| B5 | repeated | 50 | 1.02× | 1 |
| B6 | repeated | 50 | 0.36× | 1 |
| Ours | repeated | 50 | 0.90× | 1 |
| B5 | repeated | 100 | 1.02× | 1 |
| B6 | repeated | 100 | 0.44× | 1 |
| Ours | repeated | 100 | 0.90× | 1 |
| B5 | repeated | 500 | 1.05× | 1 |
| B6 | repeated | 500 | 0.87× | 1 |
| Ours | repeated | 500 | 0.97× | 1 |
| B5 | repeated | 1000 | 0.99× | 1 |
| B6 | repeated | 1000 | 0.88× | 1 |
| Ours | repeated | 1000 | 0.95× | 1 |
| B5 | scattered | 10 | 0.94× | 1 |
| B6 | scattered | 10 | 0.39× | 1 |
| Ours | scattered | 10 | 0.90× | 1 |
| B5 | scattered | 50 | 0.96× | 1 |
| B6 | scattered | 50 | 0.37× | 1 |
| Ours | scattered | 50 | 0.95× | 1 |
| B5 | scattered | 100 | 0.96× | 1 |
| B6 | scattered | 100 | 0.29× | 1 |
| Ours | scattered | 100 | 0.85× | 1 |
| B5 | scattered | 500 | 0.99× | 1 |
| B6 | scattered | 500 | 0.73× | 1 |
| Ours | scattered | 500 | 0.85× | 1 |
| B5 | scattered | 1000 | 0.99× | 1 |
| B6 | scattered | 1000 | 1.06× | 1 |
| Ours | scattered | 1000 | 1.14× | 1 |

## 口径

- 本地读 = 协调器直接读本节点 owned 分片；远程 = worker 读其本地分片并把数组回传。
- `remote_rpc_ms` 含网络、worker 读、序列化；`worker_read_ms` 为 worker 内部读取。
- `remote_bytes` 为 HTTP 响应体（数组），不是 COG 压缩字节；两者不能混称读放大率。
- 每个 query 的同一方法在同一协调器上执行；分片归属固定，无动态迁移。
