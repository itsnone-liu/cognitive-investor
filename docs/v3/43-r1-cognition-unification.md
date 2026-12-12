# R1 认知主体统一 —— 设计与迁移方案

> 用户 2026-12-12 的决定：
> > CI 原有认知保真迁入系统 A；原始研究证据保留来源及历史记录；
> > 目标中的认知引用建立稳定映射，不丢失历史依据；
> > 新产生的认知统一进入系统 A；认知召回统一使用系统 A；
> > 认知修订与重构复用系统 A 的现有机制。
>
> ⚠️ 特别强调：**CI 不再独立发展一套股票领域的记忆系统**。
> 股票研究只是一种认知活动；由此形成的认知（统计学、经济学、社会行为、
> 研究方法）可以相互联系与重构，**不应被限制在股票研究的知识结构里**。

---

## 一、侦察到的事实（2026-12-12 实测）

### 1.1 CI 侧的认知数据

⚠️ **不在 `cognition.db` 里**——那个库只有 `evidence`(52) + `problems`(10)。
真正的认知表在 **`ci-snapshot.db`**（实测 23 张表）：

| 表 | 行数 | 内容 |
|---|---|---|
| `cog_nodes` | 22 | 认知节点（id 形如 `nd_` + 10 位 hex） |
| `cog_versions` | 47 | 版本历史（每个节点的历次修订） |
| `cog_edges` | 31 | 节点间关系（`depends_on`/`applies_to`/`supports`/`contradicts`/`refines`） |
| `explanations` | 18 | 解释（`ex_` 前缀） |
| `problems` | 10 | 问题（`pb_` 前缀） |
| `predictions` | 99 | 预测及其检验结果 |
| `decisions` | 55 | 决策封存 |
| `revision_log` | 38 | 修订日志 |
| `reflections` | 70 | 反思 |
| `world_model` | 56 | 世界模型快照 |
| `evidence` | 46 | 证据 |

⚠️ 两个库最后写入都在 **2026-12-09**（3 天前）——CI 侧目前**没有在持续写**。

### 1.2 系统 A 侧

`learning.db` 的 `cognition` 表：**113 条**。

| 维度 | 取值 |
|---|---|
| `kind` | `env_fact`(42) `procedure`(33) `lesson`(26) `preference`(7) `insight`(4) `methodology`(1) |
| `scope` | `project`(97) `machine`(12) `user`(4) |
| `origin` | `induction`(107) `external`(6) |
| `access_level` | `open`(113) |
| `status` | `candidate` / `active` / `retired` |

### 1.3 目标对认知的引用（关键）

`goals.cognition_refs` 里共引用 **3** 个认知 id：

    nd_1d3632dcb9d8    nd_3dc053ccb979    nd_a7bc80de968d

⚠️⚠️ **这三个 id 在 CI 的任何表里都找不到**（`cog_nodes`/`cog_versions`/
`revision_log`/`predictions`/`decisions`/`world_model`/`reflections` 全部查过）。

而且**长度对不上**：真实节点是 13 字符（`nd_` + 10 hex，如 `nd_855470bb57`），
这三个是 14 字符（`nd_` + 12 hex）。

⇒ **这是历史遗留的悬空引用**：目标引用了认知，但那些认知**不存在**。
迁移时必须**如实处理**——不能凭空造出来，也不能静默丢掉。

---

## 二、kind 映射：按**认知论角色**，不是按领域

CI 的 5 个 kind（`framework`/`mechanism`/`method`/`observation`/`boundary`）
是"这条认知在论证里扮演什么角色"；系统 A 的 kind 是"这条认知**是什么类型**"。

⚠️ **不能按名字硬套**。逐个对照系统 A 的文档语义（`docs/12-cognition-structure-layer.md`）：

| CI kind | 论证角色 | 系统 A kind | 依据 |
|---|---|---|---|
| `framework` | 组织性框架（"宏观：研究大资金运动"） | `framework` | 名字与语义**都**对得上（框架 = 跨领域借用 + 结构映射） |
| `mechanism` | 因果机制 | `methodology` | 机制是"为什么"，方法论是"怎么检验"；CI 的 mechanism 节点带 `falsifiers` ⇒ 更接近 methodology |
| `method` | 可操作方法（"三层过滤"） | `procedure` | 系统 A 的 `procedure` = "怎么做" |
| `observation` | 观察到的现象 | `hypothesis` | 系统 A 的 `hypothesis` = 待验证的断言；观察尚未被证伪前就是假设 |
| `boundary` | 适用边界（"X 不可用"） | `lesson` | 边界 = 从经验里学到的"什么时候**不**该做" |

