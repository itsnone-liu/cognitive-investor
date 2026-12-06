# V3 P1 迁移与服务契约

**版本**：v0.1（P1 设计，未实施）
**前置**：`00-baseline-manifest.md`（基线）、`02-runtime-contract.md`（边界）
**前提事实**：最终 Agent（A/B/DSH/飞书/预算）在**本机** 100.94.254.42；汤圆只保留账本、`ci.db`、只读数据网关和**受限交易服务**。见 02 §2.0。

---

## 1. 目标拓扑

```
本机 100.94.254.42                        汤圆 100.93.62.110
┌──────────────────────────┐              ┌────────────────────────────┐
│ DSH runtime（唯一 agent）│  tailnet     │ ci-ledger-svc（受限服务）   │
│  A 认知 / B 目标          │──HTTPS──────▶│  · 阶段令牌签发/校验        │
│  预算网关（唯一出口）     │  只 6 个端点 │  · 订单准入（占用/窗口/T+1）│
│  飞书 outbox/inbox        │              │  · 成交执行 + 结算          │
│  研究区（隔离工作区）     │◀─────────────│  · ci.db（唯一写者）        │
└──────────────────────────┘              └────────────────────────────┘
        │                                          ▲
        └──────── ci-gateway:8770（只读数据）──────┘
```

**硬边界**：

- 本机 **不挂载** `ci.db`，不持有 Broker 写权限；一切账本变更只经服务。
- 汤圆 **不跑 agent 循环**：V1 的 `runner.py` 与 16 个定时器在切换后停用（仅作回滚）。
- 服务以 `investor` 用户运行，`MemoryMax=300M`（汤圆仅 2 核/可用 2.7G，须与 thesis-web 共存）。

---

## 2. 服务接口（仅 6 个端点）

所有请求需 `Authorization: Bearer <service_token>`，且 token 由本机预算网关持有；服务端校验来源 IP 属 tailnet 白名单。

| 方法 | 路径 | 语义 |
|---|---|---|
| GET | `/v3/health` | 服务/库/时区/最近结算日；用于健康门（必须验证"能读能写"而非仅进程存活） |
| GET | `/v3/account/{acct}` | cash、positions（含 available_qty）、nav、回撤、pending 订单、**available_cash（已扣未成交买单占用）** |
| GET | `/v3/orders?date=` | 当日订单与状态（含拒绝理由，供 A 学习） |
| POST | `/v3/authorize` | 登记交易授权：`{decision_id, thesis_digest, falsifier, cognition_version, model_version, root_goal_version}` → 服务端 append-only 保存 |
| POST | `/v3/orders` | 下单：`{acct, code, side, qty, trade_date, order_type, decision_id, ref_price, stage_token}` |
| POST | `/v3/execute` | 执行：`{trade_date, channel}`（`open`/`pm_open`/`close`） |
| POST | `/v3/settle` | 结算：`{trade_date, unfreeze}` |

**为什么需要 `/v3/authorize`**：V3 的认知库在**本机**（A），但"没有 thesis/falsifier 不许下单"这条不变量必须留在信任边界内的服务侧。做法是：本机先 `decision_seal`（写 A 的库），再把摘要 + falsifier 提交给服务登记；服务只存摘要不存全文，下单时校验摘要存在且非空。这样汤圆不需要认知库，也无法被本机伪造"事后补理由"（摘要一旦登记不可改）。

---

## 3. 阶段令牌

```
StageToken {
  v: 1,
  acct: "alpha",
  trade_date: "2026-12-08",
  stage: "pre_market" | "noon" | "tail" | "post_market",
  channel: "open" | "pm_open" | "close",      # 决定允许的 order_type
  task_id: "<uuid>",                           # 绑定本机具体任务
  issued_at, expires_at,                       # 窗口结束即失效
  nonce, sig                                   # 服务私钥签名
}
```

规则：

1. 服务在阶段开始时**为本机当前任务**签发一枚，一次性使用（`nonce` 落库，重放即拒）。
2. `POST /v3/orders` 的 `order_type` 必须等于令牌 `channel`，否则拒绝——这从根上消灭"跨通道换仓"的误用（02 §5）。
3. 研究任务永远拿不到令牌：签发接口只对调度器身份开放，且 `task_id` 必须属于该阶段任务。
4. 令牌过期/账户/日期/阶段不符 → 拒绝并留痕（H02）。

---

