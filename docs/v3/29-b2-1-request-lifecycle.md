# B2-1：DSH 模型请求生命周期核实（2026-12-11）

> 用户 2026-12-11 提醒：
> > 尤其不要直接假定 `agent/request` waterfall 已经能够拦截所有 provider 请求。
> > 需要用真实子 Agent 并发、模型切换、失败重试和额度耗尽等情形验证。
>
> 本文档记录**实测结果**，不是设计意图。

---

## 0. 结论（先说结果）

| 问题 | 答案 | 证据 |
|---|---|---|
| `agent/request` waterfall 覆盖**子 Agent**吗？ | ✅ **覆盖** | 探针记录到 4 次请求，其中 1 次来自**另一个 agent id**（子 Agent 的 session id） |
| 子 Agent 的消耗有 usage 记录吗？ | ✅ **有** | 3 个子会话各有 1 条 `assistant/message.data.usage`（10,271–10,279 tokens） |
| `agent/request` 能拿到 provider/model 吗？ | ❌ **拿不到** | payload 只有 `{turn, step, signal, agent}`；provider/model 在 waterfall **之后**才确定 |
| 能做"调用前预留"吗？ | ⚠️ **不能按实际模型做** | 见 §3：只能按配置上限预留，或改用别的拦截点 |

**最重要的一条**：waterfall 覆盖子 Agent，但**它在 provider/model 确定之前就触发了**。
所以"在 `agent/request` 里按模型预留"这条路走不通 —— 见 §3。

---

## 1. 探针设计与结果

### 1.1 探针

挂一个插件到 `agent/request` waterfall，把每次事件写进 JSONL：

```javascript
ctx.on("agent/request", async (payload, next) => {
  appendFileSync(OUT, JSON.stringify({
    turn: payload?.turn, step: payload?.step,
    provider: payload?.provider, model: payload?.model,
    agentId: payload?.agent?.id,
  }) + "\n");
  return next();     // ⚠️ waterfall 的 next 不接参数
});
```

### 1.2 真实运行（小白马，headless profile，主 Agent 委派一个子 Agent）

```
TOTAL agent/request events: 4
{"turn":1,"step":1,"agentId":"session-ce0affd2-...","provider":null,"model":null}
{"turn":1,"step":2,"agentId":"session-ce0affd2-...","provider":null,"model":null}
{"turn":1,"step":1,"agentId":"647c2fb6-291b-4212-9224-0edce21061ef", ...}   ← 子 Agent
{"turn":1,"step":3,"agentId":"session-ce0affd2-...","provider":null,"model":null}
```

**第 3 条来自不同的 agent id** —— 那是子 Agent（spawn 后端创建的子会话）。
`turn:1 step:1` 说明它是子 Agent 的第一次请求。

⇒ **`agent/request` 覆盖子 Agent。** 这条是 B2 预算方案的地基：
如果它不覆盖，子 Agent 的消耗就没人能拦，预算只是配置。

### 1.3 踩到的三个坑（都值得记下来）

1. **waterfall 的 `next()` 不接参数。**
   我写成 `next(payload)`，多塞了一个参数进去。正确写法是 `next()` ——
   它自己会把原始参数传下去。参考 `a1-recall.js` 的 `agent/pre-step` 写法。

