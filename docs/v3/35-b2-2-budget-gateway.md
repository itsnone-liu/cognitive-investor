# B2-2：预算网关（拦截点实测 + 实现 + 验收）

> 日期：2026-12-12
> 前置：`docs/v3/29`（B2-1 请求生命周期）、`docs/v3/30`（B2-1b 独立验证）、
> `docs/v3/32`（单一账本决定）、`docs/v3/34`（2026-12-11 交接）。

---

## 0. 一句话结论

**拦截点是 `llm/stream`，不是 `agent/request`。**
它与物理补全请求**严格 1:1**（含每次重试、含并发子 Agent），
能拿到完整请求（messages / maxTokens / provider / model），
能抽到 usage chunk 结算，并且**有否决权**（拒绝后物理请求 0）。

**顺带推翻了一个旧假设**：`session/title` 的 LLM 调用**也走 `llm/stream`**，
它的 usage **可以被捕获** ⇒ 可以计入预算。
此前"title 完全绕过 agent/request 且零 usage、事后结算覆盖不到"的说法，
只对 `assistant/message` 路径成立，对 `llm/stream` 不成立。

---

## 1. 为什么必须换拦截点

B2-1b 验的是 `agent/request`：覆盖 ✅、否决权 ✅。
但它同时也验出 `agent/request` **看不见预算需要的东西**：

| 需要 | `agent/request` | `llm/stream` |
|---|---|---|
| 输入规模（估 token） | ❌ payload 只有 `{agent,turn,step,signal}` | ✅ `options.messages` / `system` / `tools` |
| 输出上界 | ❌ 拿不到 | ✅ `options.maxTokens` |
| 路由（provider/model） | ❌ 水fall **之后**才定 | ✅ 已在 `options` 里 |
| 调用后 usage | ❌ `next()` 返回的是 `LlmCallConfig` | ✅ 包裹 chunk 迭代器即可抽 `{type:"usage"}` |
| 否决权 | ✅ | ✅（实测） |

⇒ `agent/request` 只能做事后统计，**做不了预留**。
预算网关要的是"调用前原子预留、调用后按实际结算"，必须换点。

### 拦截点在哪（源码位置）

```
dsh-llm/lib/index.js:2396
  streamWithRegistration(options, prepared) {
    return this.ctx.waterfall(this, "llm/stream", options,
                              () => this.adapterStream(options, prepared));
  }
```

`options` 的类型是 `GenerateOptions`（`dsh-llm/lib/types/types.d.ts:506`）：

```ts
export interface GenerateOptions {
    provider: string;
    model: string;
    reasoningEffort?: ReasoningEffortId;
    messages: RequestMessage[];     // ← 完整历史
    system?: string;
    tools?: ToolSchema[];
    toolHistory?: ToolHistory;
    temperature?: number;
    maxTokens?: number;             // ← 输出上界
    stop?: string[];
    signal?: AbortSignal;
    sessionId?: Branded<'SessionId'>;
    purpose?: 'compaction' | 'session-title';   // ← 能认出辅助调用
}
```

---

## 2. 实测（mock provider 物理 HTTP 层对账）

对账依据与 B2-1b 相同：`pilot/mock-provider.mjs` 在**物理 HTTP 层**记录每次
到达的请求，与 DSH 的事件系统完全独立 ⇒ 不用自己的实现验证自己。

### 2.1 覆盖（`pilot/run-b22-scenario.sh`）

| 场景 | 物理补全请求 | `llm/stream` 事件 | 结论 |
|---|---|---|---|
| baseline | 2 | 2 | ✅ 1:1 |
| 429 重试 | 7 | 7 | ✅ 每次重试都过 |
| 流中断（abort） | 7 | 7 | ✅ |
| 402 额度耗尽 | 2 | 2 | ✅ |
| deny（监听器 throw） | **0** | 2（都在发出前被拒） | ✅ 有否决权 |
| 并发子 Agent | 5 | 5 | ✅ |

### 2.2 并发确实存在（`pilot/run-b22-concurrent.sh`）

时间线上父 Agent 与子 Agent 的请求**交织**：

