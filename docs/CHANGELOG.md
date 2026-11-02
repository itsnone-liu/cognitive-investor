# 实验条件变更记录

改实验条件（模型、费率、仓位上限、判定规则、数据目录）必须在这里留痕，否则历史不可比。

## 2026-11-02 初始化

- 账户：`alpha`，初始资金 100 万元，单票上限 15%，总仓位上限 80%，滑点 5bp，
  佣金 0.025%（最低 5 元），印花税卖出 0.05%，过户费 0.001%。
- 主模型：`bailian-deepseek-pro`（deepseek-v4-pro，百炼按量端点）。
- 交易时点模型：V1 只支持 `open`（次日开盘成交），不支持盘中。
- 起始认知：用户提供的宏观/微观两条种子 + Capital Decision Program 冻结结论 6 条，
  自 `scripts/seed_cognition.py` 写入，共 8 个节点、3 个活跃问题。
- 数据目录：汤圆 `/var/lib/ci-data`（首次落在 `~/ci-data`，23:17 迁移并切换
  `CI_CONFIG=config/prod.yaml`；此前仅 1 次运行记录，迁移后状态一致已核验）。
- fallback 能力判定：`model_not_found` / `does not exist` / `no permission`
  归为能力问题→切层；其余 bad_request 仍直接失败（避免掩盖我方参数错误）。
