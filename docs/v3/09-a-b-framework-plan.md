# A / B 体系框架推进总计划（2026-12-07）

> 把两份文档（系统 A 的通用方案、CI V3 的审阅）合成一条可执行的推进路线，
> 并纳入会话长度治理这条横切线。
>
> 本文档回答的问题：体系 A 和体系 B 的**框架推进**怎么排，
> 会话治理插在哪，dsh-learning 怎么接管 evolve。

---

## 0. 一句话总纲

**两份文档不是同类文档，是不同层的东西，之前被当成同类读所以互相打架。**

| | 通用方案（第一份） | CI 审阅（第二份） |
|---|---|---|
| 对象 | 系统 A 的**通用引擎**（dsh-learning） | 股票 agent（CI） |
| 目标 | 记忆生命周期、分级召回 | 目标自主演进 |
| 关系 | A 的**下一代** | A 的**第一个真实实验场** |

关键事实：**CI 的 A 已经是 dsh-learning 的简化复刻**
（`ci/v3/cognition.py` 明确写"不用 evolve 的记忆库，因为那是常驻提示词快照语义"），
而 dsh-learning 已经跑在生产 cron 上。

⇒ 正确关系是**一条链**，不是三份并列工作：

```
CI 先证明 A 的闭环成立  →  dsh-learning 承接通用化  →  两者合并  →  取代 evolve
```

而**会话长度治理横切三者**，优先级比两份文档给的都高——
因为上下文不受控，就永远无法区分"A 变聪明了"和"上下文被摘要污染了"。

## 1. 已完成的部分（2026-12-07）

### 1.1 CI 的 A 学习闭环（已提交 `5af8261`）

| 项 | 状态 | 证据 |
|---|---|---|
| A02 research episode 回流 | ✅ | 真实数据干跑：5 条 research 从未回流 → 现聚成 2 个主题组进入种子 |
| A05 covered 逐 ID 展开 | ✅ | 真实数据：44 条 derived_from 逐 ID 展开，已消化 episode 不再被选 |
| 跨轮晋升判定 | ✅ | 真实数据：4 条同主题跨天研究组成跨轮证据组 → 判定 `active` |
| 同题自证防护 | ✅ | `episode_inputs` 表 + `nodes.self_referential` + 对照组测试 |
| 预算 unknown 保守记账 | ✅ | `settle_partial()`；缺 usage 的层按单层预留上界折算，标 `unknown` |
| 测试 | ✅ | 16 个 v3 测试文件逐个跑全绿，122 passed |

**遗留**：`test_v3_runtime.py::test_forced_convergence_on_last_step` 挂起——
已用 `git stash` 对照验证**改动前的原始代码同样挂起**，非本次引入，未修。

### 1.2 桥的 rc.3 迁移遗漏（已提交 `3ed7258`，已上线验证）

`driver.js lastModelOf()` 读 `session.events`，而 rc.3 移除了该 getter
→ resume 时会话不保留上次用的模型 → 一律落回 `glm-coding/glm-5.3`
→ GLM 窗口满则又 fallback → 桥重启又回 GLM。**12-07 一天内循环 3 次。**

生产验证：
```
18:36:35  agent resumed … (llmapi/claude-fable-5-2)   ← 修复后保留
18:40:06  agent resumed … (llmapi/claude-fable-5-2)   ← 再重启仍保留
（此前两次均掉回 glm-5.3，且每次都紧跟一次 fallback 切入）
```

另修：`commands.js` 两处 `session.events`；`fallbackProbe.model`
从 `glm-5-turbo`（历史遗留 id）改为 `glm-5.3`（探主模型自己）。

**第三个同源缺陷**（21:13 才发现）：`PI_AI_ERROR: Service remained busy until the
capacity wait deadline`（llmapi.pro 硬并发 4 的槽位耗尽）落在**两个分类器的盲区**——
`dsh-llm-pi-ai` 的 `classifyPiAiError()` 把它归为兜底码 `PI_AI_ERROR`，
而 `PI_AI_ERROR` **不在** `DEFAULT_RETRYABLE_CODES` 里（默认只有
EMPTY_RESPONSE/RATE_LIMIT/SERVER/TIMEOUT/TRANSPORT）→ SDK 层不重试；
桥的 `classifyFailure()` 也认不出 → 桥不重试不等待不 fallback → **回合直接失败、
会话静默**。修法是**双层**而非全局放开：provider 专属 `retryPolicy`
（显式列 `PI_AI_ERROR`）+ 桥层文案分类加
`/remained busy|capacity wait deadline|concurrency limit/`。