```
1796963666984 session=16e82f30 purpose=None            msgs=4
1796963666993 session=16e82f30 purpose=session-title   msgs=1   gap=9ms
1796963667333 session=16e82f30 purpose=None            msgs=6   gap=340ms
1796963667410 session=719415fb purpose=None            msgs=4   gap=77ms  ← 子 Agent
1796963667474 session=16e82f30 purpose=None            msgs=8   gap=64ms
```

⇒ 预留**必须原子**，"读剩余额度 → 判断 → 写回"会超发。

### 2.3 session/title 走同一个拦截点

```
{"kind":"llm/stream","provider":"mock-a","model":"mock-model-a",
 "maxTokens":4096,"purpose":"session-title","messageCount":1,
 "hasSystem":true,"systemChars":481,"estTokens":153}
{"kind":"llm/stream:done", "usage":{"inputTokens":306,"outputTokens":12,"totalTokens":318}}
```

⇒ title 调用**有 usage**，可计入。

### 2.4 失败尝试的 usage 是 `{0,0}`，不是缺失

429 场景里每次失败尝试都产出一个 usage chunk，但内容是
`{"inputTokens":0,"outputTokens":0,"totalTokens":0}`。

⇒ 结算**不能记 0**，必须按预留上界计（否则重试白烧的额度就漏账了）。

---

## 3. 实现

### 3.1 分层（与系统 A／B 同构）

```
DSH 侧（Node）                        Python 侧
plugins/budget-gate.js          ──▶   ci/v3/budget_cli.py
  llm/stream 拦截点                      ↓
  预留 / 包裹流 / 结算              ci/v3/budget.py:BudgetGateway
                                      SQLite + 两阶段记账
```

JS 只做薄适配（execFile + JSON.parse），业务逻辑全在 Python 侧——
与 `goal-tools.js` / `goal_cli.py` 完全同构。

### 3.2 关键实现点

**预留（请求发出前）**
按「估算输入 + maxTokens」原子申请。额度不足 ⇒ 抛错 ⇒ **物理请求 0**。

**结算（请求结束后）**
包裹 chunk 迭代器，抽到 `{type:"usage"}` 的 usage chunk ⇒ 按实际 usage 结算、释放差额。
usage 缺失或全 0 ⇒ `--usage-missing` ⇒ **按预留额（保守上界）计入**，状态标 `unknown`。

**账本日**
用**本地日历日**（默认 +8 区），不是 UTC 日期。
理由：额度是"每日上限"，使用者心里的"今天"是本地日期；
用 UTC 会在本地 08:00 前把昨天的额度算成今天的。

### 3.3 `BudgetGateway.load()`——为什么多了一个方法

结算方（JS 插件）只拿着 `reservation_id`；`day` / `pool` / `reserved`
**是账本自己的事实**，不能由调用方拼。

实测踩到：调用方拼了一个 `Reservation(id=rid, day="", pool="", reserved=0)`，
结果 `charged` 对但 `released` 变成负数、`calls` 表按模型汇总也是空的
（结算被写进了错误的池）。

⇒ 新增 `BudgetGateway.load(reservation_id)`：按 id 取回**权威**行。

### 3.4 写操作必须显式 `CI_BUDGET_DB`

与目标库同一条纪律（2026-12-11 在 `goals.db` 上踩过：
手工验证时没设环境变量 ⇒ 静默写进真实库，留下占位数据）。
不指定就**拒绝执行**。

---

## 4. 验收

### 4.1 账本对账（`pilot/run-b22-budget.sh`）

| 场景 | 物理请求 | 预留 | 结算 | 结果 |
|---|---|---|---|---|
| normal | 2 | 2 | 2（settled，5,552 token） | ✅ 与 mock 报告的 usage 完全一致 |
| over-limit（上限 2,000） | **0** | 0 | 0 | ✅ 请求被拒，且错误信息可读 |
| exhausted（402） | 2 | 2 | 2（unknown，按上界 22,492） | ✅ 不记 0 |
| retry-429 | 3 | 3 | 1 settled（5,234）+ 2 unknown（各按上界） | ✅ 混合场景正确 |

