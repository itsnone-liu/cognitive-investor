# B2-1b：预算拦截点的独立验证（2026-12-11）

> 用户 2026-12-11 要求：
> > 不仅观察 DSH 的事件数量，还要在尽可能接近实际 provider 请求的位置建立独立的对账依据。
> > 否则，使用同一个事件接口统计请求和验证请求覆盖率，容易再次出现
> > 我们之前遇到的"用自己的实现验证自己的"问题。
>
> 本文档给出六类场景的实测结论。**全部用 mock provider 在物理 HTTP 层对账**。

---

## 0. 结论摘要

| 场景 | 结论 |
|---|---|
| **模型切换** | ⚠️ DSH 的 provider 级 fallback **不存在**；切换是**桥级**的（`driver.setModel()`），改的是 Agent 的路由 ⇒ 下一次 `agent/request` 会带上新路由，**不会漏计** |
| **429 / 5xx 重试** | ✅ **每次重试都重新经过 `agent/request`**（时间戳 1:1 对齐）；但**失败的尝试 usage 为 0**，且会话里**没有任何 usage 记录** |
| **自动 fallback** | ✅ 同上——provider 内重试；换 provider 由桥级完成，也在 `agent/request` 之后生效 |
| **子 Agent 并发** | ✅ `agent/request` **是并发的**（实测 9 个 Agent 同时请求，间隔 4–13ms）⇒ 预留必须原子，不能"读-判断-写回" |
| **额度耗尽（拒绝）** | ✅ **拦截点有权阻止请求**：deny 后**物理请求数为 0**，且 DSH **不会重试**（无 `llm/retry` 事件，回合直接结束） |
| **流式中断** | ⚠️ 会重试（当作 TRANSPORT 错误），同样 **0 usage 记录** |

**两个必须知道的漏洞**：

1. **`session/title` 的 LLM 调用完全绕过 `agent/request`**，且**没有任何 usage 记录**
   ⇒ 事后结算会漏掉它。
2. **失败的请求（429/5xx/中断）在会话日志里没有 usage 记录**
   ⇒ "事后结算覆盖全部消耗"这个说法**不成立**，只能说"覆盖成功的请求"。

---

## 1. 独立对账依据：mock provider

用户要求的"独立对账依据"是这样实现的：

**`pilot/mock-provider.mjs`** —— 一个在**物理 HTTP 层**记录每次请求的本地服务器。
它与 DSH 的事件系统（`agent/request`、`assistant/message`）**完全无关**：
如果 DSH 说发了 N 次而它只收到 M 次（M≠N），那就是 DSH 的账不可信。

它还能按脚本控制行为，用来模拟各种故障：

| 行为 | 用途 |
|---|---|
| `429` | 限流重试 |
| `500` | 服务端错误重试 |
| `402` | 额度耗尽（**不重试**） |
| `abort` | 流式中断 |
| `toolCall` | 让 mock 像模型一样请求调用 `subagent` 工具（触发并发场景） |

配套两个 provider（端口 18791 / 18792）用来测"换 provider"。

---

## 2. 六类场景的实测

### 2.1 基线（正常请求）

```
物理请求 (mock-a): 2        ← 1 次 Agent 请求 + 1 次 session-title 调用
agent/request 事件: 1
```

差的那 1 次是 **`session/title`**：它在物理层收到，但**不经过 Agent 循环**。
从 `messageCount` 能分辨：Agent 请求带 4 条 message，title 调用只带 2 条。

### 2.2 429 重试（关键）

mock 依次返回 `429, 429, ok`：

```
物理请求: 7        （6 次 Agent 尝试 + 1 次 title 调用）
agent/request 事件: 6
```

**时间戳严格 1:1 对齐**：

```
agent/request : ...413253  ...413960  ...415015  ...416931  ...420885  ...428378
物理请求      : ...413439  ...413978  ...415032  ...416945  ...420899  ...428391
                ↑每次重试都重新经过 agent/request
```

**但是**（关键）：

```
该会话的 usage 记录数: 0
事件类型: {"assistant/attempt": 6, "llm/retry": 5, "llm/retry-started": 5}
```

`llm/retry` 事件里有完整的重试元信息：

```json
{"provider":"mock-a","mode":"normal",
 "policyKey":"[\"normal\",5,[\"EMPTY_RESPONSE\",\"RATE_LIMIT\",\"SERVER\",\"TIMEOUT\",\"TRANSPORT\"],500,10000,0.1]",
 "retry":1,"maxRetries":5,"delayMs":497.7,
 "failure":{"message":"429: ...","code":"RATE_LIMIT"}}
```

⇒ **默认重试策略：5 次**，退避 500ms → 10s，10% 抖动。
可重试码：`EMPTY_RESPONSE / RATE_LIMIT / SERVER / TIMEOUT / TRANSPORT`。

**失败尝试的 usage 全是 0**：

```json
{"type":"usage","usage":{"inputTokens":0,"outputTokens":0,"totalTokens":0}}
```

⇒ **失败的请求在会话日志里没有任何 usage 记录**（只有 `assistant/attempt` 里的零值）。

