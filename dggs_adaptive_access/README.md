# DGGS 数据立方体研究工程

[项目首页](../README.md) · [研究路线](../docs/研究路线.md) · [实验记录](../docs/实验记录.md) · [复现与运行](../docs/复现与运行.md)

本目录包含逻辑立方体、索引、读算执行和基准研究代码。正式服务的运行入口位于平台工作区，本目录的 `archive/` 保存验收所用应用与配置快照。

| 目录 | 内容 |
|---|---|
| [src/dggs_aa](src/dggs_aa/) · [tests](tests/) | 研究实现、命令入口和正确性测试 |
| [scripts](scripts/) · [configs](configs/) | 批次脚本和实验配置 |
| [manifests](manifests/) · [results](results/) | 冻结输入、原始结果、汇总和校验清单 |
| [docs](docs/) | API、研究版接口与历史执行说明 |
| [reports](reports/README.md) · [archive](archive/) | 历史报告索引、版本化工程和部署快照 |

## 本地开发

使用 Python 3.11 或以上。以下命令从本目录执行。独立创建环境时，可用国内镜像安装研究包和测试依赖。

```bash
python3.12 -m venv .venv
.venv/bin/python -m pip install -e . pytest pyroaring s2sphere rhealpixdggs \
  -i https://mirrors.aliyun.com/pypi/simple/
.venv/bin/python -m pytest -q -p no:cacheprovider
```

这组命令用于完整研究副本。本机 `.16` 的测试范围和可用的 Python 入口见 [本机核验与复现](../docs/复现与运行.md#本机核验与复现)。研究 CLI 中的历史单机演示见 [基线阶段原说明](docs/LEGACY_README.md)。

## 接入与实验

- 正式部署、已有冻结查询和 API 文档见 [复现与运行](../docs/复现与运行.md) 与 [正式三节点的分组查询](docs/FORMAL_FACTOR_PLAN_API.md)。
- [研究版 Python 和 HTTP 接口](docs/INTEGRATION.md)、[早期分布式执行器](docs/DISTRIBUTED_DESIGN.md) 和 [V1.1 基线实施计划](docs/BASELINE_IMPLEMENTATION_PLAN.md) 描述各自版本的实现。
- 新实验从 `.16` 组织，`.13/.14` 工作节点使用已有数据，原始输出和记录落在 `.16`。在 [实验记录](../docs/实验记录.md) 追加结果和点评。
