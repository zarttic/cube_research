# 分布式 E0（协调器 + 多个 worker）

- 协调器：`inspur-PR2510R`
- workers：slave01 (http://10.136.1.13:8765), slave02 (http://10.136.1.14:8765)
- 配置：`/home/liyajun/projects/cube_research/dggs_adaptive_access/configs/dist_direct.yaml`
- 数据分片：`data/dist/catalog.json`
- 网络估计：RTT 0.3 ms，带宽 100.0 MB/s
- 运行：204 行，正确 204；查询 17 个

| 方法 | 中位 total ms | 规划 ms | 本地读 ms | 远程 RPC ms | worker 读 ms | 远程字节 MiB | 远程单元 | 远程资产 |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| B3 | 215.2 | 0.59 | 0.0 | 104.2 | 95.7 | 0.18 | 50 | 4 |
| B5 | 171.2 | 4.60 | 0.0 | 61.5 | 50.0 | 0.18 | 13 | 4 |
| B6 | 238.0 | 0.55 | 0.0 | 191.9 | 52.0 | 12.00 | 12 | 4 |
| Ours | 181.3 | 2.38 | 0.0 | 64.5 | 52.8 | 0.22 | 12 | 4 |

## 相对分布式 B3 的配对中位加速

| 方法 | 场景 | 规模 | 中位加速 | batch |
|---|---|---:|---:|---:|
| B5 | clustered | 10 | 1.03× | 2 |
| B6 | clustered | 10 | 0.59× | 2 |
| Ours | clustered | 10 | 1.03× | 2 |
| B5 | clustered | 50 | 1.00× | 2 |
| B6 | clustered | 50 | 0.82× | 2 |
| Ours | clustered | 50 | 0.93× | 2 |
| B5 | continuous | 50 | 1.26× | 1 |
| B6 | continuous | 50 | 0.97× | 1 |
| Ours | continuous | 50 | 1.24× | 1 |
| B5 | repeated | 10 | 1.01× | 2 |
| B6 | repeated | 10 | 0.41× | 2 |
| Ours | repeated | 10 | 0.95× | 2 |
| B5 | repeated | 50 | 1.06× | 2 |
| B6 | repeated | 50 | 0.36× | 2 |
| Ours | repeated | 50 | 0.99× | 2 |
| B5 | repeated | 100 | 1.01× | 2 |
| B6 | repeated | 100 | 0.37× | 2 |
| Ours | repeated | 100 | 1.00× | 2 |
| B5 | scattered | 10 | 0.98× | 2 |
| B6 | scattered | 10 | 0.39× | 2 |
| Ours | scattered | 10 | 1.00× | 2 |
| B5 | scattered | 50 | 0.99× | 2 |
| B6 | scattered | 50 | 0.31× | 2 |
| Ours | scattered | 50 | 1.00× | 2 |
| B5 | scattered | 100 | 0.99× | 2 |
| B6 | scattered | 100 | 0.32× | 2 |
| Ours | scattered | 100 | 1.00× | 2 |

## 口径

- 本地读 = 协调器直接读本节点 owned 分片；远程 = worker 读其本地分片并把数组回传。
- `remote_rpc_ms` 含网络、worker 读、序列化；`worker_read_ms` 为 worker 内部读取。
- `remote_bytes` 为 HTTP 响应体（数组），不是 COG 压缩字节；两者不能混称读放大率。
- 每个 query 的同一方法在同一协调器上执行；分片归属固定，无动态迁移。