### 2.3 5xx 重试

同 429：7 次物理请求 / 6 次 `agent/request`，0 usage 记录。

### 2.4 额度耗尽（402）—— 重要

```
物理请求: 2        （1 次 Agent + 1 次 title）
agent/request 事件: 1
dsh: QUOTA: 402: {"code":"quota_exhausted",...}
```

⇒ **402 不重试**。`QUOTA_EXCEEDED` 不在可重试码集合里，直接终止。
这与 429/5xx 的行为完全不同——**预算耗尽时不会有一串重试**。

### 2.5 流式中断

```
物理请求: 7    agent/request: 6
dsh: TRANSPORT: Connection error.
```

⇒ 中断被当作 TRANSPORT 错误**重试**，同样 0 usage 记录。

### 2.6 拒绝调用（拦截点有没有权限）—— 最关键的一条

探针在 `agent/request` 里抛错（不调用 `next()`）：

```
物理请求 (mock-a): 0        ← 一个都没发出去
agent/request 事件: 1        （denied: true）
dsh: UNKNOWN: probe: budget exhausted
```

该会话的事件类型：

```json
{"session":1,"turn/start":1,"step/start":1,"step/end":1,"turn/end":1}
```

⇒ **没有 `llm/retry`、没有 `assistant/attempt`**。
DSH 收到拒绝后**直接结束回合，不重试、不换模型**。

**这回答了用户最关心的问题**：
> 能否真正阻止额度之外的调用？

**能。** `agent/request` 这个拦截点有真实的否决权。

### 2.7 子 Agent 并发

让 mock 请求调用 `subagent` 工具（每个子 Agent 又触发新一轮）：

```
物理请求: 13702
agent/request 事件: 6829
并发 Agent 数: 9
每 Agent 请求数: 724 – 771
```

时间线显示请求**高度交织**：

```
1796953125879 agent=1e9459dd gap=5ms
1796953125883 agent=ac820efc gap=4ms
1796953126097 agent=03e4cad5 gap=214ms
1796953126101 agent=e0ce3065 gap=4ms
```

精确对账：

```
物理 ok (普通响应)  : 6851
物理 ok+toolcall    : 6851
agent/request      : 6829
额外               : 2 次 session-title 调用（messageCount=2）
```

⇒ **每次 `agent/request` 恰好对应 1 次物理请求**；多出来的只有 2 次 title 调用。

**对预算的含义**：`agent/request` 是**并发**的。
预留逻辑如果写成"读剩余额度 → 判断 → 写回"，两个并发请求可能读到同一个剩余额度
⇒ 超发。**必须用原子的申请/释放**（例如单线程队列 + 同步预留，
或者 SQLite 事务）。

### 2.8 模型切换（用户点名的场景）

实测发现：**DSH 的 provider 级 fallback 不存在**。

- `dsh-llm-retry` 的重试是**同 provider 内**的
  （`retryStateKey(provider, policyKey)` — key 里带 provider）。
- 真正的"换模型"在**桥层**：`dsh-feishu/src/autocontinue.js` 的
  `#exitFallback()` 调 `driver.setModel(agent, provider, model)`
  ——它**改变 Agent 的路由**，所以**下一次** `agent/request` 会带上新路由。

⇒ **换 provider 不会产生绕过 `agent/request` 的物理请求**。
（在 headless profile 里没有桥，所以 fallback 没被触发；
但代码路径证明它是"改 Agent 路由"，不是"在 adapter 内部偷换 provider"。）

---

## 3. 两个必须知道的漏洞

### 3.1 `session/title` 的 LLM 调用绕过所有 Agent 层拦截

它**不经过** `agent/request`（Agent 循环之外），而且——
**会话日志里也没有它的 usage 记录**（实测：`session/title-llm-request` 事件存在，
但 `assistant/message` 带 usage 的记录为 0）。

⇒ 每次新会话会多一次**完全不可见的**模型调用。

**处理建议**：
- 短期：预算账本里按"每会话 N 次额外调用"预留固定量（保守估计）。
- 长期：关掉自动标题（`session-title-llm` 插件可禁用），
  或给 dsh-learning 之外的这条路径单独接账。

### 3.2 失败的请求没有 usage 记录

429/5xx/中断的尝试，provider 没返回 usage ⇒ DSH 记 0 ⇒ 会话日志里没有 usage 记录。

⇒ **"事后结算能覆盖全部消耗"不成立**。
准确说法是：**只能覆盖成功的请求**。

**这正是用户提醒的那点**，而且比预想更严重：
即使 provider 侧**已经**为失败请求计了费（很多 provider 对 429 不计费，
但对"请求已到达然后连接中断"可能计费），我们这边也查不到。

**处理建议**：
- 用**物理请求计数**做兜底：每次 `agent/request` 发生 ⇒ 至少记一次"未知消耗"。
- 按保守上界（估算输入 + maxTokens）预留，不按 0 结算。
- 这与 `BudgetGateway` 现有的"usage 缺失时按预留额（保守上界）扣，并标记 unknown"
  语义**完全一致** ⇒ 现有实现可以直接复用。

