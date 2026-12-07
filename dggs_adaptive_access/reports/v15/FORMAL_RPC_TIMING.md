# 正式协调器的 RPC 与读取计时

在 `.16:8101` 上复用 D0-M 和 D2 已登记资产与冻结查询。平面计划展开、窗口、像元统计哈希与正式验收批次一致。八个案例各运行三次，每次验证预计的 worker 均实际参与。

协调器记录对每个 worker 调用统计端点的墙钟时间 `rpcMs`。Worker 的 `readMs` 为读取器内部读耗时。RPC 包含 worker 执行、传输和客户端处理，两者差值不能单独解释为网络耗时。

以下为原始记录定位及复测方法。

- 原始文件 `results/v15/raw/factorized_formal_rpc_20261204T073352Z.json`，SHA-256 `9659b056e202cb185ddd0fdd4d016b99a8d39cb61d0cd3c0fb0952cedeec51b0`。
- 代码快照 `archive/system_factorized_20261204/engine.coordinator_rpc.py`。Worker 保持已验收的 `engine.py`。
- 在正式协调器按 `docs/FORMAL_FACTOR_PLAN_API.md` 设置环境并执行 `scripts/verify_formal_factorized.py`，将已验收批次作为 `--before`。逐轮检查 `runs[].stats.remoteRuns[].rpcMs` 及对应 `run.stats.readMs`。

各节点的读耗时与 RPC 往返以原始记录为准，前者在所有成功调用中均不大于后者。
