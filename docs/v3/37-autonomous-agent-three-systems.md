# 自主 Agent 的三体系结构与上下文治理（2026-12-12）

> **执行入口已变更（2026-12-12 晚）**：后续工作按
> `docs/v3/40-autonomous-agent-architecture-plan.md`（架构调整与实施方案，R0–R5）组织。
> 本文与 `docs/v3/28` 一并**保留为历史**（其中的实测结论仍然有效），
> 但不再是后续开发的入口。
>
> 用户 2026-12-12 的重新表述：自主 Agent 的本质不是 B1–B5 的阶段划分，
> 而是**认知（系统 A）／目标（系统 B）／会话（Context）** 三者的关系。
>
> 本文记录：**用实测核对现状** + **在这个框架下确定下一步做什么**。

---

## 0. 结论

用户的概括成立，而且比阶段划分更有解释力的地方在于：
它把**额度、调度、权限、工具接口、数据获取**降级成了支撑条件，
而不是自主性的来源。

按这个框架核对现状，得到一个关键的、**推翻既有文档**的结论：

> **"自主会话切换必须过桥"在 headless 无桥场景下不成立。**
>
> `dsh --profile alpha --session-id <id> "<task>"` 能**跨进程接管**上一轮的
> session，且**目标注入在恢复后照常生效**（实测：模型自己的 reasoning 里
> 明说"看到 goal injection on session resume"）。

⇒ 上下文治理不需要桥、不需要新写插件，**已有现成机制**。

---

## 1. 三个核心机制的现状核对

| 机制 | 本质 | 现状（2026-12-12 实测） |
|---|---|---|
| 记忆（系统 A） | 认知的积累、运用和演化 | 已建成（`a1-recall` + dsh-learning） |
| 目标激活（系统 B） | 目标的持续存在、选择和演化 | 已建成（`goal-inject` + `goal-tools` + `goals.db`） |
| 会话管理 | 临时思考空间的建立、运用和释放 | ⚠️ **有缺口**（见 §3） |

### 1.1 目标体系是特殊的记忆 —— 但演化依据不同

用户的类比成立：认知描述"世界是什么样"，目标描述"希望世界变成什么样"，
结构上同源（基础/具体/框架 ↔ 根目标/阶段目标/层次结构；
动态召回 ↔ 动态激活；修订 ↔ 修订；重构 ↔ 重构）。

但演化依据不同：**认知依据事实与实践证据演化，目标依据价值、现实条件与预期贡献演化。**
⇒ 可以共享技术机制（存储、注入、召回、修订），
但**逻辑独立**（目标不能由认知自动推出；认知不能由目标自动确立）。

这一条对实现有直接约束：目标注入的**权威源是 `goals.db`**，
不是从认知里推断出来的。当前实现是对的（`goal-inject` 读 `goals.db`，
`--strict-root` 保证读不到就不注入默认值）。

---

## 2. 唤醒：不需要派发任务，只需要重新激活

用户说得对：**唤醒程序甚至不需要向 Agent 派发任何具体任务**，
它只是重新激活根目标，让 Agent 自己判断什么值得做。

这一条在 B2-3 已经落地并**实测验证**：

- 唤醒提示刻意短且中性（不列方向、不列候选目标）；
- Alpha 被唤醒后自己选了方向：扫目标体系 → 发现一个 blocked 目标的卡点是
  "缺历史日内分钟线" → 注意到快照里**有** 66 个交易日分钟线 → 转向 active 目标
  → 用认知里 4 个污染案例当**基准真值**验证管线 → 跑 Spearman + 置换法 p 值
  → **发现文档的 "bar" 是 5 分钟 bar 而快照是 1 分钟线**
  （4 个案例按 5 分钟口径**全部精确复现**：4.03x / 2.23x / 0.87x / 3.98x；
  1 分钟口径下 5×T 规则 60/65 天误触发）⇒
  **文档阈值只能当人工检视启发式，不能机械套用**。

⇒ "自主唤醒"确实只是启动认知活动的技术手段，不是自主性的核心。
普通 Agent 与自主 Agent 的区别正在于：**由目标体系启动，而非由用户输入启动**。

---

## 3. 会话管理：真正的缺口在这里

用户指出的缺口是对的，而且**现状表里有一处需要修正**。

### 3.1 现有治理方案（2026-12-07，`dsh-feishu/docs/PLAN-2026-12-07-session-governance-bridge-handoff.md`）

它已经把问题分成了四件独立的事，这个拆分是对的：

```
① 压缩/裁剪   同会话内把中段压成摘要        DSH 已有
② 淘汰         同会话内 surface replace 掉陈旧注入   【新增】
③ checkpoint   会话外置的持久状态              【新增】
④ 交接         写 checkpoint + 切新会话 + 新会话读 checkpoint  【新增】
```