### 1.3 dsh-learning 的五处缺陷（已提交 `5762137` / `6b50103` / `2289427`）

子代理只读诊断 + 实测复现（非推测）。完整报告：
`/root/dsh-ws/dsh-learning/docs/DX-2026-12-07-learning-cron-diagnosis.md`

| 缺陷 | 症状 | 修法 | 验证 |
|---|---|---|---|
| **P0-1** 致命 | `redact()` 在 **JSON.stringify 之后**做正则替换，第三分支 `[^\s"',;]{8,}` 吞掉结尾反斜杠 → JSON 字符串终止引号被吃 → `JSON.parse` 抛。**nightly 自 12-05 16:04:12 起 100% 崩溃**，12-06/12-07 连续两夜零产出 | 对结构化字段**分别 redact 再 stringify**（比改正则更稳） | 毒会话在生产真实 limits 下：旧代码报 **position 5935**（与生产日志完全一致），新代码产出 13 个 episode、attempts 全合法、密钥已脱敏 |
| **P0-2** | `normalizeSession` **漏了 try/catch**（同函数里 `decodeSessionLog` 有）→ 一个坏文件让整夜收集抛异常终止，**阻断其后所有文件** | 加 try/catch，坏文件只跳过自己 | skipped 空 |
| **P0-3** | `listSessionLogs` 只扫 2 层，`sessions-archive/` 实际 3-4 层 → 磁盘 1,013 个会话文件只看到 33 个，**963 个归档会话从未被采集** | 递归下降（最多 6 层）；sessionId 改从会话头读（子代理会话目录名是裸 UUID） | `sessions-archive` 从 **0 → 984 个文件** |
| **P1-1** | 候选**自己验证自己**：`String(evidence[0]).replace(/:\d+$/,'')` 去掉 `:seq` 得到 `sessionId`，但 `episode_id` 实际是 `sessionId#tN` → 永远查不到 → `after=0` → **没有时间下界** | 新增 `findSourceEpisode()` 按 ref 真实格式定位 | 49 个 candidate 里 **46 个**旧实现查不到源 episode；12-04 晋升的 4 条 env_fact 中 2 条 verified 从 15 掉到 0/1 |
| **P1-2** | 证据跨度虚高：`String(r).split(':')[0]` 对没有冒号的 `sessionId#tNN` 返回整串 → 每个 turn 算一个独立 session | 新增 `parseEvidenceRef()` 统一解析两格式 | `cog_e52a9be523a4` 的 distinctSessions **5 → 1**（真实值），不再冒充"跨 5 个 session" |
| **P1-3** | `getCheckpoint` 被 import 却从未调用，`nightly` 也从未传 `sinceTime` → 每晚全量重扫 1,013 个文件，**永远追不上**（每晚只处理最新 40 个） | 用 checkpoint 做时间下界，**按项目分别判断**（全局 MAX 会让新项目的 checkpoint 挡住其他项目） | 第一次 34 文件/inserted 61 → 第二次 40 文件/**inserted 145**（继续推进到新采到的归档数据） |

**测试**：全量 84 passed / 0 fail（原有 78 + 新增 6）。

**下一步（必做）**：
1. 重跑一次真实 nightly（现在会崩），确认连续两夜正常产出；
2. 补 963 个归档会话（backfill）；因采集顺序变了，可能需要几晚才能补齐；
3. 把 46 条查不到源 episode 的 candidate **重新过闸门**——
   现在闸门修好了，但历史晋升的结论不会自动回滚，需人工复核并降级
   （子代理指出至少 2 条 env_fact 应降级）；
4. `cog_e52a9be523a4` 立即降级（distinctSessions 真实值是 1，不该是 active insight）；
5. 修 `agentMemory` 拥堵（pending=43/50、confirmedChars 105,989 超预算）；
6. 12-06 的周报渲染的是被污染的 active 集合，需重发；
7. **在 1–4 完成前保持影子模式不开注入。**

#### 2026-12-07 收尾：1–4 已完成

1. ✅ **重跑 nightly**：成功（EXIT=0），collect 31→73 文件、inserted 1→**205**、
   shadowRecall.candidates 1→**20**、agentMemory.projectless 237→**0**、
   overBy 105989→**0**。
2. ✅ **补 963 个归档会话**：episode 1650 → **5862**（+4212），1399 个唯一 session。
   过程中连踩两个 collector 缺陷（见 §1.4）。
3. ✅ **46 条 candidate 重新过闸门**：`scripts/reaudit-active.mjs` 重审 active 集合
   → 33 条 active 里 **3 条降级为 candidate**（2 条 env_fact 的"验证"全是更早的
   观察 + 1 条 insight 的 5 条 ref 其实来自同一 session 的 5 个 turn）。
   降级用 `status='candidate'` + `retired_reason` 记原因，**未删除**；再跑幂等。
4. ✅ **研究循环 0 产出**：查出两个原因并修复（见 §1.5）。

#### §1.4 collector 的两个回填缺陷（补充记录）

- **P1-3 第一版用 checkpoint 水位线当判据 → 回填卡死**：轮 0 inserted 523，
  轮 1-7 全是 0。因为水位线只对"单调递增的新文件流"有效——回填按 mtime 升序
  处理旧文件，不会让 `MAX(last_time)` 前进，那些文件永远被判为 stale。
  （第一版还先踩了降序排序，导致卡在最新文件上。）
- **正确做法是显式登记已采集文件路径**（新表 `collected_file`）——
  这纠正了"幂等性 100% 靠 episode_id 去重硬扛"的说法：
  **episode_id 去重是结果，路径登记才是判据。**

#### §1.5 研究循环 0 产出的两个原因

1. **证据格式不匹配**：研究者提示词要求引用 `"sessionId:seq"`，但工具实际输出
   `[session-xxx#t69]`（episode_id 格式）。模型按提示词找不到匹配 → 无法引用
   → 只能 NOTHING。research_trail 里能看到 `hits: 6` 的搜索结果，下一轮就 NOTHING。
   **只改研究者提示词**；观测器的三处不改——观测器用 `sessionId:seq`
   （`parse.mjs` 的 `EVIDENCE_RE` 只接受这个格式，改了会导致引用全被丢弃）。
   实测 158 条 `session:seq` 引用全部能解析到真实 session。
2. **topic 种子绕过 respectHistory**：`selectSeeds` 有"14 天内研究过的不再选"
   的检查，但 topic 走 `proposeTopicGroups → buildTopicSeed` 这条路，没有那个检查。
   实测 `model_topic_1` 被研究 **23 次**，每次 NOTHING——预算全花在重复确认同一件事上。
   修法：nightly 跳过最近研究过的 topic 种子（冷却期可配）。

## 2. A 体系：从复刻到通用，再到取代 evolve

### 2.1 当前三方现状（实测）

| | evolve | CI 的 A | dsh-learning |
|---|---|---|---|
| 存储 | JSON，184 条活 / 120K 字符 / confirmed 114K 字符 vs `memoryMaxChars`（原 80000 → 已调 160000） | SQLite，44 节点 / 187 经历 | SQLite，1650 episode / 91 认知（**闸门修好后可信度待重验**） |
| 注入 | 3 条 / 1200 字符，每步，**从不回收** | 每次运行组工作集 | **影子模式，从不注入** |
| 提取 | 只看 user/assistant 文本（**87.6% 的信息在工具侧，看不见**） | 看工具轨迹 ✅ | 看工具轨迹 ✅ |
| 研究 | 无 | 有（runtime） | Researcher + Topics，311 条 trail |
| 方法论 | 无 | 无 | **代码支持但产出 0**（`methodology` kind 库里 0 条） |
| 跨机维度 | 无（会串味） | 有 | 有 `machine_id` ✅ |

**第一个坏消息**：dsh-learning 自己的 `docs/05` 诊断的 F1–F6 六条结构性故障，
到今天**一条都没修**。dsh-learning 是在 evolve 旁边另建了一条更好的链路，
**没有接管 evolve 的职责**。evolve 仍在生产注入，dsl 在影子模式跑，两者并存。

> **2026-12-07 实测修正**：dsh-learning 侧的问题比 F1–F6 严重得多——
> **nightly 自 12-05 起 100% 崩溃**，连续两夜零产出，且只看到 1,013 个会话文件
> 里的 33 个。子代理诊断出 5 处缺陷（含 2 处让 active 集合不可信的闸门缺陷），
> 已全部修复并提交（见 §1.3）。**在重跑校验前仍保持影子模式不开注入。**

**第二个坏消息**：dsh-learning 的 `methodology` **产出 0 条**。
库里有 `insight` 2 条（active，跨 session 佐证），`methodology` 一条都没有。
目标是"具备自己总结更高层次方法论的能力"——**代码支持（`applyConclusion` 处理
`METHODOLOGY` 类型，`KIND_MAX_CHARS` 有 1200 的档），但实际没跑出来**。

原因已核：`topics` 每晚只跑 **1** 个 group（`topicResearchPerRun: 1`），
且 `proposeTopicGroups` 要求"至少两个项目的主张"才能成 topic——
而 91 条认知的 project 分布极散。**门槛设对了，但入口太窄。**

### 2.2 A 的推进三步

**A-1（近期）：修 evolve 的容量爆 —— 这是任何学习能写进去的前提** ✅ 已完成

> **2026-12-07 实测修正（重要）**：
> - `memoryMaxChars` **实配是 80000**（不是文档说的 20000 默认值），
>   confirmed 记忆 114,177 字符 = **143%**（不是 5.9 倍——那是按默认值算的）。
> - **pending 队列只有 8 条（上限 50），远未满，写入没有被丢弃**——
>   "写入被拒"的说法是错的。
> - `memoryMaxChars` 超限的后果**不是拒绝写入**，只是让 `memory_budget`
>   浮出裁剪候选（evolve 不自动删）。
> - **evolve v0.8.0 没有 dsh-learning 的 `enforceCapacity` 式自动退役**——
>   对应物是 `disposalMode: 'suggest'`（只提候选，不自动删）。
>   ⇒ "照搬 dsh-learning 的退役逻辑"在 evolve 上**没有对应实现**，
>   实际落地是：把 `memoryMaxChars` 对齐到实际用量（160000），
>   并把 `disposalMode` 设为 `suggest` 让它自动浮出低价值候选。
> - **"90% 的记忆是重复"是错的**：evolve 的注入内容是**每次召回时的完整快照**，
>   不是逐条记忆。所以"压缩注入"这个方向本身不成立。
>   真正的重复在**会话层**（同一条记忆被注入 17 次）——已由 P1 注入去重器解决。

- ✅ `memoryMaxChars` 80000 → **160000**（confirmed 现状 × 1.15，向上取整到 4 万倍数）
- ✅ project 回填 **73 条**（71 条旧映射 + 2 条判定为 `stock-selector-v2`）。
  **剩余 20 条 project 为空的是 `scope=user`**——用户级记忆全局可见是**正确语义**，不动。
  ⇒ 实测 project 为空的是 93 条，其中 73 条已归位、20 条本就正确。
- **效果**：本项目可见记忆从 **184 → 123**（省 33% 的无关记忆）
- ⚠️ 这一步要**停桥窗口**（脚本：`scripts/dsh_stop_bridge_window.sh`，实测全程 22 秒）

**A-2（中）：建注入通道的接管（并存对比，不是立刻替换）**

1. 先让 dsh-learning 的 `research_trail` 积累到有统计意义。
   **注意现状**：`sessions_learned` 里 `nothing: 289 / understood: 146 / blocked: 1`
   ——289 个 nothing 要看是不是选种太窄。
2. **隔离 profile** 做 A/B：evolve 注入 vs dsh-learning 注入 vs 都不注入，
   测"重复无效探索率"（基线 11 次/7 天）。
3. 达标后才挂生产 `feishu` profile。

**A-3（中）：方法论产出的破局**

- `topicResearchPerRun` 1 → 3~5。
- 允许"同项目跨 session"也成 topic（现在要求 2 个不同项目）。
- 查 `insight` 只有 2 条的原因（`KIND_MAX_CHARS`？证据跨度门槛？）。
- **验收**：至少 1 条 `methodology` 升 active，且**必须能被另一个项目的任务用上**
  （这才是"迁移"，也是第一份文档 §9 的核心指标）。

### 2.3 A 与 CI 的合并时机（明确：不要现在合并）

两边 schema 不同（CI: episodes/nodes/edges/evidence/problems；
dsl: episode/cognition/stage_event/...）。

**先让 CI 跑通 A02/A05，拿到真实证据，再决定是"CI 迁到 dsh-learning"
还是"dsl 吸收 CI 的设计"。** 过早合并会毁掉两个引擎
（第一份文档自己警告过"避免两个引擎长期分叉"）。

CI 侧刚拿到的真实证据（research 回流、主题分组、跨轮晋升）正是
dsl 缺的——但 CI 的证据量还太小（5 条 research episode），
不足以支撑 schema 级决策。**再跑几轮真实主动性再做合并决策。**

## 3. B 体系：从"目标树"到真正的目标演进

### 3.1 实测：B 现在退化成任务清单

```
goals 6 条 / tasks 5 条   ← 几乎 1:1
```

**真正缺的不是父子图，是"目标 → 分解 → 每周可执行步骤"这一层。**

第二份审阅的 B01–B07 都成立，但**优先级要重排**：

| 编号 | 状态 | 我的处置 |
|---|---|---|
| **B02**（`v3_initiative.py:130` 固定 `goal = active[0]`） | ✅ 已修 `bc76ee2` | 改为按五项可核验信号打分选择 |
| **"目标→步骤"层** | ✅ 已建 `e918937` | 新增 `ci/v3/decompose.py`；`v3_initiative.py` 改为「选目标 → 分解 → 执行第一步」 |
| **B04** blocked 后自动复评 | ✅ 已修 `36cbd43` | 不靠时间靠**证据**：卡点能力现在能用了吗 |
| B01（parent_ids 没传） | 未修 | 后置 |
| B03 / B06（缩进是活跃父数不是图深度） | 未修 | 后置 |
| B05（认知引用只验存在、不验状态） | ✅ 已修 `36cbd43` | 加 `ref_status` 校验器，默认只允许 active 引用 |
| B07 | 未修 | 后置 |

**B02 的实现（`ci/v3/goal_selection.py`）**：按五项**可核验的结构化信号**打分——
可续跑任务（+30）、认知支撑度（active +4 / candidate −3，**这是 B05 的部分修复**）、
不确定性（+2）、阻塞年龄（+5/天）、复评时效（+6）。

**为什么不让模型选目标**：模型选目标会形成"自己给自己派活"的循环，
倾向选看起来容易的或自己刚提的。选择依据必须是可核验的结构化信号，
让"为什么这轮做这个目标"可审计可复现；模型只在更下游发挥作用。

**真实数据验证**：2 个 active 候选，选出「尾盘异常放量过滤阈值标定」——
正是那 5 次自主研究实际卡住的目标（有 failed 任务可续跑 + 2 条 active 认知支撑）。
旧的 `active[0]` 会选另一个。

**"目标→步骤"层的实现（`ci/v3/decompose.py`）**：
一条合格步骤要能回答四件事——做什么（具体动作）/ 用什么做（工具·数据·权限）/
做完算什么成（**可判定**）/ 什么情况下放弃（卡住时能识别出"该要资源了"）。
结构化闸门拒收空洞动作（"深入研究 X"）与不可判定产出（"形成更深的理解"），
拒的进 `rejected` 不静默丢弃。

落库时 `tasks.checkpoint` 存**结构化续跑状态**
（action/deliverable/needs/give_up_if/est_minutes 的 JSON），
不再是那句"今天没有值得推进的"。

**接入后的行为变化**：**分解不出来 = 目标当前推不动** → 记 blocked 并发资源申请，
而不是硬凑一个"研究 X"的任务继续空转。

**真实目标验证**（`gl_6a6d3d43dc`，5 次研究卡住的那个）分解出 3 步：
① `intraday_minutes` 取 20 日 5 分钟 bar → CSV 矩阵
② 算尾盘放量倍数 → 20 个数值
③ 2×/3×/5× 三档阈值算 spearman → 3×2 表（rho + p 值）

### 3.1b B04 与 B05 的实现（`36cbd43`）

**B04（blocked 自动复评）**——`ci/v3/blocked_review.py`：

**不靠时间，靠证据**。"过了几天就复评"是错的——资源没补，复评只是再撞一次
同样的墙。复评做的是**对照**：卡点所指的能力，现在能用了吗？

能力映射表 `capability_map: {卡点片段 → 能力名}` **必须由调用方给**——
卡点是人/模型写的自由文本，没有可靠办法从文本反推能力名
（`build_capability_map()` 只做候选抽取，结果需人工复核）。

- 能力全部可用 → 恢复 active（记 reason：凭什么恢复）
- 只解除一部分 → 仍 blocked，但写清"还差什么"（比原卡点更精确）
- 无法映射 → **不动**（不猜）

恢复只让它**重新进入候选池**，由 B02 按证据决定本轮是否真做它——
"卡点解除 ≠ 目标可推进"（数据来了才发现假设不成立也是可能的）。
这保持了"选择依据可核验"的原则。

真实数据验证（`gl_73a7c7d4ab`，1 条 blocked）：
```
现状（无批量接口）→ 缺 [intraday_minutes_batch, pmam_history_bulk]
批量接口上线后      → 只缺 [pmam_history_bulk]
```

**B05（认知引用要验状态）**——`ref_status` 校验器 + `allowed_ref_statuses`
（默认只允许 `active`）。`candidate`/`superseded`/`retired` 都拒，
但**允许引用哪些状态是配置决定的**，不是硬编码。

注意：`candidate` 认知不是废的——它仍在候选池里（learn 层会把它升 active），
只是不能用来支撑**新目标**。

真实库验证：6 条目标的认知引用状态全是 `['active']`，B05 不会让现有目标失效。

### 3.2 B04 为什么最有价值

08 文档里 6 条目标有 1 条 blocked（"缺批量日内分钟数据"）。
**而实测数据证明这正是真问题**——5 次自主研究全部卡在同一处：

```
ep_60800536e96c  learned= "market_bars 工具的参数接口未知…无法获取任何日线或5分钟K线数据"
ep_418060d6f300  learned= "…需要 ETF 的日内 5 分钟线数据，但 market_bars 只返回日线数据…"
ep_b6ada0e3b1a6  learned= "…这是一个数据可得性瓶颈，不是分析能力瓶颈。"
ep_66873b22edc5  learned= "…当前数据粒度下，该研究目标无法推进。"
ep_1c73496675d8  learned= "…无法积累 N≥20 的样本进行统计检验…"
```

**B04（资源补上后自动复评）+ 会话治理（长任务跑得长）+ 数据闸门（分钟数据端点）
是一条链，不三件事。**

而且这 5 条 research episode 的结论都是 `今天没有值得推进的`，
但 payload 里的 `learned` 字段**写满了详实的诊断**——
⇒ **摘要丢掉了最有价值的部分。** 这是 §4 会话治理的直接证据：
不外置状态，长任务的信息会被压缩成一句废话。

### 3.3 B 的自主性验收标准

不是"目标树建好了"，而是：
1. 目标能在**没有人工干预**的情况下演进出新目标（修订、拆分、合并、退役）；
2. blocked 目标在资源补上后**自动复评并恢复**（B04）；
3. 每个目标都能分解到**当周可执行**的步骤；
4. 目标演进有留痕（旧版本不删，`revision` 递增）。

## 4. 会话长度治理（横切层，插在 B 之前）

**为什么排在 B 之前**：B 的目标是长期目标，但**上下文承载是短期记忆**。
长期目标跑在短期记忆上，每 80% 窗口被摘要一次，摘要是模型自己写的，
于是目标会随摘要逐层漂移——每次压缩都是一次有损转述。

实测证据：生产会话 `session-cca1d4be` 的 124 条 evolve 注入里，
**85 条、95,366 字符仍留在 surface，同一条记忆重复注入 17 次**。
compaction 只清掉 39 条，因为保留比 0.16 的近期尾部原样保留。

**详细施工见**：`/root/dsh-ws/dsh-feishu/docs/PLAN-2026-12-07-session-governance-bridge-handoff.md`
（已写完，可直接交给 Hermes 执行）。

四个层次，**不要混**：

```
① 压缩/裁剪   同会话内压中段成摘要        DSH 已有
② 淘汰         同会话内 surface replace 掉陈旧注入   【新增】
③ checkpoint   会话外置的持久状态                   【新增】
④ 交接         写 checkpoint + 桥切新会话 + 新会话读 checkpoint 【新增】
```

**用户已决定：切换触发权归桥**（agent 只请求，桥执行），保证能自动切和交接。
理由：agent 物理上不能自换 session（rc.3 无 `session/new` 工具，
`/new` 是桥级裸切无交接），所以必须过桥；且触发权在桥则切换可靠，
不依赖模型是否"想起来"该切。

### 4.1 CI 侧对应改造 ✅ 已完成（`fb4a99b` `e57a6ca`）

1. ✅ **transcript 有界化**：原来**纯 append**（6 处 append，无删除），
   工具结果全堆在里面。现在超阈值保留头（SYSTEM/工具目录/工作集/**当前任务**）
   与尾（最近 N 步），中间压成摘要。实测 8K 阈值下提示词稳定在 ~13K。
   **测试抓到一个真 bug**：head 原本只取 [:3]，把"当前任务目标"折叠掉了。
2. ✅ **外置 checkpoint**（`ci/v3/checkpoint.py`）：独立文件、原子写，
   不随上下文压缩丢失。存 objective/goal_id/steps_done/data_cutoff/
   confirmed_facts（带来源）/**excluded**/blocked_on/open_questions。

   **`excluded` 是省 token 的关键**——实测 5 次研究里 4 次撞同一堵墙
   （"market_bars 只返回日线"）。现在工具失败即记进 excluded，
   下一轮提示词里明说"这些已经试过并确认走不通，不要再试"。

   实测 5 次自主研究的 summary 全是"今天没有值得推进的"，
   但 payload 的 `learned` 字段写满详实诊断——**长任务的诊断在摘要层被丢掉了**。
   这就是"状态存在上下文里"的必然结果，checkpoint 专门解决它。

