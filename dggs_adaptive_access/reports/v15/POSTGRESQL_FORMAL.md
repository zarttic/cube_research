# COG + PostgreSQL 正式存储验收

| 服务 | PostgreSQL 所在节点 | 数据库 |
|---|---|---|
| `.16:8101` 协调器 | `.13`，PostgreSQL 16.10 | `sandcube_coord` |
| `.13` worker | `.13`，PostgreSQL 16.10 | `sandcube_w13` |
| `.14` worker | `.14`，PostgreSQL 12.22 | `sandcube_w14` |

产品、版本化切片、布局、范围、窗口、格网统计和运行记录存入 PostgreSQL。影像继续以 COG 留在各 worker 上。两个 worker 使用本地 Unix socket，协调器通过 SSH 转发访问 `.13` 的数据库 socket。三个 PostgreSQL 库分别对应一个服务和数据库角色。现有工作台的业务和账户目录独立于 sandcube 存储。

迁移时停止旧服务写入，对源目录做一致性快照。八张表逐行比较行数和内容 SHA-256。协调器迁移了 177 条切片、1,153 条窗口和 64,477 条格网统计，两台 worker 分别迁移 336 和 129 条格网统计。旧 sandcube 数据库快照保存在各服务主机的迁移归档中。用 `deploy/backup-cube-catalogs.sh` 验证了三个 PostgreSQL 库的 `pg_dump` 输出。 [协调器迁移清单](../../archive/system_postgresql_20261204/evidence/coord.json) [w13 迁移清单](../../archive/system_postgresql_20261204/evidence/w13.json) [w14 迁移清单](../../archive/system_postgresql_20261204/evidence/w14.json)

正式复测使用 D0-M 和 D2 的冻结输入，覆盖原生及混合 H3 层级、单及双 worker。8 个案例各跑 3 次，查询计划、窗口和格网统计哈希均与迁移前一致。3 个服务的健康接口返回 `storage=postgresql` 和 `rasterFormat=COG`。sandcube 的 22 项回归测试通过。 [正式复测原始记录](../../results/v15/raw/factorized_formal_postgresql_20261204T085730Z.json)

在 `.16` 的研究仓目录中可重放正式查询。使用已配置的 `SANDCUBE_TOKEN` 和平台环境。

```bash
run=$(date -u +%Y%m%dT%H%M%SZ)
/home/liyajun/projects/sand_platform/.venv/bin/python scripts/verify_formal_factorized.py \
  --storage-run results/v15/raw/storage_formal_20261204T055212Z.json \
  --before results/v15/raw/factorized_formal_20261204T070458Z.json \
  --out "results/v15/raw/factorized_formal_postgresql_$run.json"
```

应用与部署文件快照保存在 `archive/system_postgresql_20261204/`。迁移脚本读取一致性源快照和 `SANDCUBE_DATABASE_URL`，按主键次序校验目标内容。现场切换后，已有服务可通过 `sandcube-coordinator.service` 或节点部署脚本启动。
