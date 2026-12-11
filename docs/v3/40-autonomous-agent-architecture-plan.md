# 架构调整与实施方案（2026-12-12）

> **来源**：用户提供的《CI-Autonomous-Agent-Architecture-Adjustment-Plan.md》v1.0（2026-12-11）。
> 本文是 CI 侧的**执行版**：保留方案的原则与阶段划分，补上实施记录与实测证据。
>
> **状态**：R0 完成；R1–R5 待做。

---

## 0. 方案要点（复核后确认无误）

| 原则 | 复核结论 |
|---|---|
| 三项核心机制＝记忆(A)／目标激活(B)／会话管理 | ✅ 与 `docs/v3/37` 的框架一致 |
| Runtime 是运行中枢，**不是第二个大脑** | ✅ 活路径上确实没有程序评分选目标 |
| 自由探索服从根目标 | ✅ 根目标强制校验在活路径上；探索不要求先有 active 目标 |
| 调度/触发器/权限/预算/数据/工具是支撑机制 | ✅ 现状符合 |
| 不重建 DSH、不建 Agent OS | ✅ 与现有实现路线一致 |

### 0.1 方案指出的两处需要纠正的表述（本文已按实测改）

1. **"以累计 usage / 模型窗口计算上下文占用率"** —— 方案 §0.1 已明确这是错的，
   要以 **surface / 最终组装请求**为准。实测支持这个纠正：
   `tokenMeter.measure(session).surfaceTokens` 与 `totalTokens` 差了一个数量级
   （同一会话：10,596 vs 1,901）⇒ **累计 usage 不能代表下一次请求的输入长度**。
2. **"预留仍为估算，不能宣称实际消耗绝不超限"** —— 正确。
   实测：偏差比中位 0.949、超预留比例 31.4%、最大 1.134。
   ⇒ 只能说"**超预留会被真实记账并停止新增调用**"，不能说"绝不超限"。

---

## 1. R0：现状审计与调整基线（已完成）

### 1.1 基线一致性

方案 §0.1 引用的基线：

| 仓库 | 方案基线 | 审计时 HEAD | 一致？ |
|---|---|---|---|
| cognitive-investor | `906d002` | `906d002` | ✅ |
| dsh-feishu | `897db29` | `897db29` | ✅ |
| dsh-learning | `bcf37fe8` | 未改动 | ✅ |

⇒ **审计期间无漂移**，方案里的基线描述可直接采信。

### 1.2 真实边界（不记凭据，只记来源）

| 项 | 实际值 | 来源 |
|---|---|---|
| **实际运行 profile** | `alpha`（独立 headless）；生产桥是 `ci`；处暑是 `feishu` | `D:\dsh\home\profiles\` |
| **alpha 的模型路由** | `glm-coding/glm-5.3`（contextWindow 200000） | `alpha/cordis.patch.yml` |
| **CI Python Runtime 的模型路由** | `tokenplan-deepseek-pro` / `-flash`（**订阅池**，contextWindow 131072） | `config/default.yaml:11-30`、`config/prod.yaml` |
| **预算权威** | 小白马 `D:\dsh\ci\data\budget.db`（`ci/v3/budget.py` 两阶段记账） | `budget-gate.js` → `budget_cli.py` |
| **预算额度** | `default: 49,000,000` / `trade: 1,000,000` | `ci/v3/workspace.py:44` DEFAULT_CONFIG |
| **认知权威（两库并存）** | ① `D:\dsh\learning\learning.db`（dsh-learning：`cognition` 113 条 / `cognition_note` 10 条）<br>② `D:\dsh\ci\data\cognition.db`（CI 旧库：`nodes` 45 条 / `episodes` 187 条） | ⚠️ 见 §1.5 |
| **根目标权威** | `D:\dsh\ci\config\v3.yaml` 的 `root_goal` | `constraints_ref: 02-runtime-contract@v0.1` |
| **交易约束来源** | `config/default.yaml:74`（`pre_market: 08:10` 等阶段时刻）+ `ci/v3/workspace.py:48-49`（`max_orders_per_stage: 3`） | 程序执行，不由模型决定 |

⚠️ **一处口径分歧（方案未提，值得记录）**：
alpha 的 headless 回合走 **glm-5.3**（200K 窗口），
而 CI 的 Python Runtime 走 **tokenplan-deepseek-pro**（131K 窗口、订阅池）。
⇒ **两套路由、两套窗口、两套账**。方案 §7.1 说"预算归属 Alpha 而非机器"，
但当前 `budget.db` 记的是 **alpha profile 的 glm 调用**，
Python Runtime 的 tokenplan 调用**走的是另一本账**（`ci/v3/budget.py` 那本，
在小白马上由 `v3_initiative`/`v3_shadow_run` 使用）。
⇒ R3 的"统一账本"必须处理这个分叉。

### 1.3 强制路径识别（区分"文件存在"与"活路径调用"）

方法：**AST 静态导入闭包**——从 `scripts/v3_wake_run.py` 出发递归展开
（同包相对 import + 绝对 `ci.v3.*` import）。

```
导入闭包里的 ci.* 模块（3）：
  budget
  v3_wake_run
  wake
