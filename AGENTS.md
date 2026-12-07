# Repository Guidelines

## 项目结构

- 在 `dggs_adaptive_access/` 中，研究实现和 CLI 位于 `src/dggs_aa/`，测试位于 `tests/`。批次脚本和配置分别位于 `scripts/` 和 `configs/`。冻结输入在 `manifests/`，日志和结果在 `results/`，历史报告和部署快照见 [归档索引](dggs_adaptive_access/reports/README.md)。
- 从 [项目首页](README.md) 查阅全仓导航。[研究路线](docs/研究路线.md) 维护五项成果、当前判断和待验证问题。[论文章节](thesis/README.md) 包含正文、图表素材和编译入口。

## 安装、运行与测试

在 `dggs_adaptive_access/` 下使用 Python 3.11 或以上的虚拟环境。

```bash
python -m pip install -e . pytest pyroaring s2sphere rhealpixdggs
dggs-aa --help
python -m pytest -q -p no:cacheprovider
```

这三条命令依次安装研究包和测试依赖、列出 CLI 子命令、运行测试。可用 `python -m pytest tests/test_grid.py` 单独核验格网逻辑。`.16` 的研究副本缺少部分索引模块和历史数据，按文档选择本机测试子集或归档源码。 [复现与运行](docs/复现与运行.md#本机核验与复现)

## 代码与测试约定

Python 使用四空格缩进，模块、函数和变量使用 `snake_case`。pytest 文件和函数使用 `test_` 前缀，共享夹具放在 `tests/conftest.py`。改动索引、规划或读算时，按涉及的语义核验资产关联、窗口、像元、掩膜或统计状态。

## 正式运行与实验归档

- 在 `10.136.1.16` 修改代码和文档、组织实验并归档产物。正式实验使用已部署的协调器 `127.0.0.1:8101`。工作节点 `10.136.1.13` 和 `10.136.1.14` 使用各自已有影像计算并回传输出。正式部署使用 COG 和 PostgreSQL，目录与像元后端可独立对照。沿用已有 SSH 配置和平台环境，凭据留在配置渠道。
- 开跑前记录冻结输入、对照、节点、版本、缓存、正确性标准和测量边界。独立 SSH 诊断注明执行器、接口和计时边界。分别记录工作节点与端到端时间、应用逻辑字节与物理读量、观测值与估计值。
- 每批使用独立输出路径，保留失败、退化、复跑、原始结果和校验清单。在 [实验记录](docs/实验记录.md) 追加复现入口、证据和点评。研究判断变化时更新 [研究路线](docs/研究路线.md)。论文数字引用实验编号和原始证据，并注明实测条件。

## 提交与评审

提交摘要写明改动对象和目的。评审说明列出验证命令、结果及未能覆盖的场景。有实验或论文数字变更时，附实验编号和证据路径。