⚠️ **但这套映射不是最终裁决**——系统 A 有 `curate.mjs` 的闸门会按 kind
决定准入（`framework` 只能进 candidate，等等）。
⇒ 迁移时**按目标形态**落库（`status` 显式给），**不重新走一遍闸门**
（那是"新认知生成"的流程，不是"旧认知迁移"的流程）。

---

## 三、迁移的三条保真原则

1. **不丢 id**：CI 的 `nd_xxx` 原样保留为系统 A 的 `id`（前缀不冲突）。
   ⇒ 目标里的 `cognition_refs` **不用改**——这正是"稳定映射"最省事也最不容易错的做法。
2. **不丢历史**：`cog_versions`(47) 逐条迁成系统 A 的 `revision` 递增记录；
   `revision_log`(38) 的修订理由并入。
3. **不丢来源**：`evidence_refs` / `world_model` / `reflections` / `predictions` /
   `decisions` 各自落到系统 A 的对应位置，**带上原始 id** 以便回溯。

### 3.1 版本怎么迁（`nd_xxx` + version → 系统 A 的 id + revision）

系统 A 的 `cognition` 是 **id + revision**（`supersedes` 串起链条），
CI 是 **id + version 字段**（一条行一个版本）。

映射规则：

    CI:  nd_xxx  version=3  status=active
    → A:  id=nd_xxx  revision=3  status=active
        （同 id 的更高 version 作为 supersedes 链上的前驱）

⚠️ 系统 A 的 `cognition` 表**一行一个 id**（`id` 是 PRIMARY KEY），
所以只能迁**最新版本**那一行；历史版本要落到别处。

⇒ **决定**：历史版本迁到系统 A 的 `episode` 表
（episode 有 `content`/`evidence_refs`/`signal` 等字段，且本来就是"经历"的载体），
或者更直接——迁到一个**新增的迁移留痕表**。

⚠️ 更好的做法：**先看系统 A 有没有"版本/修订"的既有机制**——
用户说"认知修订与重构复用系统 A 的现有机制"。
⇒ 迁移前必须先查清那个机制是什么，不能自己造一个。

---

## 四、目标的状态分离（存续 vs 激活）

用户 2026-12-12：

| 状态 | 含义 |
|---|---|
| 长期有效 | 仍然值得追求 |
| 当前激活 | 此次认知活动正在关注 |
| 暂未激活 | 仍然有效，但现在不需要处理 |
| 退役 | 已完成、失效或不再值得追求 |

⇒ **存续状态**留在 `goals.status`（candidate/proposed/active/retired）；
⇒ **激活状态**是**当前会话的工作集**，不必是数据库字段。

（待实现时确认：是否需要一个轻量的"当前工作集"载体。）

---

## 五、开放探索

用户 2026-12-12：
> Alpha 在投资研究过程中发现现有的资金行为分析可能存在因果识别问题，
> 它应该可以**直接开展**关于因果推断方法的研究，而**不需要先建立**一个正式的派生目标。
> 研究之后，它可以自行判断是否值得形成一个长期目标。
> 甚至探索后没有形成新目标，也是完全合理的结果。
> ⚠️ 不要设置探索比例、强制目标数量、固定探索流程，
> 也**不要重新引入程序化价值打分**。

⇒ 设计约束：
- 认知库里出现"因果识别有疑问"这类认知 ⇒ Alpha **能**直接去研究它；
- 不需要先 `goal_propose`；
- 研究完**可以**不产生新目标；
- ⇒ 关键不在"加个探索流程"，而在**去掉障碍**：
  ① 探索时能自由调用认知库/召回；
  ② 探索的产出**允许**只进认知库不进目标库；
  ③ **不得**有任何程序按比例/数量/分数驱动探索。

---

## 7. 实施结果（2026-12-12 下午，实测）

### 7.1 迁移了什么

| CI（源：`ci-snapshot.db`） | 数量 | 去向 |
|---|---|---|
| `cog_nodes` | 22 | 系统 A `cognition`（+25 个历史版本行） |
| `cog_versions` | 47 | 沿 `supersedes` 链（版本化） |
| `cog_edges` | 31 | 系统 A `cognition_rel`（**31/31 全部可映射**） |
| `evidence` / `problems` / `explanations` | 46/5/18 | 辅助节点 + `research_trail` |
| `predictions` / `decisions` / `reflections` | 99/55/70 | `research_trail`（seed_kind 区分） |
| `world_model` / `revision_log` | 56/38 | `research_trail` |

**实测写入**：认知 47 行 + 辅助 238 + 研究痕迹 318 + 关系 30。

⚠️ **幂等**：`research_trail` 没有唯一约束 ⇒ 重复跑会把每条痕迹**再写一遍**
（实测 198 = 99×2）⇒ 加了 seed_ref 查重；第二次跑验证：955 不变。