3. ✅ `tasks.checkpoint` 语义修复：分解出的步骤落库时写**结构化续跑状态**
   （action/deliverable/needs/give_up_if/est_minutes 的 JSON）。

4. ⬜ **桥侧交接**（unload+create + checkpoint 注入）——需 Hermes 施工，
   文档已就绪。

**为什么不用模型总结 checkpoint**：checkpoint 是有损压缩，用主模型压会引入
自我美化，也可能漏掉关键细节（正是上面 `learned` 被丢的教训）。
所以这里**由代码维护**（结构化累积），模型只负责填空部分。

## 5. 阶段总表

| 阶段 | 内容 | 退出证据 | 回滚 | 依赖 | 状态 |
|---|---|---|---|---|---|
| **P0** | A 学习闭环修复（CI） | 真实数据干跑：research 进种子、跨轮晋升判定正确、122 passed | git revert | — | ✅ `5af8261` |
| **P0'** | 桥 rc.3 迁移遗漏修复（3 处同源） | 生产：resume 保留 fable-5-2，无 fallback 循环 | git revert + 重启 | — | ✅ `3ed7258` |
| **P0''** | dsh-learning 五处缺陷（P0-1/2/3、P1-1/2/3） | 毒会话不崩且产出；archive 984 文件可见；闸门不再自证；84 passed | git revert | — | ✅ `5762137` `6b50103` `2289427` |
| **P1** | 会话治理步骤 1：注入淘汰器 | 生产：session-c2743f8c 出现 271 次 surface replace | 删插件行 | P0' | ✅ `552a145`+`76bcb52` |
| **P1'** | A-1：evolve 容量 + project 回填 | 本项目视野 184 → 123；memoryMaxChars → 160000 | 备份 + 停桥窗口 | — | ✅ 实测 22 秒窗口 |
| **P2** | CI 侧 B02（目标选择）→ **架构修正**：程序提供事实、模型决定方向 | 模型能选到"分数低但更值得做"的方向 | git revert | P0 | ✅ `bc76ee2` → `a5f3beb`（**否定分数设计**，见 §5.2） |
| **P2'** | CI 侧"目标→步骤"层 | 每目标有可执行步骤；checkpoint 是结构化续跑状态 | git revert | P2 | ✅ `e918937` |
| **P3** | 会话治理步骤 2–4：checkpoint + 交接（CI 专属） | 切会话后新会话含 checkpoint；连续 3 次交接目标不漂移 | 配置开关关 | P1 | 🟡 CI 侧完成（`fb4a99b` `e57a6ca`）：checkpoint + transcript 有界化；桥侧交接待 Hermes |
| **P4** | B04 blocked 自动复评 + B05 状态校验（按用途区分） | blocked 目标在资源补上后自动恢复；candidate 可作研究起点但不可作已成立事实 | git revert | P2, P3 | ✅ `36cbd43` → `133ce5d`（B05 按审阅意见改） |
| **P5** | CI 接入 DSH runtime（工具面换成 DSH 真工具） | CI 能用 bash/web/subagent | git revert | P3 | ⬜ 待做 |
| **P6** | A-2：dsh-learning 注入通道 A/B（隔离 profile） | 重复无效探索率下降 | 不上生产即回滚 | P0'', P2 | 🟡 前提已就绪（闸门修好+active 重审+归档回填+研究循环修复）；A/B 本身待做 |
| **P7** | A-3：方法论产出破局 | ≥1 条 methodology active 且被另一项目用上 | git revert | P6 | ⬜ 待做 |
| **P8** | dsh-learning 接管 evolve 记忆职责（分 profile 切） | 无重复注入；可回滚到 evolve | 切回 | P7 | ⬜ 待做 |