```

| 模块 | 性质 | 在 alpha 唤醒路径上？ | 生产调用者 |
|---|---|---|---|
| `ci/v3/goal_choice.py` | LLM 选目标（已去掉程序打分） | ❌ | 仅 `scripts/v3_initiative.py:33` |
| `ci/v3/decompose.py` | 强制分解 | ❌ | 仅 `ci/v3/runtime.py:19` ← `scripts/v3_initiative.py:36` |
| `ci/v3/goal_selection.py` | **程序数值打分选目标** | ❌ | **零**（只被 `tests/test_v3_goal_selection.py` import）⇒ 事实上死代码 |
| `ci/v3/runtime.py` | 旧 Python 运行时（计划→选→分解→执行） | ❌ | 仅 `scripts/v3_initiative.py`、`scripts/v3_shadow_run.py` |
| `ci/v3/learn.py` / `ingest.py` / `verification.py` | 认知写入/摄取/验证记录 | ❌ | `v3_learn_once.py` / `v3_initiative.py` |

⚠️ `goal_selection.py` 正是方案 §3.2 禁止的"程序相关性评分"：
`:150 +30`（可续跑）、`:162 +4×active 认知`、`:170 -5`、`:173 -8`、
`:179 +2`、`:185 +min(8, age*0.5)`、`:190 +6` → `:194` 降序 → `:208` 取 `candidates[0]`。
⇒ **不在活路径，但代码还在**。按方案 §R0"不盲目删除历史兼容代码"，
**标注为暂缓**，不删。

**活路径上真正存在的强制项**（这些是方案允许的"权威边界"，不是"替模型判断"）：

| 强制项 | 位置 | 性质 |
|---|---|---|
| 根目标必须存在（fail-closed） | `ci/v3/wake.py:391-404` | 权威状态校验 ✅ 方案要求 |
| 当日预算可用 | `ci/v3/wake.py:408-430` | 资源边界 ✅ |
| 运行锁（不重复启动） | `ci/v3/wake.py:434-445` | 并发保护 ✅ |
| 目标引用的认知 ID 必须真实存在 | `ci/v3/goals.py` propose 闸门 | 引用真实性 ✅ 方案 §9.1 要求 |
| 目标必须有依据说明 | `ci/v3/goals.py:133` 注释明写"**不检查**这个方向值不值得做" | 结构校验 ✅ 方案 §3.2 允许 |

**不存在的东西**（逐条核实）：
- ❌ 强制目标登记（无 active 目标也能唤醒；`goals.py:475-478` 注入
  "（当前无激活目标；这恰恰是重新思考方向的时候…）"）
- ❌ 强制分解
- ❌ 固定研究流水线
- ❌ "请展示自主性"类措辞（唤醒提示全文见 §1.6）

### 1.4 合成配置核实（不是"patch 文本里有"，而是"合成树里有"）

⚠️ 一次**假阳性**值得记：文本扫描 `alpha/cordis.patch.yml` 里有 `feishu-bridge` 字样
⇒ 看起来"飞书桥挂在 alpha 上"⇒ 会得出"alpha 会跟生产桥抢飞书长连接"的错误结论。

**实际用 `--dump-config` 验合成树**：

```
合成树 entry 数: 112
  feishu-bridge: no     ← 不在合成树里
  goal-inject / goal-tools / budget-gate / a1-recall / cognition-note
  / reflection-opportunity / headless-runner / agent-default-model / llm-pi-ai: YES