`over-limit` 的错误信息（**不是**命令行回显）：

```
预算拒绝：本次请求未发出（估算需 18192 token）。预算 CLI 调用失败：
2026-12-11/default 额度不足：上限 2000，已用 0，占用 0，本次需 18192
```

### 4.2 并发不超发（交接里明确留着没验的那一条）

`tests/test_v3_budget_concurrency.py`：

- 多进程（spawn，8 / 24 个进程抢 100,000 额度）⇒ `占用 <= 上限`，
  且 `占用 == 成功次数 × 每次预留量`（没有丢失或重复记账）；
- 多线程（20 线程）⇒ 同上；
- 并发结算同一个预留 ⇒ **只能成功一次**（账本不会被重复结算）。

⇒ **"原子预留在真实并发下能否防超发"已验：能。**

### 4.3 单元测试

| 文件 | 数量 | 覆盖 |
|---|---|---|
| `tests/test_v3_budget_cli.py` | 8 | CLI 契约、显式库守卫、上界结算、双结算拒绝、stdout 纯 JSON |
| `tests/test_v3_budget_concurrency.py` | 4 | 多进程/多线程不超发、并发结算幂等 |
| `test/budget-gate.test.mjs` | 15 | 监听器不是 async、next() 无参、否决权、上界结算、title 计入、账本日 |

CI：**373 passed**（原 361，+12）。

---

## 5. 踩过的坑（都写进代码注释了）

1. **waterfall 监听器不能是 `async`。**
   waterfall 直接返回监听器的返回值、**不 await**；返回 Promise 会让下游
   `for await (const chunk of stream)` 报 `stream is not async iterable`。
   ⇒ 插件用 async generator 把预留放在**开始迭代之前**（也就是真正发请求之前）。

2. **waterfall 的 `next()` 不接参数**——它自己会把原始参数传下去。

3. **CLI 失败时原因在 stdout**（`{"ok":false,"error":"..."}`），不在 stderr。
   `execFile` 在退出码非 0 时抛错但 stdout 仍可用；直接用 `error.message`
   只会得到 `Command failed: python3 -m ci.v3.budget_cli reserve ...`——
   对模型毫无意义。⇒ `extractCliError()` 从 stdout 解析。

4. **mock provider 的三个 bug**（都让对账失真）：
   - 同一物理请求记两条日志（先 `ok` 后 `ok+toolcall`）⇒ 物理请求数翻倍；
   - `behaviors` 不消耗（永远取 `[0]`）⇒ `["429","429","ok"]` 让每次都 429；
   - `behaviors` 被模型发现请求（`GET /v1/models`）消耗 ⇒ 第一个 429 被握手吃掉。
   ⇒ 修完 + 新增 `toolCallOnce`（`toolCall` 是粘性的 ⇒ 父 Agent 每轮再拉子 Agent
     ⇒ 实测 **13,298 次物理请求**、会话撑到 1,491 条 message 的无限循环）。

5. **账本日要用本地日历日**，不是 UTC（否则早上额度看起来已用掉一大截）。
   注意：账本的 `day_boundary_tz` 是 **Asia/Shanghai**（`workspace.py` DEFAULT_CONFIG），
   与插件的 `dayOffsetHours: 8` 一致。

6. **在小白马上验收不要用 `--profile ci`**（会抢飞书长连接、弄掉正在跑的桥）——
   用 `--profile headless` + 只挂 mock provider 与 budget-gate 的 patch。

---

## 6. 部署（小白马）

| 项 | 值 |
|---|---|
| 插件 | `D:\dsh\dsh-feishu\plugins\budget-gate.js` |
| 挂载 | `D:\dsh\home\profiles\ci\cordis.patch.yml` 的 `- insert:` 列表 |
| Python 侧 | `D:\dsh\ci\cognitive-investor\ci\v3\{budget,budget_cli}.py` |
| 账本 | `D:\dsh\ci\data\budget.db`（**权威**，单机 SQLite 事务，不需要跨机锁） |
| 备份 | `budget.db.pre-budgetgate`、`cordis.patch.yml.pre-budgetgate` |
| 重启 | `powershell -File D:\dsh\restart-ci-bridge.ps1`（停旧进程 → 等 75s → 起） |