**新增的 P0'' 改变了 A 线的排序**：原计划里 P6（注入 A/B）在 P0 之后就能做，
但 dsh-learning 的闸门此前**让 active 集合不可信**（候选自证 + 证据跨度虚高）。
现在闸门修好了，但**历史晋升的结论不会自动回滚**——
所以在"重新过闸门 + 重跑校验"完成前，P6 仍不能开。

**关键排序理由**：
- P1 在 P3 前——不淘汰陈旧注入，checkpoint 会被污染。
- P3 在 P4 前——B 的目标演进依赖稳定的上下文承载。
- P6 在 P7 前——先证明 dsh-learning 注入更好，再谈方法论产出。
- P7 在 P8 前——方法论能力是接管 evolve 的前提，否则接管了也接不住。
- **P0'' 在 P6 前**——闸门不可信时，注入通道对比出来的结论也不可信。

## 6. 需要外部执行的部分（用户已决定给 Hermes）

**停桥窗口相关**：
1. ✅ **A-1**：evolve 容量修复 + 73 条 project 回填 —— **已由 agent 执行完毕**
   （脚本 `scripts/dsh_stop_bridge_window.sh`，实测窗口 22 秒）。
2. ✅ **P1**：注入淘汰器插件上线 —— **已由 agent 执行完毕**（生产验证 271 次去重）。
3. ⬜ **P3**：会话治理步骤 2–4（改 `/new` 为带交接；新增 checkpoint 插件）——
   **这才是真正需要 Hermes 做的**，因为它要新增 DSH 插件 + 改桥的 `/new` 路径。