⚠️ **迁移前自动备份**（`.pre-r1-<ts>.bak`）。

### 7.2 CI 认知能被系统 A 召回（实测）

    '影子敞口' → nd_5d7c1916df    '资金行为' → nd_f4d2d92be7
    '风险度量' → nd_ae2a71ba55    'regime'  → nd_0f89137af4

⇒ Alpha **可以自由召回**这些认知，不必先建立派生目标。

### 7.3 目标激活（实测）

    activate   → {"activated": true,  "status": "active"}   ← status 不变
    deactivate → {"activated": false, "status": "active"}   ← status 不变
    injection → 三段结构

⚠️ 目标里原先引用的 3 个 `nd_*`（12 位）在**任何库里都不存在**
（真实节点都是 13 位）⇒ 那是**历史悬空引用**，迁移无从映射。
已记入 `docs/v3/44`，等目标侧决定怎么办。

---

## 8. R1 收尾（2026-12-12 下午，审阅后）

### 8.1 三个"悬空"引用：其实在另一个库

CI 有**两个**认知库，上一轮只迁了 V1 那个：

| 库 | 表 | 行数 | 谁在用 |
|---|---|---|---|
| `ci-snapshot.db` | `cog_nodes` | 22 | V1 旧体系；`derived_from` 的来源 |
| `cognition.db` | **`nodes`** | **45** | **V3 —— 目标引用指向的就是这批** |

id 长度差异（12 位 vs 10 位）是**两代生成逻辑**的差异
（`nd_{uuid4().hex[:12]}` vs `[:10]`），不是引用了已删除的认知。
⇒ 已补迁 V3 的 45 节点 + 187 episodes + 7 关系 + 45 引用映射。

### 8.2 引用校验切到系统 A（最后一个关键接口）

- `ci/v3/ref_map.py`：`cognition_ref_map(legacy_id → store + node_id + revision)`
- **node_id 与 legacy_id 相同** ⇒ 目标里已有的引用**不用改写**
- 校验器改读系统 A 的 `cognition` 表（不再是 CI 的 `nodes`）

实测：真实系统 A id → 接受；编造的 id → 拒绝（防幻觉仍有效）。

### 8.3 迁移语义与召回污染

按审阅意见调整：

| CI 类型 | 映射 | 说明 |
|---|---|---|
| framework | framework | 同意 |
| mechanism | methodology | 保留原 kind 作来源信息 |
| method | procedure | 基本同意 |
| observation | hypothesis | 保留原 kind，暂不改系统 A 分类体系 |
| boundary | lesson | 暂保留 |
| explanation | insight | 基本同意 |
| problem | hypothesis | 与假设区分 |
| evidence | env_fact + **candidate** | 支撑材料，不进正常召回 |

关系名 `depends_on` / `refines` / `applies_to` **不映射**，原名进 note
（依赖 ≠ 支持，细化 ≠ 替代）。

**召回污染已修**：46 条迁入的证据从 `active` 降为 `candidate`；
预测同理 ⇒ 迁入的研究材料不再挤占正常认知的召回位。

### 8.4 目标激活：会话作用域

新增 `goal_activation(goal_id, scope, at, reason)`：

- 激活记录带 **scope**（DSH 侧传 session id）
- 工作集按 scope 查 ⇒ **昨天的激活不泄漏到今天**
- 注入次序反转：**当前激活优先占预算**，长期有效段用剩下的
- `deactivate` 只影响本 scope（不会连带清掉别的会话的记录）

实测：`activate sess-X` → `sess-X: ['gl_...']`、`sess-Y: []`。

### 8.5 额度入配置（不再每天手工设）

`v3.yaml` 加 `budget.pools`（用户维护的权威配置），
每日建池从那里读 ⇒ 不用再手工 `set-limit`。

### 8.6 R1 的四项达成

| | 状态 | 证据 |
|---|---|---|
| ① 认知主体统一 | ✅ | cognition 443 / rel 37 / trail 1142 / ref_map 45 |
| ① 引用稳定映射 | ✅ | 三个原悬空引用可解析 + 有映射 |
| ② 存续/激活分离 + 作用域 | ✅ | session-A/B 隔离实测 |
| ③ 开放探索（无程序化打分） | ✅ | 无探索比例/数量/分数驱动 |
| ④ 系统 A 接入统一预算 | ✅ | 经网关记账进同一本账 |

---

## 9. R2 实施（2026-12-12 晚）

### 9.1 归属：什么归 Alpha，什么归 Runtime