它也正确识别了**漂移机制**：compaction 的摘要是**模型写的**
（`dsh-compaction-basic/lib/index.js:243-278` 的 `COMPACTION_INSTRUCTION`
+ `:292-338` 的 `summarizeWithLlm`，跑一次真实模型调用），
而指令明说 "Do not copy it forward verbatim: preserve still-false facts, drop stale ones"
⇒ 逐层有损转述 ⇒ **目标漂移**。

### 3.2 但它的核心架构决策在 headless 场景下不成立

原方案 §3 写的是：

> **决策：切换的触发权归桥，agent 无话语权。**
> 理由 1：agent 物理上不能自换 session（§2.5），必须过桥。

这个理由在**飞书桥**场景下成立（`/new` 是桥级操作，无交接载荷）。
但它建立在一个前提上：**agent 不能自换 session**。

**实测：headless 无桥场景下，agent 侧可以跨进程接管 session。**

```bash
dsh --profile alpha --session-id session-b50f4120-... "Reply with exactly: RESUMED."
# ⇒ RESUMED
# 且模型自己的 reasoning："...a system-level context block ... showing the current goal
#   (improve_long_term_net_return) and the two active goals ... this is the goal injection
#   on session resume."
```

机制依据：

| 事实 | 出处 |
|---|---|
| `--session-id` 是 headless 的官方选项 | `dsh-headless/lib/startup.js:35` |
| 接管走 `agents.resume({resumeSessionId})` | `dsh-headless/lib/index.js:241-263` |
| 锁随进程退出释放（含崩溃） | `dsh-session-persistence-jsonl/lib/index.js:618-644, 724-734` |
| 接管的三条约束 | `dsh-headless/lib/index.js:221-227`（preset 空 / 非 subagent-fork / cwd 一致） |
| alpha 的 session 满足全部三条 | header 无 `agentPreset`（headless 只传 `meta:{cwd}`，`:319`）；无 `agent-preset/selected` 事件（该事件只有 web preset 切换器与 subagent 会写） |

⇒ **不需要桥，也不需要新写插件**，`--session-id` 就是桥级操作的等价物，
而且更强（能跨进程）。

### 3.3 现状表需要修正的两处

| 项 | 表格里的说法 | 实测 |
|---|---|---|
| DSH 自动跨会话任务交接 | 尚未确认接入 | ✅ **可用**（`--session-id`，跨进程，实测通过） |
| 程序保护阈值（上下文容量） | 未列 | ⚠️ **信号是现成的**（见 §3.4） |

### 3.4 "上下文快满了"有程序可读信号（我此前说错了，更正）

我先前判断"`token-meter` 没挂 ⇒ 没有程序可读信号"——**错在只查了 profile 的
`cordis.patch.yml`**。`token-meter` 是 **`dsh-base` bundle** 挂的
（`dsh-base/cordis.patch.yml:348-349`）⇒ 每个 profile 的合成树里都有。

探针实测（小白马 alpha）：

```
[ctx-probe] sessionProjections: AVAILABLE
[ctx-probe] ctx.get(tokenMeter): yes
[ctx-probe] snapshot keys: asOfSeq,values
[ctx-probe] contextPressure: {}
[ctx-probe] measure: {"totalTokens":10596,"surfaceTokens":1901,"nodes":8}
```

| 接口 | 可用性 | 备注 |
|---|---|---|
| `ctx.tokenMeter.measure(session)` | ✅ 立即可用 | 返回 `totalTokens` / `surfaceTokens` / `nodes`；`surfaceTokens` 就是"下一次请求要发多少"的量级 |
| `ctx.sessionProjections.snapshot(session, ["contextPressure"])` | ✅ 接口可用 | `contextWindow` 来自 `request/context` 事件、`pressureTokens` 来自 provider usage ⇒ **要跑过至少一轮才有值**（首轮为空） |

⇒ 用户要的"程序保护阈值"**不用造轮子**。

### 3.5 上下文的实际测量（alpha 那个 15 步的 session）

| 指标 | 值 |
|---|---|
| 事件总数 | 196 |
| turn 数 | **2**（跨两次唤醒：首次 + 接管） |
| compaction 次数 | 4（每次只影子化 2,786–5,742 token） |
| 累计 usage | 190,818 token |
| request/header 工具数 | 38 |
| **上下文窗口** | **200,000**（glm-5.3） |

compaction 的实际阈值（`dsh-compaction-basic/lib/index.js:132`）：
`floor(min(contextWindow * 0.8, contextWindow - reservedCompletion - 65536))`
⇒ 对 200K 窗口 ≈ **134,464**。