2. **插件必须放在能解析 `@deepseek-ai/cordis` 的目录。**
   放在 `D:\dsh\ci\` 下会报
   `Cannot find package '@deepseek-ai/cordis'`（Node 从脚本所在目录向上找 node_modules）。
   ⇒ 放到 `D:\dsh\dsh-app\`（应用根）下面就正常了。

3. **DSH 的 session 日志是多帧 zstd 拼接。**
   `zstdDecompressSync` 只解第一帧（只有 `session` 头那一行），
   必须扫 magic number `0xFD2FB528` 逐帧解。
   ⇒ `pilot/dump-session-frames.mjs` 干这个；
   `pilot/check-subagent-usage.mjs` 是基于它的现成分析器。

---

## 2. 子 Agent 的消耗有没有 usage 记录

查全部 28 个会话，找到 3 个 `origin: subagent` 的子会话：

| 子会话 | 父会话 | usage 记录 | tokens |
|---|---|---|---|
| `5d941b97-...` | `session-74e459a4-...` | 1 | 10,279 |
| `647c2fb6-...` | `session-ce0affd2-...` | 1 | 10,273 |
| `c4bf7fe3-...` | `session-a885a3dd-...` | 1 | 10,271 |

⇒ **子 Agent 的消耗有 usage 记录**，格式与主 Agent 相同
（`assistant/message.data.usage.{inputTokens,outputTokens,totalTokens}`）。

这意味着**事后结算**可以覆盖子 Agent。

---

## 3. 但 `agent/request` 拿不到 provider/model —— 这是真正的约束

`dsh-agent-loop/lib/index.js:1191`：

```javascript
const proposedConfig = await this.dispatch.waterfall("agent/request", {
  turn, step, signal
}, () => Promise.resolve(seedConfig));
...
preparedCall = await this.loopCtx.llm.prepareCall(proposedConfig, signal);
```

waterfall 的 payload 只有 `{turn, step, signal}`（外加 `agent` 注入）。
**provider/model 是 waterfall 返回之后才被 `prepareCall` 解析出来的**，
payload 里 `provider`/`model` 都是 `null`（探针实测确认）。

⇒ **想在调用前按"这个模型最多要花多少"预留，做不到**：
在 `agent/request` 这一刻，路由可能还没定下来（用户可以在这个 waterfall 里改路由），
而 `maxTokens` 的实际值来自 `prepareCall` 的结果。

### 3.1 两条可行路径

| 路径 | 做法 | 代价 |
|---|---|---|
| **A. 在 `agent/request` 里按上界预留** | 用 Agent 配置里的 `maxTokens` + 输入估算预留，结算时按实际 usage 退差额 | 预留值偏大（`maxTokens` 通常远大于实际输出）⇒ 会比真实消耗更早触顶 |
| **B. 拦 `llm.prepareCall`** | 在 LLM 服务层拦截，能拿到最终路由与 maxTokens | 需要确认 `llm` 服务是否暴露可挂的钩子（**未核实**） |

⚠️ **本轮只做了 A 的可行性判断，没有实现。**
实现前需要再验两件事：
1. `llm` 服务有没有能挂钩子的地方（`prepareCall` 是不是插件可插的）；
2. **失败重试**会不会绕过预留（`agent/request-error` 的 retry 分支）——
   实测里探针看到 4 次请求对应 3 个主 Agent 步骤 + 1 个子 Agent 步骤，
   **没有触发重试**；重试路径必须单独验。

---

## 4. 还没验的（下一轮必须补）

用户明确点名的四类情形，本轮只验了第一类：

| 情形 | 状态 |
|---|---|
| 真实子 Agent | ✅ 已验（§1） |
| **模型切换**（用户中途换模型 / 切层） | ❌ 未验 |
| **失败重试**（429/5xx 后重试） | ❌ 未验 |
| **额度耗尽**（预算拒绝后 Agent 怎么表现） | ❌ 未验（依赖预算实现） |

⇒ **B2-2 不能在没补完这四项之前就开工**：
拦截点选错的话，重试与切层会绕过预留，预算就成了摆设。

---

## 5. 对 B2 方案的影响

原计划（B2-1 → B2-2 的顺序）保持，但 B2-2 的实现要多带一步：

```
B2-1  核实请求生命周期          ✅ 本文档
B2-1b 补验：模型切换 / 失败重试 / 额度耗尽   ← 新增，本轮未做
B2-2  统一预算预留与结算        ← 实现时按 §3 选路径（A 还是 B）
B2-3  自主唤醒机制
B2-4  预算耗尽与任务续跑
B2-5  资源申请与主动沟通
```

**当前最稳的结论**：
- 事后结算可以覆盖主 Agent + 子 Agent（usage 记录已证实）；
- 调用前预留有两条路，但都需要先补完 §4 的验证。

---

## 6. 附：可复现的脚本

| 脚本 | 作用 |
|---|---|
| `pilot/probe-agent-request.js` | `agent/request` 探针（写 JSONL） |
| `pilot/probe-request-hook.yml` | 探针的 profile patch（⚠️ 插件路径须在应用根下） |
| `pilot/check-subagent-usage.mjs` | 找出子会话并报告其 usage 记录 |
| `pilot/check-usage-mingt.mjs` | 列出各会话的 usage 明细 |
| `pilot/dump-session-frames.mjs` | 解多帧 zstd 的 session 日志 |
