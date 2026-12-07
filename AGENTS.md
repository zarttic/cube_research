# 基础研究工作树

- `main` 保留本地 H3／COG 单机基线。论文、扩展实验和线上部署维护在 `research/thesis`，不加入本分支。
- 研究包在 `dggs_adaptive_access/src/dggs_aa/`，测试在 `dggs_adaptive_access/tests/`。使用 Python 3.11 或以上。
- 用 `configs/smoke.yaml` 验证完整单机流程。生成的栅格、计时结果和报告不提交。修改格网、窗口或读取策略时，先校验原生像元和掩膜，再报告性能。
