# 分布式 E0（协调器 + 多个 worker）

- 协调器：`inspur-PR2510R`
- workers：slave01 (http://10.136.1.13:8765), slave02 (http://10.136.1.14:8765)
- 配置：`/home/liyajun/projects/cube_research/dggs_adaptive_access/configs/e5_dist.yaml`
- 数据分片：`data/dist/catalog.json`
- 网络估计：RTT 0.3 ms，带宽 100.0 MB/s
- 运行：285 行，正确 285；查询 19 个

| 方法 | 中位 total ms | 规划 ms | 本地读 ms | 远程 RPC ms | worker 读 ms | 远程字节 MiB | 远程单元 | 远程资产 |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| B3 | 405.0 | 1.07 | 0.0 | 177.0 | 148.1 | 0.38 | 100 | 6 |
| B5 | 407.0 | 14.86 | 0.0 | 171.0 | 140.2 | 0.37 | 99 | 6 |
| B6 | 1109.8 | 1.49 | 0.0 | 165.4 | 34.8 | 11.00 | 11 | 6 |
| Ours | 453.5 | 10.22 | 0.0 | 83.0 | 33.7 | 2.12 | 8 | 6 |
| OursA5 | 1096.6 | 10.32 | 0.0 | 103.7 | 33.4 | 6.56 | 8 | 6 |

## 相对分布式 B3 的配对中位加速

| 方法 | 场景 | 规模 | 中位加速 | batch |
|---|---|---:|---:|---:|
| B5 | clustered | 10 | 0.99× | 1 |
| B6 | clustered | 10 | 0.51× | 1 |
| Ours | clustered | 10 | 0.94× | 1 |
| OursA5 | clustered | 10 | 0.58× | 1 |
| B5 | clustered | 50 | 1.04× | 1 |
| B6 | clustered | 50 | 0.78× | 1 |
| Ours | clustered | 50 | 1.02× | 1 |
| OursA5 | clustered | 50 | 0.79× | 1 |
| B5 | clustered | 100 | 0.98× | 1 |
| B6 | clustered | 100 | 0.77× | 1 |
| Ours | clustered | 100 | 0.96× | 1 |
| OursA5 | clustered | 100 | 0.95× | 1 |
| B5 | clustered | 500 | 0.99× | 1 |
| B6 | clustered | 500 | 1.06× | 1 |
| Ours | clustered | 500 | 1.18× | 1 |
| OursA5 | clustered | 500 | 1.14× | 1 |
| B5 | clustered | 1000 | 0.95× | 1 |
| B6 | clustered | 1000 | 1.10× | 1 |
| Ours | clustered | 1000 | 1.15× | 1 |
| OursA5 | clustered | 1000 | 1.14× | 1 |
| B5 | continuous | 10 | 1.02× | 1 |
| B6 | continuous | 10 | 0.71× | 1 |
| Ours | continuous | 10 | 1.13× | 1 |
| OursA5 | continuous | 10 | 0.95× | 1 |
| B5 | continuous | 50 | 0.98× | 1 |
| B6 | continuous | 50 | 0.92× | 1 |
| Ours | continuous | 50 | 1.04× | 1 |
| OursA5 | continuous | 50 | 0.90× | 1 |
| B5 | continuous | 500 | 0.97× | 1 |
| B6 | continuous | 500 | 1.17× | 1 |
| Ours | continuous | 500 | 1.21× | 1 |
| OursA5 | continuous | 500 | 1.18× | 1 |
| B5 | continuous | 1000 | 0.96× | 1 |
| B6 | continuous | 1000 | 1.18× | 1 |
| Ours | continuous | 1000 | 1.24× | 1 |
| OursA5 | continuous | 1000 | 1.24× | 1 |
| B5 | repeated | 10 | 0.96× | 1 |
| B6 | repeated | 10 | 0.43× | 1 |
| Ours | repeated | 10 | 0.91× | 1 |
| OursA5 | repeated | 10 | 0.50× | 1 |
| B5 | repeated | 50 | 1.00× | 1 |
| B6 | repeated | 50 | 0.37× | 1 |
| Ours | repeated | 50 | 0.94× | 1 |
| OursA5 | repeated | 50 | 0.37× | 1 |
| B5 | repeated | 100 | 1.01× | 1 |
| B6 | repeated | 100 | 0.44× | 1 |
| Ours | repeated | 100 | 0.91× | 1 |
| OursA5 | repeated | 100 | 0.47× | 1 |
| B5 | repeated | 500 | 1.05× | 1 |
| B6 | repeated | 500 | 0.85× | 1 |
| Ours | repeated | 500 | 0.97× | 1 |
| OursA5 | repeated | 500 | 0.97× | 1 |
| B5 | repeated | 1000 | 0.99× | 1 |
| B6 | repeated | 1000 | 0.89× | 1 |
| Ours | repeated | 1000 | 0.96× | 1 |
| OursA5 | repeated | 1000 | 0.96× | 1 |
| B5 | scattered | 10 | 0.90× | 1 |
| B6 | scattered | 10 | 0.39× | 1 |
| Ours | scattered | 10 | 0.94× | 1 |
| OursA5 | scattered | 10 | 0.43× | 1 |
| B5 | scattered | 50 | 1.00× | 1 |
| B6 | scattered | 50 | 0.41× | 1 |
| Ours | scattered | 50 | 0.96× | 1 |
| OursA5 | scattered | 50 | 0.41× | 1 |
| B5 | scattered | 100 | 1.00× | 1 |
| B6 | scattered | 100 | 0.32× | 1 |
| Ours | scattered | 100 | 0.89× | 1 |
| OursA5 | scattered | 100 | 0.32× | 1 |
| B5 | scattered | 500 | 0.99× | 1 |
| B6 | scattered | 500 | 0.76× | 1 |
| Ours | scattered | 500 | 0.89× | 1 |
| OursA5 | scattered | 500 | 0.89× | 1 |
| B5 | scattered | 1000 | 0.98× | 1 |
| B6 | scattered | 1000 | 1.08× | 1 |
| Ours | scattered | 1000 | 1.17× | 1 |
| OursA5 | scattered | 1000 | 1.16× | 1 |

## 口径

- 本地读 = 协调器直接读本节点 owned 分片；远程 = worker 读其本地分片并把数组回传。
- `remote_rpc_ms` 含网络、worker 读、序列化；`worker_read_ms` 为 worker 内部读取。
- `remote_bytes` 为 HTTP 响应体（数组），不是 COG 压缩字节；两者不能混称读放大率。
- 每个 query 的同一方法在同一协调器上执行；分片归属固定，无动态迁移。