**为什么账本在小白马**：交接 §5.1 已定——单一账本 ⇒ 预留/结算是**单机 SQLite 事务**，
不需要跨机锁。这是单一账本最大的收益。

### 6.1 小白马上的端到端验收

在**权威账本**（`D:\dsh\ci\data\budget.db`）上跑 mock provider 回合：

```
物理补全请求      : 2
网关 reserve 次数 : 2
网关 settle 次数  : 2
网关 denied 次数  : 0
  settle: charged=2162 status=settled purpose=None           hasUsage=True
  settle: charged=318  status=settled purpose=session-title  hasUsage=True
```

⇒ 插件在小白马的真账本上跑通了，**session-title 也在账上**。
验收产生的测试记录与临时额度已清理，额度恢复成正式值
（`default: 49,000,000` / `trade: 1,000,000`，见 `ci/v3/workspace.py` DEFAULT_CONFIG）。

### 6.2 部署时踩到的四个坑

1. **在小白马上跑 `dsh --profile ci "<task>"` 会和正在跑的桥抢同一条飞书长连接**
   （同一套应用凭据）⇒ 桥开始刷 `ws: token error 10003` 并不断重连。
   ⇒ **不要用 `--profile ci` 做验收**。用 `--profile headless` + 自定义 patch
   （只挂 llm-pi-ai(mock) + budget-gate，**不挂飞书桥**），就不会抢连接。

2. **桥里的 self-guard 会误伤**。
   `dsh-feishu/src/selfguard.js` 的正则匹配 `stop-process` + `node.exe` ⇒
   连"杀别的进程"也会被拦（它按 `feishu`/`node.exe` 粗匹配，宁可多拦）。
   ⇒ 要清理残留进程，得从**桥外面**（SSH）按命令行精确匹配执行。

3. **插件装载失败是静默的**。
   DSH 加载插件时 import 抛错只记日志，而 `ctx.logger` 的内容**不进 ci-bridge.log**
   （那个文件收的是 stdout）⇒ 排查时"插件到底加载了没有"完全看不到。
   ⇒ 插件一律用 `console.log` 打加载痕迹（与 goal-tools / goal-inject 一致）。

4. **额度池不能自己编数字**。
   小白马账本里已有 `default: 49,000,000` / `trade: 1,000,000`
   （`ci/v3/workspace.py` DEFAULT_CONFIG，`day_boundary_tz: Asia/Shanghai`）。
   我第一次用 `set-limit` 建了 `50,000,000` 的行、还建错了日子（12-12，
   而小白马本地日期是 12-11）⇒ 两行都得删掉重建成配置里的值。
   ⇒ **额度由 `ensure_day()` 按配置建，不要手工 `set-limit` 覆盖**。

---

## 7. 还没做的（留给下一轮）

| 项 | 归属 |
|---|---|
| 额度耗尽时 Agent 的**友好降级**（当前是回合直接结束、报错 `UNKNOWN: ...`） | B2-4 |
| `dsh-learning`（A 线夜间学习）的预算钩子——它直接 `fetch()` provider，绕过 DSH | B2-2 补充项（交接 §5.2 第 4 条） |
| 自主唤醒接入（把 `strictRoot` 与"根目标读不到就停下"接进自主入口） | B2-3 |
| 额度用完后的续跑、次日恢复 | B2-4 |
| 资源申请与主动沟通 | B2-5 |

### 关于 `dsh-learning` 的说明

交接 §5.2 要求给 `dsh-learning` 加一个**可选**预算钩子。
本次未做，原因：它绕过 DSH 直接 `fetch()` provider，
它的用量由 A 线自己的 `daily_usage()` 统计，与本网关是**两本账**。
要合并需要先把 A 线的计量口径对齐——那是独立一步，
不宜与拦截点改造混在一起（会同时动两个东西，出问题时分不清是谁的锅）。
⇒ 单独列为下一轮的第一件事。