## 4. 幂等与并发

- 订单幂等键：`f"{trade_date}:{code}:{side}:{qty}:{order_type}:{decision_id}"`，服务侧唯一索引；重复提交返回已有状态（现有 `OrderRequest.key()` 语义保留，补 `decision_id`）。
- 执行幂等：`execute` 以 `(order_id, trade_date)` 去重，重复调用不重复成交（现有 `fills` 查重保留）。
- 并发：单一写者（服务进程）；研究侧所有读取走 `GET`，不允许长事务。
- 阶段锁：同一 `(acct, trade_date, stage)` 同时只允许一个 `POST /v3/orders` 会话（服务侧互斥）。

---

## 5. 数据库变更（只增列/增表，不破坏历史）

```sql
ALTER TABLE orders ADD COLUMN est_notional REAL;        -- B3，已实现
CREATE TABLE trade_authorizations(                       -- 新增：服务侧授权留痕
  decision_id TEXT PRIMARY KEY, acct TEXT, thesis_digest TEXT,
  falsifier TEXT NOT NULL, cognition_version TEXT, model_version TEXT,
  root_goal_version TEXT, created_at TEXT);
CREATE TABLE stage_tokens(                               -- 新增：令牌一次性
  nonce TEXT PRIMARY KEY, acct TEXT, trade_date TEXT, stage TEXT,
  channel TEXT, task_id TEXT, issued_at TEXT, expires_at TEXT, used_at TEXT);
```

历史行不回填（`est_notional` 为 NULL 视为 0 占用，02 §5 已说明）。

---

## 6. 迁移步骤（P1-1 → P1-8）

| 步骤 | 内容 | 完成判据 |
|---|---|---|
| P1-1 | 汤圆建 `ci-ledger-svc`（同 `paper.py` 核心，去掉 runner/scheduler），systemd 单元 `MemoryMax=300M` | `GET /v3/health` 返回库版本与最近结算日 |
| P1-2 | 本机建 v3 工作区 + 配置（只读根目标/风控/预算），网络白名单 | 单测覆盖 6 端点契约 |
| P1-3 | **对账验证**：本机对 `GET /v3/account` 与汤圆 `ci.cli status` 逐字段比对 | 差异为 0 |
| P1-4 | 只读影子模式：本机按真实调度跑决策，但 `POST /orders` 指向**影子账户** `alpha-shadow` | 影子账户与 V1 同时段决策对比表 |
| P1-5 | 预算网关上线（单一出口 + 两阶段记账），A 的夜间学习接入 | 单日 token 归属可核，跨日/重试/子 Agent 不漏记 |
| P1-6 | 阶段令牌联调：窗口外/跨通道/重放三类拒绝用例 | H02 全部通过 |
| P1-7 | 故障注入：服务挂、库锁、网络断、断电重启 | 无重复订单、无重复成交（H05/H08） |
| P1-8 | 按用户批准切换：停 V1 定时器 → 开 V3 正式交易 | 切换日登记为实验区间起点 |

**V1 代码冻结在 `5754f88`（12-02 尾盘通道版），不升级到新账本语义**——两者成交语义不同，切换前后收益不可拼接（02 §2.0）。

---

## 7. 回滚

1. 停本机 v3 runtime（暂停开关 → 停止所有模型调用）；
2. 启动 V1 定时器（`systemctl enable --now ci-*.timer`），代码仍是 12-02 版；
3. 数据库无需回滚（只增列/增表，旧代码忽略新列）；
4. 若已产生 V3 订单：执行 `POST /v3/settle` 收口 → 导出当日对账表 → 标记实验区间结束。

回滚演练必须在 P1-7 完成，不接受"文档上能回滚"。

---

## 8. 未决项（P1 内解决）

| 项 | 现状 | 结论时点 |
|---|---|---|
| 预算网关的额度归属（A 夜间学习计入） | `dsh-learning` 无 token 计量（P0 实测） | P1-5 前必须落计量 |
| 当日开盘价可得性（原 B1） | 09:30 前无数据源 | P1-1 之后单独验证，不影响 P1 主体 |
| 每阶段订单张数 | 已定 ≤3 张 | 已定 |
| 飞书回复的落库与回读 | `chat_id` 已登记、发送已通 | P1-2 建 outbox/inbox 表 |
| 试探仓 `alpha-probe` 的账户形态 | 子账户 vs 标记 | P1-1 定 |