**施工文档已就绪**：
- 桥改造：`/root/dsh-ws/dsh-feishu/docs/PLAN-2026-12-07-session-governance-bridge-handoff.md`
  （含源码位置表、守卫约束、重启纪律、验证清单、回滚、待定项）
- 桥缺陷诊断：`/root/dsh-ws/dsh-feishu/docs/DX-2026-12-07-bridge-glm-unexpected-switch.md`
- dsh-learning 诊断：`/root/dsh-ws/dsh-learning/docs/DX-2026-12-07-learning-cron-diagnosis.md`

**P3 的范围界定（用户 2026-12-07 拍板：会话治理主体是 CI，不是通用 agent）**：

| 层 | 通用 agent | CI |
|---|---|---|
| 体积治理（淘汰陈旧注入、压缩参数） | ✅ 需要 | ✅ 需要（已做 P1） |
| 目标漂移检测 | ❌ 无意义（不用体系 B，没有权威目标源） | ✅ 核心 |
| checkpoint + 交接 | ❌ 无意义 | ✅ 核心 |

⇒ 桥侧要做成**机制通用、判据可插拔**：漂移判据挂一个权威目标源，
CI 挂 goal store，通用 agent 留空自动关闭该项。

## 7. 群会话（用户第 4 问：能不能用群会话）