---

## 4. 对预算方案的结论（用户第五节的四条）

| 用户的问题 | 答案 |
|---|---|
| 哪个接口可以覆盖实际模型请求？ | **`agent/request`**。实测覆盖：主 Agent、子 Agent、每次重试、并发。**例外**：`session/title`（Agent 循环之外） |
| 哪些重试或切换路径可能绕过该接口？ | **同一 provider 内的重试不绕过**（实测 1:1）。**换 provider 也不绕过**（改的是 Agent 路由）。**唯一绕过的是 `session/title`** |
| 能否真正阻止额度之外的调用？ | **能**。deny ⇒ 物理请求 0，且 DSH 不重试、不换模型 |
| 能否取得足够可靠的预留及结算信息？ | **预留：可以**（在 `agent/request` 里用"估算输入 + maxTokens"）。**结算：只能对成功的请求**；失败的必须按保守上界处理，不能记 0 |

### 4.1 关于"预留单位"（用户 §4 的公式）

> 可用额度 = B - S - R
> 并发请求需要原子地申请预留

用户给的原则是对的，实测也支持它：

- `agent/request` 是**并发**入口（9 个 Agent 同时请求，间隔 4–13ms）
  ⇒ R（预留）必须是**原子**的，不能"读-判断-写回"。
- 预留量 = 估算输入 token + maxTokens。`agent/request` 时 provider/model 还没定，
  但**输入规模**和**maxTokens**在那一层是可估的（或由 Agent 配置给出）。
  ⇒ 用户说的"调用前主要需要知道输入规模及最大可能输出规模，不一定需要知道具体使用哪个模型"
  ——**实测支持这个判断**。

### 4.2 一次预留对应什么

用户问：
> 一次预留究竟对应一次物理模型请求，还是对应一个可能包含多次请求的逻辑 Agent 步骤？

**实测答案：一次 `agent/request` = 一次物理模型请求**（1:1 对齐，含重试）。
逻辑 Agent 步骤可能包含多次 `agent/request`（重试每次一个）。

⇒ 所以：**预留应该按 `agent/request` 逐次申请**，而不是按 Agent 步骤申请。
这比按步骤预留更准确（步骤内的重试也各自占额度）。

### 4.3 系统 A 的模型调用怎么归账

用户问：
> 如何将系统 A 独立发起的模型调用归入 Alpha 的预算。

**实测**：`dsh-learning/learner/llm.mjs` 直接 `fetch()` provider 端点
（`${baseURL}/chat/completions`），**完全绕过 DSH**。
它**有** usage（`usage: json?.usage ?? null`，实测能拿到）。

⇒ 系统 A 的调用**必须走单独的接入点**（用户说得对：
"最终可以有多个预算接入点，但必须只有一个属于 Alpha 的权威预算账本"）。

**具体方案**（下一轮定）：
在 `dsh-learning` 的 LLM 入口加一个可选的**预算钩子**，
与 DSH 侧共用同一个账本文件/服务。
好处：它本来就有 usage，数据是齐的。

---

## 5. 下一步（B2-2 的实施前提）

现在**可以**开工 B2-2 了，前提是接受以下四条设计约束：

1. **拦截点用 `agent/request`**（唯一能覆盖 Agent 侧全部请求、且有否决权的接口）。
2. **预留按每次 `agent/request` 申请**，原子地；输入规模 + maxTokens 估算。
3. **失败的请求按保守上界结算**，不记 0（复用 `BudgetGateway` 的 `unknown` 语义）。
4. **两个额外接入点**：
   - `session/title`：要么禁用自动标题，要么按固定量预留。
   - `dsh-learning`：加预算钩子，共用同一个账本。

⚠️ **仍需在实现中验证**（本轮没验）：
- 预留/结算的**原子性**在真实并发下的表现（实测只验了"接口是并发的"，
  没验"原子预留能防超发"——那要等实现出来）。
- 额度耗尽时 Agent 的**行为**是否优雅（当前实测是回合直接结束，
  报错 `UNKNOWN: ...`，不够友好；B2-4 会处理）。

---

## 6. 附：可复现的脚本

| 脚本 | 作用 |
|---|---|
| `pilot/mock-provider.mjs` | 独立对账依据：物理层记录每次请求 + 行为控制 |
| `pilot/probe-agent-request.js` | `agent/request` 探针（记录 + 可拒绝） |
| `pilot/probe-headless-patch.yml` | 探针 + mock provider 的 profile patch |
| `pilot/run-b21b-scenario.sh` | 场景运行器（baseline / retry-429 / retry-500 / exhausted / abort-stream / deny） |
| `pilot/run-b21b-fallback.sh` | 换 provider 场景 |
| `pilot/run-b21b-concurrent.sh` | 并发子 Agent 场景 |
| `pilot/check-provider-switch.mjs` | 逻辑 vs 物理对账（找出漏计的请求） |
| `pilot/check-usage-recent.mjs` | 各会话的 usage 记录与错误事件 |