| 状态 | 控制主体 | 实现 |
|---|---|---|
| 根目标、交易规则 | 用户 | v3.yaml / trading-policy.yaml |
| 资源额度、权限范围 | 用户 | 账本 + ACL |
| 派生目标体系 | Alpha | goal store（经服务） |
| **下一次活动时间及条件** | **Alpha** | `D:\dsh\alpha\work\next_wake.json` |
| **工作状态、交接内容** | **Alpha** | `D:\dsh\alpha\work\checkpoint.md` |
| 实际启动进程、运行锁、资源检查 | Runtime | wake_run.py / WakeGate |

⇒ 唤醒意图**不经账本服务**（它不是权威状态）。

### 9.2 Alpha 的活动工具

    activity_sleep      安排下一次醒来（绝对时间 / 相对延迟 / 理由 / 接续方式）
    activity_wake_now   取消休眠，立刻继续
    activity_status     看当前 Run 与唤醒意图
    activity_handoff    保存交接（未完成工作/未解决问题/已排除路径）

### 9.3 Runtime 的决策（只执行，不审批）

    ① 有到期的唤醒意图 ⇒ 启动（**不审批**它的时间与理由）
    ② 意图没到期       ⇒ **不启动**（别打扰 Alpha 安排的休眠）
    ③ 没有意图         ⇒ 照常（fallback_minutes 是保底**间隔**，不是"要不要起"）

### 9.4 实证：Alpha 自主休眠（2026-12-12 21:22）

Alpha 在一轮真实回合后自己决定长时间休眠，理由充分：

> 影子账本要跑 250 天，唯一的决策点在 2.5 天后，理性行为是低频维护

它写下：

    {
      "wake_at": "2026-12-14T19:45:00",
      "reason": "周一 12-14 收盘后更新影子账本（shadow_exposure --prior --check --status --write）。周六已干跑验证管线健康且幂等，在此之前没有新交易日数据可处理。",
      "continuation": "new_session"
    }

并写了详细交接（命令顺序、"**先别 --force**"的警告、runbook 引用、下个决策点）。

Runtime 随后如实执行：

    {"woke": false, "reason": "alpha_asked_to_wait",
     "detail": {"reason": "wake_intent_not_due", "wake_at": "2026-12-14T19:45:00"}}

### 9.5 接续方式

    continue / new_session / end

- **continue**：接着用同一个 Session
- **new_session**：换一个 Session（交接信息从 checkpoint.md 取），**Run 不变**
- **end**：结束本次活动

⇒ `run_id` 跨 Session 不变；`session_id` 每个 Session 换一个。

### 9.3 R2-4：异常恢复（实测）

| 场景 | 结果 |
|---|---|
| 回合正常结束 | 锁释放，`run.json` 更新 |
| 回合被硬杀（残留 run 锁） | `check()` 回收死锁 → `ok=True`，下���次唤醒放行 |
| 跨日 | 额度池按 `v3.yaml` 重建（99M），spent 归零 |
| `run_id` 跨日 | **不变**（`run_20261212-233952`） |

### 9.4 真实回合里 Alpha 的行为（2026-12-13 00:38）

Alpha 醒来后：

1. **识别出唤醒是外部触发的** —— "这一轮是外部写入 `next_wake.json` 触发的唤醒"；
2. **只读复核**，确认状态未变；
3. **把唤醒重设回 12-14 16:30**（收盘后数据就绪，比原先的 19:45 更早）；
4. **改写 checkpoint.md 顶部为通用段落** —— 不写具体轮次；
5. **主动补了一条数据延迟规则**（尾部仍是 12-11 ⇒ sleep 45 分钟重试，最多 3 次，
   仍无数据则记"数据延迟"次日补，**不手工造行**）；
6. 最后把 `continuation` 设为 **`end`** —— 结束本次活动。

⇒ 关键：**它没有机械执行测试触发的意图**，而是识别出异常、恢复了真实计划。

### 9.4 收尾修正（2026-12-13）

| 问题 | 修法 |
|---|---|
| `run.json` 的 `session_id` 一直是空 | `_newest_session_id(args.dsh_home)` 没传 `--dsh-home` ⇒ 回落环境变量 `DSH_HOME` |
| 激活挂在 Session 上 ⇒ 换 Session 就丢 | 作用域改用 **Run id**（`run.json` 的 `run_id`）；同一 Run 内换 Session 自动延续，新 Run 默认空工作集 |

**为什么作用域是 Run**：用户 2026-12-12 的表里，「同一个 Run 切换 Session」是
「按 Alpha 的交接决定延续」——如果作用域是 Session，这一条做不到。

实测：
    activate  --scope run_20261212-233952 → activated=true, scope=run_...
    activated --scope run_20261212-233952 → 返回该目标 ✅
    同一 Run 换 Session → run_id 不变、激活延续 ✅
