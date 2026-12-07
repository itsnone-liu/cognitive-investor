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

## 2. A 体系：从复刻到通用，再到取代 evolve

### 2.1 当前三方现状（实测）

| | evolve | CI 的 A | dsh-learning |
|---|---|---|---|
| 存储 | JSON，182 条活 / 118K 字符 / **超预算 5.9 倍**（`memoryMaxChars=20000`，非文档说的 80000） | SQLite，44 节点 / 187 经历 | SQLite，1650 episode / 91 认知 |
| 注入 | 3 条 / 1200 字符，每步，**从不回收** | 每次运行组工作集 | **影子模式，从不注入** |
| 提取 | 只看 user/assistant 文本（**87.6% 的信息在工具侧，看不见**） | 看工具轨迹 ✅ | 看工具轨迹 ✅ |
| 研究 | 无 | 有（runtime） | Researcher + Topics，311 条 trail |
| 方法论 | 无 | 无 | **代码支持但产出 0**（`methodology` kind 库里 0 条） |
| 跨机维度 | 无（会串味） | 有 | 有 `machine_id` ✅ |

**第一个坏消息**：dsh-learning 自己的 `docs/05` 诊断的 F1–F6 六条结构性故障，
到今天**一条都没修**。dsh-learning 是在 evolve 旁边另建了一条更好的链路，
**没有接管 evolve 的职责**。evolve 仍在生产注入，dsl 在影子模式跑，两者并存。

**第二个坏消息**：dsh-learning 的 `methodology` **产出 0 条**。
库里有 `insight` 2 条（active，跨 session 佐证），`methodology` 一条都没有。
目标是"具备自己总结更高层次方法论的能力"——**代码支持（`applyConclusion` 处理
`METHODOLOGY` 类型，`KIND_MAX_CHARS` 有 1200 的档），但实际没跑出来**。

原因已核：`topics` 每晚只跑 **1** 个 group（`topicResearchPerRun: 1`），
且 `proposeTopicGroups` 要求"至少两个项目的主张"才能成 topic——
而 91 条认知的 project 分布极散。**门槛设对了，但入口太窄。**

### 2.2 A 的推进三步

**A-1（近期）：修 evolve 的容量爆 —— 这是任何学习能写进去的前提**

- `memoryMaxChars` 20000 → 对齐实际内容量。**用户已决定：直接照搬 dsh-learning
  的 `activeMaxChars: 120000` + 退役逻辑。**
- 清 pending 队列（50/50 满则丢弃）。
- 回填 project：`scripts/v3_memory_rescope.py --map /root/.dsh/backups/rescope_map_20261206.json`。
  **注意实测**：活记录里 project 为空的是 **93 条**，映射文件只覆盖 71 条，
  剩 22 条要另判。
- ⚠️ 这一步要**停桥窗口**。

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
| **B02**（`v3_initiative.py:130` 固定 `goal = active[0]`） | 未修 | **第一个修**——它让系统退化成"按创建顺序取第一个" |
| **"目标→步骤"层** | 缺 | **第一个建**——这才是 B 自主性的实体 |
| **B04** blocked 后自动复评 | 未修 | **第二个做**——见下，最有价值 |
| B01（parent_ids 没传） | 未修 | 后置 |
| B03 / B06（缩进是活跃父数不是图深度） | 未修 | 后置 |
| B05（认知引用只验存在、不验状态） | 未修 | **必做**——否则 B 拿 candidate 当 established 用 |
| B07 | 未修 | 后置 |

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

### 4.1 CI 侧对应改造（优先级低于 A 学习闭环，可并行）

1. `ci/v3/runtime.py` 的 transcript 是**纯 append**（6 处 append，无删除）
   → 改有界（最近 N 步 + 摘要）。
2. `tasks.checkpoint` **在用但语义没用**（5 条全是"今天没有值得推进的"）
   → 存结构化续跑状态（下一步做什么、已排除什么、数据截止日）。

## 5. 阶段总表

| 阶段 | 内容 | 退出证据 | 回滚 | 依赖 |
|---|---|---|---|---|
| **P0** ✅ | A 学习闭环修复（CI） | 真实数据干跑：research 进种子、跨轮晋升判定正确、122 passed | git revert | — |
| **P0'** ✅ | 桥 rc.3 迁移遗漏修复 | 生产：resume 保留 fable-5-2，无 fallback 循环 | git revert + 重启 | — |
| **P1** | 会话治理步骤 1：注入淘汰器 | 目标会话 surface 内 evolve 节点数下降，内容不丢 | 删插件行 | P0' |
| **P1'** | A-1：evolve 容量修复 + project 回填 | 写入不再被丢弃；93 条空 project 处理完 | 备份 + 停桥窗口 | 用户批准停桥 |
| **P2** | CI 侧 B02 + "目标→步骤"层 | 目标选择不再取 active[0]；每目标有可执行步骤 | git revert | P0 |
| **P3** | 会话治理步骤 2–4：checkpoint + 交接 | 切会话后新会话含 checkpoint；连续 3 次交接目标不漂移 | 配置开关关 | P1 |
| **P4** | B04 blocked 自动复评 + B05 状态校验 | blocked 目标在资源补上后自动恢复 | git revert | P2, P3 |
| **P5** | CI 接入 DSH runtime（工具面换成 DSH 真工具） | CI 能用 bash/web/subagent | git revert | P3 |
| **P6** | A-2：dsh-learning 注入通道 A/B（隔离 profile） | 重复无效探索率下降 | 不上生产即回滚 | P1', P2 |
| **P7** | A-3：方法论产出破局 | ≥1 条 methodology active 且被另一项目用上 | git revert | P6 |
| **P8** | dsh-learning 接管 evolve 记忆职责（分 profile 切） | 无重复注入；可回滚到 evolve | 切回 | P7 |

**关键排序理由**：
- P1 在 P3 前——不淘汰陈旧注入，checkpoint 会被污染。
- P3 在 P4 前——B 的目标演进依赖稳定的上下文承载。
- P6 在 P7 前——先证明 dsh-learning 注入更好，再谈方法论产出。
- P7 在 P8 前——方法论能力是接管 evolve 的前提，否则接管了也接不住。

## 6. 需要外部执行的部分（用户已决定给 Hermes）

**停桥窗口相关**：
1. **A-1**：evolve 容量修复 + 71 条 project 回填（停桥，实测还有 22 条要另判）。
2. **P1**：注入淘汰器插件上线（`cordis.patch.yml` 加行；可不停桥，但建议先隔离 profile 验）。
3. **P3**：会话治理步骤 2–4（改 `/new` 为带交接；新增 checkpoint 插件）。

**施工文档已就绪**：
- 桥改造：`/root/dsh-ws/dsh-feishu/docs/PLAN-2026-12-07-session-governance-bridge-handoff.md`
  （含源码位置表、守卫约束、重启纪律、验证清单、回滚、待定项）
- 桥缺陷诊断：`/root/dsh-ws/dsh-feishu/docs/DX-2026-12-07-bridge-glm-unexpected-switch.md`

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