⚠️ 注意：这里的 4 次 compaction **不是总上下文压缩**，
而是 `tool-result-pruner` 在裁**单个大工具结果**
（`thresholdChars: 8192 / headChars: 4096 / tailChars: 1024`）。
真正的总上下文压缩（模型写摘要）**一次都没触发**。

⇒ 结论：**200K 窗口下，漂移的窗口比我们想象的长得多**；
但它不是"不存在"，而是"要到 13 万 token 才开始逐层转述"。
⇒ **长会话的风险是真实的，只是触发点比预期晚。**

---

## 4. 上下文容量与每日预算：两个独立机制

用户强调这一点是对的，实测数据也支持：

| | 每日 token 预算 | 上下文容量 |
|---|---|---|
| 计量对象 | 全天累计模型消耗 | 单次推理承载的信息 |
| 控制手段 | B2-2 预算网关 | 压缩 / 退出 / 换会话 |
| 实测 | 已用 467,875 / 49,000,000（0.96%） | 单 session 190,818 / 200,000（**95%**） |

⇒ **同一时刻：预算几乎没动，上下文却已接近满。**
⇒ 两者不能互相替代——这正是用户说的。

---

## 5. 下一步：按这个框架该做什么

用户给的阶段安排基本合理，但要按实测修正两处：

| 阶段 | 内容 | 修正 |
|---|---|---|
| B2-3 | 自主唤醒 + 按任务状态创建/恢复 session | ✅ 唤醒已完成；**恢复机制已可用**（`--session-id`），只需把"按任务状态决定新建还是恢复"接进运行器 |
| B2-4 | 预算耗尽、异常退出、状态保存与恢复 | ⚠️ **发现一个真实泄漏**（见下） |
| B2-5 | 资源申请与主动沟通 | 不变 |

### 5.1 B2-4 有一个已发生的真实泄漏 —— 已修

用户 §2 预判的"预留长期停留在 held"**已经发生了**：

```
账本里 1 笔 held 预留：109,506 token，calls=0，created 15:30:08
```

原因：**预留发生在迭代开始时**（预算网关的 async generator 里，
第一次 `next()` 才真正发请求），而那一轮进程被 timeout 杀掉
⇒ generator 没跑到结算 ⇒ 预留永远 held。

**已修**（`f717d39`）：`BudgetGateway.reap_stale()` 按**持有者进程是否还活着**
判断，不按时间：

| 情况 | 处理 |
|---|---|
| 同机 + pid 已不存在 | 回收，按**保守上界**结算（`unknown` = 按预留额计入） |
| 同机 + pid 还活着 | 不动（请求可能正在进行） |
| 别的机器 | 不动（本机判不了死活） |
| 没有 pid/host | 不动（判不出来 ⇒ 保守） |

回收时**不是 void**（= 一分不扣）：进程死了不等于请求没发生 ⇒ 宁可高估。
配套：`budget-gate.js` 在 reserve 的 meta 里记 `owner_pid`/`owner_host`；
新子命令 `budget_cli reap`；`v3_wake_run.py` 每次唤醒前自动跑一次。

**在小白马真账本上实测**：死 owner → 回收并按 5,000 上界计入；
活 owner → 保持 held；无 owner（旧数据）→ 保持 held ⇒ PASS。
测试行已从真账本清理。

⚠️ 旧的 109,506 那笔**无法自动回收**（它没有 owner 信息）⇒
需要人工处理一次，或等它被新逻辑以外的手段清理。
这暴露一个一般性事实：**回收机制只能回收"它自己创建的"预留**——
历史数据没有持有者信息时，只能保守留着。

### 5.2 会话治理的具体形态（按实测，不是按原方案）

原方案的"触发权归桥"在 headless 下不适用，但**四件事的拆分仍然正确**。
改成：

| 层 | 做法 | 状态 |
|---|---|---|
| ① 压缩/裁剪 | DSH 自带 | 已有 |
| ② 淘汰 | surface replace 掉陈旧注入 | 12-07 方案已设计，**未实施**（针对 evolve；alpha 没挂 evolve，优先级低） |
| ③ checkpoint | `ci/v3/checkpoint.py` 的结构化状态（**含 `excluded` 已排除路径**） | 已有实现，但**只接在 Python Runtime 上**——DSH 侧没接 |
| ④ 交接 | 写 checkpoint + `--session-id` 接管 / 或新 session 读 checkpoint | **机制已可用**（本轮实测），编排未定 |

**关于 ④ 的两种形态**：