**能，已经有。** 桥的群会话机制已实现：

- `src/commands.js:856` 起——群聊列表 = 所有群会话
  （`chat-meta.json` 登记过的群聊用过的会话，含当前这条）。
- 群聊之间可能共用同一工作区，单靠 cwd 分不出群/私，**故按登记表收口**。
- `/sessions all` 可展开本工作区全部会话。
- 群模式由 `config.json` 的 `groups` 控制（`off` / `mention` / `all`），
  当前生产是 `'all'`。

已开的群「股票agent」= `oc_c034ac4717eb5346ad7558c83f3a9d17`（08 文档记载）。

**与会话治理的关系（重要）**：群会话反而**更需要**会话治理——
群里的消息密度高、话题跳跃快，漂移比私聊更快。
而且群会话按 chat 登记，正好可以做到**按群粒度的 checkpoint**。

## 8. 尚未解决 / 需要拍板

1. **CI 的 DSH 接入形态**：新 profile 还是现有 feishu profile 加一块？
   （前者的代价是要重建桥）
2. **dsh-learning cron 的 collector 报错**：`/root/.dsh-learning/cron.log`
   尾部有 `normalizeSession` 解析错误，在依赖它作为生产学习器之前必须诊断。
   现状：nightly 仍在跑（最近一次 collect files=31 episodes=590 inserted=1），
   但"插入 1 条"这个数字本身说明筛选很严。
3. **会话交接用 unload+create 还是 fork**：建议 unload+create + checkpoint 注入
   （fork 保留前缀，与"治漂移"冲突）。
4. **checkpoint 保留期**：建议 7 天 + 归档。
5. **体量阈值**：建议 0.35–0.4（远低于 compaction 的 0.8）。
6. **CI 与 dsh-learning 的 schema 合并方向**：等 CI 再跑几轮真实主动性再定。
7. **`test_v3_runtime.py::test_forced_convergence_on_last_step` 挂起**：非本次引入，
   待查（不阻塞主线）。

## 9. 文档与既有资产的对应

- 第一份方案 §8.2（A 学习回路）→ **P0 已完成**
- 第二份审阅 A02/A05/§6 → **P0 已完成**
- 第二份审阅 B01–B07 → **P2/P4**
- 第一份方案 §9（迁移度指标）→ **P7 的验收标准**
- 第一份方案 §4（CI 研究区工具面）→ **P5**
- 会话长度治理 → **P1/P3**