```

⇒ **alpha 没有飞书桥**（那是我早前手工摘掉的块；后来 profile 从 ci 重建时
文本又带回来了，但合成树里没有）。

⇒ **教训**：查"某个插件挂没挂"必须验**合成树**，不能扫 patch 文本——
方案 §9.1 说的"不能只检查工具注册成功、插件日志"正是这个意思。

### 1.5 认知库分叉（方案 §2.2 已知，本文给出实际规模）

| 库 | 表 | 规模 |
|---|---|---|
| `D:\dsh\learning\learning.db`（dsh-learning，**新**） | `cognition` / `cognition_note` / `episode` / `checkpoint` … | cognition 113、note 10、checkpoint 32 |
| `D:\dsh\ci\data\cognition.db`（CI，**旧**） | `nodes` / `episodes` / `edges` / `evidence` / `problems` … | nodes 45、episodes 187、edges 23 |

⚠️ **ID 命名空间不同**：CI 旧库是 `nd_*`，dsh-learning 是 `cog_*` 等。
目标库里现有 `cognition_refs` 引的是 **`nd_*`**（CI 旧库）。
⇒ 方案 §2.2 要求的"带来源的稳定引用（store + node_id + revision）"
是**必须做**的——现在引用无法区分来自哪个库。

### 1.6 唤醒提示全文（方案 §9.2 要求"中性唤醒"）

```
这是一次自主活动机会。
你现在可以自己决定要不要做事、做什么——继续推进已有的方向、探索新的方向、或者什么都不做。
没有需要你完成的任务清单；目标体系里也没有为你选好的活。
如果决定做事，就用你手上的工具真去做；如果觉得现在不值得投入，直接说明理由并结束。
```

⇒ 无方向、无候选、无"请展示自主性"。且明确允许"什么都不做"并要求给理由。
**符合方案 §9.2 的"中性唤醒"要求。**

### 1.7 备份与可恢复验证（方案 §R0 要求"验证备份可恢复"）

备份到 `D:\dsh\backup\r0-20261211T230633\`（SHA-256 记录）：

| 文件 | 大小 | sha256（前 16） |
|---|---|---|
| `goals.db` | 61,440 | `916541381455df1e` |
| `budget.db` | 180,224 | `554e01e1b8dbe53f` |
| `cognition.db` | 1,056,768 | `7eeeec4751289894` |
| `learning.db` | 58,773,504 | `eb9375d06a46d299` |
| `v3.yaml` | 153 | `28b6262b4e69ba35` |
| `ci-prod.yaml` / `ci-default.yaml` | 1,718 / 2,018 | `7574f4ea9abb13af` / `4d918ef656956b7f` |
| `alpha-patch.yml` / `ci-patch.yml` | 35,970 / 36,451 | `cfe9042399d158c0` / `7c95e87f9ba7de3c` |

**可恢复验证不是"文件在不在"，而是拿备份开一个库跑真查询**：

```
[OK] goals.db:    goals=7  goal_events=16  tasks=5
[OK] budget.db:   reservations=175  calls=175  deviations=105  pools=8
[OK] cognition.db: episodes=187  edges=23  …
[OK] learning.db: cognition=113  cognition_note=10  checkpoint=32  …
```

⇒ 四个库都是**可用的状态快照**，不是空文件或损坏拷贝。

⚠️ 旧备份 `D:\dsh\backup\pre-systemb-20261211T081132` 等在目录列表里显示 0 bytes
——那是**目录条目**的大小，里面有 75 项实际内容。不必误判为"备份是空的"。

### 1.8 保留 / 修改 / 暂缓清单（方案 §R0 的完成标志）

**保留（已验收，不重做）**
- `ci/v3/goals.py`（GoalStore + 状态机 + 引用真实性校验）
- `ci/v3/goal_cli.py`（JSON CLI 契约层）
- `ci/v3/wake.py` / `wake_cli.py` / `scripts/v3_wake_run.py`（B2-3 的唤醒门与运行器）
- `ci/v3/budget.py` + `plugins/budget-gate.js`（`llm/stream` 预算网关）
- `ci/v3/checkpoint.py`（结构化续跑状态，含 `excluded`）
- dsh-learning 的记忆演化路线（方案 §2.1：不重做）

**修改**
- `docs/v3/28`、`docs/v3/37` → 标注为历史，执行入口指向本文 ✅ **本轮已完成**
- 认知引用要带来源（store + node_id + revision）—— 目标层与 A 层的接口
  （方案 §R1；`nd_*` 与 `cog_*` 命名空间不同是必须做的原因）
- 预算：把 CI Python Runtime 的 tokenplan 路由并进同一本 Alpha 账本
  （方案 §R3；当前是两本账，见 §1.2 的口径分歧）

**暂缓（不删，但不得进活路径）**
- `ci/v3/goal_selection.py`（程序数值打分）—— 事实上死代码，保留供历史测试
- `ci/v3/goal_choice.py`、`ci/v3/decompose.py`、`ci/v3/runtime.py`
- `scripts/v3_initiative.py`、`scripts/v3_shadow_run.py`
  （旧 Python 主动循环；B2-3 的唤醒路径已取代它们）
- `docs/PLAN-2026-12-07-session-governance-bridge-handoff.md`
  （桥级会话治理方案，headless Alpha 不适用）

### 1.9 R0 尚未完成的部分（如实记录）

- **两套认知库的统一**（§1.5）只完成了"摸清现状"，**未做迁移**——
  方案 §2.2 要求"先实现现有 A 的真实查询并保留原库历史映射"，
  属 R1 范围。
- **两套模型路由/两本预算账**（§1.2）只记录，未合并——属 R3。
- **硬隔离未审计**：方案 §6.3 要求"核查工作区与控制面的 OS 权限、
  数据库/CLI 服务调用权限、模型凭据及外部网络通道"。
  本轮**未做**——当前 alpha 用的是与 CI 桥**同一套 Windows 账户**
  （`dorgu`），也就是说"Alpha 能直接改 SQLite 权威库"在当前部署下**是可能的**。
  ⇒ 这是 R3 的前置硬条件，**在它验收之前不得开启持续无人值守生产运行**
  （方案 §R3 末尾的约束）。

---


### 1.10 两处需要用户确认的发现

1. **两个认知库并存**（`learning.db` 的 `cognition` 表 vs CI 的 `cognition.db` 的 `nd_*`）。
   方案 §2.2 说"最终以 Alpha 的系统 A 为长期认知权威，CI 原库保留为历史证据或经过验证的迁移来源"。
   ⇒ 但**当前 alpha 实际在两个库里都写**：A 的写入口（`a1-recall`/`cognition-note`）→ `learning.db`；
   CI 的 `cognition_refs` 引用 → `cognition.db`。
   ⇒ 目标引用跨库指向 `nd_*`，而 A 的长期知识在 `cog_*`——
   **R1 的"A/B 引用统一定义最小接口"是这件事的落点**，不是可以绕过的细节。

2. **交易约束的权威源有两份**（`config/default.yaml:74` 与 `ci/v3/workspace.py:48`），
   `v3.yaml` 只用 `constraints_ref` 指过去。
   ⇒ R1 之前需要确认哪一份是权威、另一份是否只是 `DEFAULT_CONFIG` 的展开。

---

## 2. R1–R5（待做）

见方案 §8 的阶段定义。要点：

| 阶段 | 内容 | 状态 |
|---|---|---|
| R1 | 目标激活与根目标约束下的探索（探索 Run 无派生目标也要合法） | 待做 |
| R2 | 活动组织与会话组织（模型主动提交 continue/handoff/wait/finish 意图） | 待做 |
| R3 | 执行自由度与工程边界（**硬隔离**、统一账本、主动沟通） | 待做 |
| R4 | 统一运行与真实自主实验（Alpha 自己开展研究） | 待做 |
| R5 | 长期观察与按需改进 | 待做 |

