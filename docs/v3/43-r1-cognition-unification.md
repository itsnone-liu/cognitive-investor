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