| 形态 | 做法 | 代价 |
|---|---|---|
| **A. 接管同一 session** | `--session-id <上一轮 id>` | context **单调增长** ⇒ 最终撞 compaction ⇒ 模型写摘要 ⇒ 漂移。**这正是要避免的** |
| **B. 新 session + 外部状态文件** | 每轮新 session；跨会话要记的东西写 workspace 里的文件；下轮读它 | session 短 ⇒ 从不触发 compaction ⇒ **没有模型改写的摘要 ⇒ 没有漂移**。状态是 agent 自己写的确定性文本 |

⇒ **推荐 B**，理由与子代理的独立结论一致：
状态在文件里（agent 用 `read`/`write` 就能访问，alpha profile 挂了 `tool-fs`），
而不是靠 compaction 的模型摘要转述。

⇒ 且这与 CI 侧已有的 `ci/v3/checkpoint.py` 天然合流——
它的字段几乎就是用户列的交接清单：
`objective` / `steps_done` / `confirmed_facts` / **`excluded`** /
`blocked_on` / `open_questions` / `pending_calls` / `data_cutoff`。

**但要区分两层**（用户也提了）：
checkpoint 是**工作连续性**（做到哪了），
**长期有价值的认知仍由系统 A 负责提炼**——
checkpoint 不是新的长期记忆库。

---

## 6. 本轮核实到的具体数字（供后续决策）

| 项 | 值 | 出处 |
|---|---|---|
| 上下文窗口（glm-5.3） | 200,000 | alpha/ci profile `llm-pi-ai` |
| compaction 触发阈值 | ≈ 134,464 token | `dsh-compaction-basic/lib/index.js:132`（0.8 与 65536 headroom 取小） |
| compaction 摘要由谁写 | **模型**（真实 LLM 调用） | `dsh-compaction-basic/lib/index.js:243-278, 292-338` |
| tool-result-pruner | 8192 / 4096 / 1024 字符 | ci 与 alpha profile |
| token-meter | **在每个 profile 的树里**（base bundle） | `dsh-base/cordis.patch.yml:348-349` |
| `tokenMeter.measure` | 可用 | 探针实测 |
| `contextPressure` 投影 | 接口可用，首轮为空 | 探针实测 |
| session 持久化路径 | `$DSH_HOME/sessions/--<cwd-slug>--/<id>/session.v4.jsonl.zstd` | `dsh-session-persistence-jsonl/lib/index.js:880-943` |
| 跨进程接管 | 可用（同 cwd、非 subagent/fork） | 本轮实测 |
| 模型可见的"换 session"工具 | **没有** | 子代理枚举全部 51 个工具 |

---

## 7. 待办（按优先级）

1. ~~**B2-4：修 held 预留泄漏**~~ ✅ **已修**（`f717d39`，见 §5.1）
   —— 判据是进程存活；配套 `reap` 子命令 + 唤醒前自动回收；
   小白马真账本实测通过。
   ⚠️ 遗留：旧的 109,506 那笔没有 owner 信息，需人工处理一次。
2. **B2-3 补完**：运行器按任务状态决定"新 session / 接管上一轮"。
   机制已可用（`--session-id`，本轮实测）。
3. **会话治理形态 B**：把 CI 的 checkpoint 结构接到 DSH 侧，
   让 alpha 每轮把"下一步 + 已排除路径"写进 workspace 文件
   （CI 的 `ci/v3/checkpoint.py` 已有几乎同构的字段）。
4. **容量保护**：用 `ctx.tokenMeter.measure(session).surfaceTokens`
   对比 `contextWindow` 做阈值（token-meter 已在每个 profile 的树里）。
5. **B2-5** 资源申请与主动沟通。
6. **更新 12-07 那份会话治理方案**（§8 列了差异）——
   它是"桥内自主"的方案，在 alpha 场景下不适用。

---

## 8. 与 12-07 那份方案的差异（要更新那份文档）

| 12-07 的说法 | 现在的结论 |
|---|---|
| "自主会话切换必须过桥" | ❌ 在 headless 无桥场景下不成立（`--session-id` 可跨进程接管，实测通过） |
| "切换的触发权归桥，agent 无话语权" | ⚠️ 在 alpha 下由**外部调度器**（运行器）决定，不是桥；agent 仍不能自换 session（没有模型可见工具） |
| "checkpoint 由小模型写" | ⚠️ CI 的 `checkpoint.py` 是**代码维护**结构化状态、模型只填空 —— 这个更稳，且已有实现 |
| 漂移检测阈值 0.35–0.4 | ⚠️ 需要按实测重定：200K 窗口下 compaction 在 ≈134K 才触发（不是 0.8×200K=160K） |
