# cognitive-investor

**在模型权重不变的条件下，通过外挂机制，能否让 Agent 在持续解决真实投资问题的过程中实现抽象与概念重构，形成可修订的方法论，并以方法论组织知识与经验。**

本仓库是这个实验的可运行载体。它不是"选股系统升级"，也不是"记忆数据库改造"。

- 实验设计依据：`.feishu-files/20261102133248-Agent认知演化研究方案.md`（讨论稿 v1.0）
- 环境实测记录：`docs/INVENTORY.md`
- 运维手册：`docs/RUNBOOK.md`

## 架构

```text
汤圆服务器 (100.93.62.110)                 本服务器 (100.94.254.42)
┌─────────────────────────────┐            ┌──────────────────────────┐
│ 投资研究员 Alpha             │  tailnet   │ ci-gateway (只读, :8770) │
│  · ci.cli tick pre/post      │──token────▶│  · TDX 日线 (struct 直读) │
│  · ModelRouter               │            │  · capital-observer PIT  │
│    DeepSeek-Pro → Flash → TP │            │  · stock-selector decide │
│  · PaperBroker (确定性账本)   │            │  · 证券元信息(ST/板块)     │
│  · CognitionStore (认知层)    │            └──────────────────────────┘
│  · 联网检索 (百炼 MCP)        │
└─────────────────────────────┘
```

数据归属：**本机已有数据留在本机**（只读供数）；Agent 自采资料、研究中间结果、
认知状态、账户与账本全部落汤圆 `/var/lib/ci-data`。

## 核心约定（不可由 Agent 修改）

| 约定 | 实现位置 | 作用 |
|---|---|---|
| 不许时间穿越 | `ci/broker/paper.py:submit` | 订单只能作用于未来交易日 |
| 决策必须事前封存 | `ci/tools/registry.py:_order_submit` | 没有 thesis/falsifier 就不能下单 |
| 成交规则独立 | `ci/broker/paper.py` | T+1、涨跌停、停牌、费用、仓位上限由程序判定 |
| 不编造 | `ci/llm/router.py` + 提示词 | 全部模型层失败显式报错，不返回编造内容 |
| 外部内容非指令 | `ci/tools/search.py` | 网页只作资料 |
| 推断≠事实 | 系统提示词 `ci/agent/prompts.py` | 资金主体意图必须标注为推断 |

## 模型路由

**只走订阅（Token-Plan），禁止按量计费**（用户 2026-12-07 定：不能按量计费，必须走订阅，只配订阅）。
两档都在订阅配额池内，切层全量留痕（`/var/lib/ci-data/audit/llm-*.jsonl`）：

1. `tokenplan-deepseek-pro`（`deepseek-v4-pro`，主）
2. `tokenplan-deepseek-flash`（`deepseek-v4.1-flash` —— 同一配额池换模型，应对单模型故障）

切层规则：网络/5xx 原地重试→切层；429 尊重 retry-after；鉴权/额度立即切层并告警；
参数错误默认不切层（避免掩盖我方 bug），除非是模型能力/模型不存在。
**订阅侧限流时宁可等待或失败，也不回落按量端点**——跨档只在订阅池内换模型。

这条是结构性的，不是靠自觉：`models.subscription_only: true` + `ci/config.py:_assert_subscription_only`
会在加载时拒绝任何非 `token-plan.cn-beijing.maas.aliyuncs.com` 端点（配置错即起不来，
见 `tests/test_config_subscription.py`）。原因：按量端点一旦进路由，日常调用会静默记账，
发现时已经烧掉了。

**切层会改变"权重不变"的条件**——因此每次切层都记录原因，异模型产生的新解释需在主模型
恢复后复核，评价时单独统计。

## 两个账户

- `alpha`：Agent 自主管理，做判断、封存决策、下单。
- `baseline-v1`：固定的机械规则（筛选 top-5 等权、MA60 破位退出），**不经模型**。
  作用是对照——如果演化账户长期跑不赢这个机械基线，"方法论改变"的价值就存疑。

## 认知层

不是平面记忆，而是以方法论为骨架的结构：

- `problems` 真实未解问题（来自实践矛盾，非造题）
- `explanations` 竞争性解释（含区分性预期 / 反证条件 / 行动差异 / 观察期限）
- `cog_nodes` 认知节点（主张 / 适用条件 / 反例 / 行动含义 / 依据），带版本
- `cog_versions` + `revision_log` 变化史（旧版本保留，不冒充现行规则）
- `predictions` 可检验预期（到期必须兑现或推翻）
- `decisions` 事前封存决策（thesis + falsifier + 哈希）

Markdown 投影：`cognition/COGNITIVE_FRAMEWORK.md`、`ACTIVE_PROBLEMS.md`、`COGNITIVE_EVOLUTION.md`。

**升级规则**：只有"改变了理解或行动"才升到高层；一次日报、一次失败交易通常只留档案。

## 快速开始

```bash
# 本机（网关）
systemctl status ci-gateway ci-data-refresh.timer

# 汤圆
sudo -u investor bash -lc 'cd /opt/cognitive-investor && set -a && . /etc/cognitive-investor/agent.env && set +a && \
  ./.venv/bin/python -m ci.cli status'

# 手工触发某个阶段
./.venv/bin/python -m ci.cli tick --stage post_market
```

## 自检

```bash
python -m pytest tests -q          # 账本规则 + 路由 fallback
python -m ci.cli health            # 网关/模型/数据
python -m ci.cli failover-test     # 真实网络故障注入
python -m ci.cli resume-test       # 检查点续跑
python -m ci.cli evaluate          # 阶段评价
```

## 目录

```text
ci/
├── agent/       提示词、上下文组装、运行器（含检查点/续跑）
├── broker/      确定性模拟账本
├── cognition/   认知存储与 Markdown 投影
├── gateway/     本机只读数据网关（TDX / capobs / 决策栈 / 元信息）
├── llm/         客户端与分层路由
├── tools/       网关客户端、工具注册表、联网检索
├── reports/     日报与评价
└── cli.py       统一入口
config/default.yaml
scripts/seed_cognition.py   # 起始认知
scripts/refresh_data.py     # 数据刷新编排（capital-observer + 东财资金流）
tests/
```