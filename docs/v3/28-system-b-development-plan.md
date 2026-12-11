# 系统 B 开发计划（2026-12-11）

> **执行入口已变更（2026-12-12 晚）**：B1–B5 阶段划分**保留为历史工程记录**，
> 后续工作按 `docs/v3/40-autonomous-agent-architecture-plan.md`
> （架构调整与实施方案，R0–R5）组织。本文不再作为开发入口，
> 但其中的能力清单与实测结论仍然有效。
>
> 系统 B = Agent 围绕长期目标**持续发展、调整自身行动方向**的机制。
> 系统 A 解决"Agent 怎样认识世界"，系统 B 解决"Agent 根据自己的认识决定接下来做什么"。
>
> 本文档回答：**B 怎么开发**。现有 V3 已有大量能力，本文档只做增量设计与任务拆解。

---

## 0. 一句话总纲

**不重写 V3，把 V3 的目标层变成 DSH Agent 可调用的工具，并取消两处压制自主性的硬限制。**

系统 A 已经在 DSH 侧落地（`dsh-feishu/plugins/a1-recall.js` + `dsh-learning`），
系统 B 走**同一条路**：能力留在 `cognitive-investor`（Python）里，DSH 侧只做薄适配（CLI + 插件）。

| | 系统 A | 系统 B |
|---|---|---|
| 能力实现 | `dsh-learning`（JS，~/.dsh-learning/learning.db） | `cognitive-investor`（Python，~/.dsh-v3/data/goals.db） |
| DSH 侧适配 | `plugins/a1-recall.js` + `memory-tools.js` | `plugins/goal-tools.js` + `plugins/goal-inject.js`（新建） |
| 调用方式 | 注入（pre-step）+ 主动工具（memory_search/get） | 注入（pre-step，分层激活）+ 主动工具（goal_search/propose/revise/retire） |

---

## 1. 现状核查（2026-12-11，基于 CI HEAD `2f308825`）

### 1.1 能力盘点

| 能力 | 现状 | 位置 |
|---|---|---|
| 用户设定不可自行修改的根目标 | ✅ 已实现（只读副本，不落库） | `ci/v3/goals.py:GoalStore.root()` |
| 子目标存储及状态管理 | ✅ 已实现（6 状态 + 事件流） | `goals.py` `goals`/`goal_events` 表 |
| 目标父子关系 | ✅ 数据结构已具备（`parent_ids` + 环检测） | `goals.py:propose/_check_acyclic` |
| 模型自主选择研究方向 | ✅ 已实现初版（程序给事实、模型决定方向） | `ci/v3/goal_choice.py` |
| 目标分解为具体任务 | ✅ 已实现（结构化闸门） | `ci/v3/decompose.py` |
| 任务中断及续跑 | ✅ 已实现部分（checkpoint） | `ci/v3/checkpoint.py` |
| 每日 Token 预算 | ⚠️ 有独立模块，但**只管 Python Runtime 内的模型调用** | `ci/v3/budget.py:BudgetGateway` |
| 认知框架验证生命周期 | ✅ 接口已建立 | `ci/v3/verification.py` |
| DSH 通用执行环境 | ✅ 小白马已具备 | `/opt/dsh-021` + `~/.dsh/profiles/feishu` |
| A/B 自主演化闭环 | ❌ 尚未接通 | — |

**结论：V3 不需要重新开发，需要的是「接入」和「松绑」。**

### 1.2 两处压制自主性的硬限制（本轮必须取消）

用户 2026-12-11 明确指出这两条与自主性冲突，核查属实：

#### 限制一：没有 active 目标时 initiative 提前退出

`scripts/v3_initiative.py:314-323`：

```python
active = goals.goals(status="active")
if not active:
    msg = "今天没有值得推进的目标：..."
    return 0          # ← 直接退出
```

这意味着 Alpha 在**所有旧目标结束之后，反而不能自主产生新目标**——
恰恰是最该产生新目标的时候被卡死。

同一逻辑在 `ci/v3/goal_choice.py:275-276` 还有第二处：

```python
if not facts:
    return GoalDecision(action="stop", reason="没有候选目标")
```

#### 限制二：新研究方向必须能用现有数据和工具回答

`ci/v3/goal_choice.py:252-253`（SYSTEM 提示词硬性要求 3）：

> 如果选 "explore"，新方向必须能用现有数据/工具回答——不能是要新数据源的空想。

这限制的是「主动寻找新资源的能力」——而资源寻找本身应当是问题求解的一部分（用户 §5）。

### 1.3 本机（D 处暑 / RainYun-c438TDGn）实测事实

| 项 | 实测值 | 验证方式 |
|---|---|---|
| 百炼 TokenPlan 可用模型 | `deepseek-v4-pro` / `deepseek-v4.1-flash` / `deepseek-v4.1-flash-1017` / `deepseek-v4-flash-0731` 全部 200 | 直连 `token-plan.cn-beijing.maas.aliyuncs.com` |
| DSH 子 Agent 可钉到百炼 | ✅ `dashscope-tokenplan/deepseek-v4.1-flash-1017` | 实跑子 Agent，session 日志 `request/header` 确认 |
| DSH 会话记录 token 用量 | ✅ `assistant/message.data.usage.{inputTokens,outputTokens,totalTokens}` | 解压 session.v4.jsonl.zstd 逐条查 |
| CI V3 测试基线 | ✅ 275 passed | `python3 -m pytest tests/ -q` |
| CI 目标库现状 | 6 目标（active 2 / blocked 1 / retired 3）、13 事件、5 任务 | `~/.dsh-v3/data/goals.db` |
| 小白马 MINGT | ✅ DSH 0.2.1-rc.3，6 个 profile（ci/feishu/headless/pilot-*） | `ssh -i ~/.ssh/mingt_ed25519 mingt`（100.119.11.123） |

### 1.4 三台机器的分工（2026-12-11 逐台核实）

| 机器 | 地址 | 角色 | DSH | CI V3 代码 |
|---|---|---|---|---|
| **小白马 MINGT** | 100.119.11.123（Windows, `dorgu`） | **Alpha 的 DSH 宿主** | ✅ 0.2.1-rc.3 | ✅ `D:\dsh\ci\cognitive-investor` |
| 芒种 DESKTOP-N0HHQN3 | 100.84.28.40（Windows） | 体系 A 试点三臂 | ✅ | — |
| 处暑 RainYun（本机） | 100.94.254.42 | 生产桥 + 体系 A 记忆 | ✅ 0.2.1-rc.3 | ✅ `/root/project/workspace/cognitive-investor` |
| 汤圆 | 100.93.62.110 | CI 定时任务宿主（`ci-pre`/`ci-tail` 等 timer） | ❌ 无 DSH | ✅ `/opt/cognitive-investor` |

小白马的 `ci` profile 里已经挂着体系 A 的 `a1-recall`——**它才是 Alpha 的
DSH 宿主**。B1 就落在这里（`D:\dsh\ci\data\goals.db` 是目标库，
`D:\dsh\ci\data\cognition.db` 是认知库）。

⚠️ **一处我自己查错过的记录**（保留下来避免下次重犯）：
第一轮我 SSH 到 100.93.62.110 发现"没有 DSH"，据此写了"小白马未装 DSH"。
那是**汤圆**（CI 定时任务宿主），不是小白马。小白马是 100.119.11.123，
走 `~/.ssh/mingt_ed25519` + `dorgu` 账户，`~/.ssh/config` 里的 `mingt` 别名。
⇒ **先查清机器分工再下结论**。

---

## 2. 设计决策

### 2.1 分层架构（照搬系统 A 的已验证路径）

```
┌─ DSH Agent（处暑 feishu profile）─────────────────────┐
│  plugins/goal-inject.js   ← pre-step 分层注入（激活目标）│
│  plugins/goal-tools.js    ← 主动工具（query/propose/…） │
└───────────────┬───────────────────────────────────────┘
                │ execFile（进程边界，薄适配）
┌───────────────▼───────────────────────────────────────┐
│  cognitive-investor/ci/v3/goal_cli.py（新增）         │
│    ← JSON 进 / JSON 出，不含业务逻辑                  │
├──────────────────────────────────────────────────────┤
│  ci/v3/goals.py（已有，+revise/reparent）              │
│  ci/v3/goal_choice.py（已有，+取消两处限制）          │
│  ci/v3/cognition.py（已有，A 的引用校验器）            │
└───────────────────────────────────────────────────────┘
                │
                ▼
        ~/.dsh-v3/data/goals.db
```

**为什么保留 Python 侧**：
1. 目标层已有的三道闸门（贡献路径 / 认知引用 / 退役条件）、引用幻觉防护、
   环检测、事件流，全部在 `goals.py` 里，已被 275 个测试覆盖。
2. 在 DSH 侧重写 = 重做一遍，且丢掉"目标必须引用 A 的真实认知"这条防线。
3. 系统 A 也是这个形态（能力在 `dsh-learning`，DSH 侧是薄插件）——**同构**，
   不引入第二种架构风格。

**为什么用 CLI 而不是常驻服务**：
`memory-tools.js` 已经证明这条路径可行（`execFile` + JSON + 超时 + 幂等注册）。
CLI 的好处：无常驻进程、无端口、无生命周期管理；DSH 侧插件只做参数转发。

### 2.2 目标动态激活（用户 §6）

照搬系统 A 的动态召回/工作集退出经验，映射到目标层：

| 目标层次 | 上下文管理 | 实现 |
|---|---|---|
| 根目标 + 硬约束 | **始终可见**，外部权威提供 | `GoalStore.injection()` 已实现 |
| 当前活动目标 | 随当前任务激活 | `goal-inject.js` 按会话当前目标查 |
| 相关上层目标 | 按需加载 | `goal_search` 工具按需拉 |
| 其他目标 | 自主查询 | `goal_search` 工具 |
| 历史目标 | 保留演化记录，**不默认注入** | `goals.db` 事件流，不进上下文 |

**关键语义：目标的活跃 ≠ 目标的价值。**
某个重要方向可能因缺资源休眠数月，等外部条件变化后再激活。
所以 `suspended` 状态**不参与**注入的默认分支，但**可以**被 `goal_search` 主动查到，
并且"复评条件"到期时会被重新唤醒。

### 2.3 B 层与 A 层的边界（不可越界）

用户原话：**"目标不能反过来决定认知的真伪"**。

实现为硬约束（不是提示词）：

| 规则 | 落地位置 |
|---|---|
| 目标必须引用 A 中**真实存在**的认知 | `goals.ref_validator`（已有） |
| 目标**不能**创建/修改认知节点 | `goal_cli.py` 不暴露任何写 A 的命令 |
| 认知状态反过来**可以**让目标失效 | `goals.ref_status` + `allowed_ref_statuses`（已有） |
| `purpose="act"`（据以交易）只允许引用 `active` 认知 | `goals.propose`（已有） |

最后一条是关键的防线：**想验证一个尚未成立的假设 → 允许引用 candidate；
想据此下单 → 只许引用 active。** 这个区分已存在且有测试（`test_v3_goal_ref_status.py`）。

### 2.4 资源作为阶段性目标（用户 §5）

**不建固定的资源获取流程**——资源寻找本身就是问题求解的一部分，由 DSH 提供通用能力
（bash / web / fs）即可。系统 B 侧只做两件事：

1. **解除限制二**：新方向不再要求"能用现有数据回答"。
2. **保留一道成本闸门**：涉及外部成本或授权的行为（购买数据、扩大权限、增加服务器）
   → 走已有的 `outbox` 资源申请通道，**需要用户批准**。
   代码：`ci/v3/outbox.py` + `kind="resource_request"`（`v3_initiative.py:405` 已有先例）。

资源类目标在目标层用 `dependencies` 字段表达缺什么，`blocked_review.py` 已能
"卡点所指的能力现在能用了吗"地复评——**不需要新机制**。

### 2.5 激励（用户 §7）：本阶段不增加任何奖励体系

不加分、不加虚拟多巴胺、不奖励研究数量/交易次数/目标完成数。
理由已由用户给出：不加就无法区分行为来自目标导向还是代理指标。

**代码层面的落实**：`goal_cli.py` 不提供任何"计分/积分"接口；
`goals.py` 的 `goal_events` 只记 `propose/activate/suspend/block/resume/achieve/retire/review/merge`
——**没有 score 字段**，结构上就不可能偷偷加代理指标。

---

## 3. 阶段计划（B1–B5）

用户定的阶段划分基本保留，补上每阶段的**完成标志（可验证）**与**任务拆解**。

### B1：将目标存储及管理接入 DSH（**当前阶段**）

**完成标志**：小白马/处暑的 DSH Agent 能自主查询、创建、修订目标——
不是"代码写完"，是**真实会话里模型调了这几个工具并成功落库**。

| 任务 | 内容 | 产出 |
|---|---|---|
| **B1-T1** | `ci/v3/goals.py`：补 `revise()`（改标题/期望状态/贡献路径/退役条件/引用）与 `reparent()`（改父子关系，带环检测）；SQLite 开 WAL | `goals.py` + 单测 |
| **B1-T2** | `ci/v3/goal_choice.py`：**取消两处限制**（无候选时允许 explore；SYSTEM 提示词去掉"必须能用现有数据回答"）；新增 `candidates` 为空时走"新方向生成"路径 | `goal_choice.py` + 单测 |
| **B1-T3** | `ci/v3/goal_cli.py`（新增）：JSON CLI 契约。`list` / `get` / `propose` / `revise` / `set_status` / `search` / `events`。含认知引用校验与错误码 | `goal_cli.py` + 单测 |
| **B1-T4** | `dsh-feishu/plugins/goal-tools.js`（新增）：注册 `goal_search` / `goal_get` / `goal_propose` / `goal_revise` / `goal_retire` 五个工具 | `goal-tools.js` + `test/goal-tools.test.mjs` |
| **B1-T5** | `dsh-feishu/plugins/goal-inject.js`（新增）：pre-step 分层注入。根目标始终可见 + 当前激活目标按会话上下文注入（预算内、去重、随任务切换退出） | `goal-inject.js` + `test/goal-inject.test.mjs` |
| **B1-T6** | 挂载到 `~/.dsh/profiles/feishu/cordis.patch.yml` + 真实会话验收 | profile patch + 验收记录 |

**B1 不做的事**（明确划界，避免范围蔓延）：
- 不做周期性自主运行（B2）
- 不做 A↔B 双向闭环（B3）
- 不接模拟投资（B4）

### B2：接入周期性自主运行与统一资源预算

**完成标志**：不需要用户发消息，也能开展研究；且**每日 Token 上限是真的上限**。

| 任务 | 内容 |
|---|---|
| B2-T1 | 周期触发器（cron / DSH schedule）：三种活动机会——① 周期性自主运行 ② 获得新认知或外部信息 ③ 完成任务或遇到瓶颈 |
| B2-T2 | **统一预算网关**：现在 `BudgetGateway` 只管 Python Runtime。必须覆盖 DSH 侧主 Agent / 子 Agent / 模型切换 / 失败重试 / 自主研究的**实际消耗** |
| B2-T3 | 预算超限时的降级路径（停止自主调用、不静默失败） |

**B2-T2 是本阶段最难的一条**，用户已明确警示：
> 否则每日 Token 上限就只是配置，不是真正的资源约束。

**已探明的可行路径**：DSH 会话日志里 `assistant/message.data.usage` 带
`{inputTokens, outputTokens, totalTokens}`（实测确认）。因此可以：
1. 在 `goal-inject.js` / `goal-tools.js` 同层挂一个 usage 观察插件，
   从 `agent/pre-step` 或 session 事件流累计当日消耗；
2. 与 `BudgetGateway` 的 `pools` 表共享同一份额度（`daily_tokens: 50,000,000`，
   `default: 49,000,000` / `trade: 1,000,000`）；
3. **两阶段记账**：调用前按 `估计输入 + 最大输出` 预留，完成后按实际结算，
   差额释放——与 `ci/v3/budget.py` 已有实现同构。

⚠️ 保留意见：DSH 侧只有**事后**的 usage 记录，没有**预留**接口。
严格的两阶段预留需要在 DSH 请求路径上做拦截（`agent/request` waterfall 可用，
见 `dsh-agent-loop/lib/index.js:1191`）。**B2-T2 的具体做法待 B1 跑通后定，
不在本轮预先设计死。**

### B3：打通系统 A 与 B 的双向关系

**完成标志**：新认知能影响目标；研究结果能更新认知。

| 任务 | 内容 |
|---|---|
| B3-T1 | A → B：认知状态变化（`candidate → active`、`active → superseded/retired`）触发目标复评。`goals.ref_status` 已能判状态，缺的是**触发器** |
| B3-T2 | B → A：目标产出（研究结论）回流成 A 的 episode。`runtime.py` 已有 episode 回流，需支持"由目标驱动"的任务 |
| B3-T3 | 跨库引用：CI 的 `cognition.db`（`nd_*`）与 dsh-learning 的 `learning.db`（`cog_*`）**id 体系不同**，需要一层映射 |

⚠️ **B3-T3 是已知缺口**：A 现在有两套实现（CI 自有 `cognition.db` 与
dsh-learning 的 `learning.db`），而 B 的目标引用的是 CI 那套的 `nd_*`。
B1 阶段先让目标引用 CI 自有认知库；B3 再做统一。**不要在 B1 阶段就试图统一**——
那是 A 线的收尾工作，不应阻塞 B。

### B4：接入模拟投资环境

**完成标志**：在既定交易规则下完成决策、交易和结果反馈。

原定规则保留：盘中三次决策机会（`pre_market: open` / `noon: pm_open` / `tail: close`）、
长期目标、每日资源上限。**具体目标数值以用户的正式设定为准，不擅自确定。**

| 任务 | 内容 |
|---|---|
| B4-T1 | 阶段令牌与下单闸门对接（B→交易的边界：`purpose="act"` 的目标才可下单） |
| B4-T2 | 成交规则与事后结算反馈回路 |
| B4-T3 | 交易结果回流成 A 的 episode（成功/失败/收益） |

### B5：长期演化实验

**完成标志**：观察认知结构、目标结构和实际表现的变化。

- 观测指标：目标数量与层次分布、目标平均存活期、退役率、切换频率、
  每目标 Token 消耗、认知被目标引用的比例。
- **不设代理指标奖励**（用户 §7）。实验是观察，不是打分。

---

## 4. DSH 侧实现要点（照搬系统 A 的已验证经验）

从 `a1-recall.js` / `memory-tools.js` 抄来的**硬约束**：

| 要点 | 原因（都是实测踩过的坑） |
|---|---|
| 工具注册必须**幂等** | DSH 的 inject 回调会按 agent/scope 执行多次 ⇒ `tool "x" is already registered` |
| `execFile` + JSON + 超时 | 与 `memory-tools.js` 同构 |
| 注入去重靠**指纹** | 同一查询重复注入会堆 25 条一样的记忆（实测过） |
| 任务切换时旧注入**退出** | `decision.messages` 会落盘成持久 user/message ⇒ 不主动退就累积 |
| **不要**在配置文件里加 `disabled: true` 却带 `config:` | DSH 会**忽略** `disabled`（`row.config !== void 0` 时） |
| scope/machine **只能从 Runtime 侧取** | 工具参数不能扩大访问范围 |

---

## 5. 通用化策略（用户 §9）

现阶段以 Cognitive-Investor 为试验场，**不新建通用仓库**。

抽离的时机与边界：
- **等机制经过实践验证**（B3 或 B4 之后）再抽离可复用部分。
- 抽离时**只抽通用层**（根目标管理 / 目标演化 / 资源管理 / 自主任务调度 / 结果反馈），
  投资专用的（模拟账户、交易规则）留在 CI。
- 判断标准：通用层**不 import 任何 CI 专有模块**。这可以在 B1 就先立下——
  `goal_cli.py` 只依赖 `goals.py` + `cognition.py`（仅引用校验），
  不碰 `broker/` `tools/registry.py` 等交易侧代码。

---

## 6. B1 交付清单与验收（2026-12-11 已完成）

| # | 任务 | 验收 | 证据 |
|---|---|---|---|
| 1 | 本计划文档 | ✅ | `docs/v3/28-system-b-development-plan.md` |
| 2 | B1-T1 goals.py 增量 | ✅ | `revise`/`reparent`/WAL；16 条新测试 |
| 3 | B1-T2 取消两处限制 | ✅ | 10 条新测试（含 2 条防回归锁） |
| 4 | B1-T3 goal_cli.py | ✅ | 33 条新测试；CLI 实跑真库 |
| 5 | B1-T4 goal-tools.js | ✅ | 21 条测试（含 5 条防回归锁） |
| 6 | B1-T5 goal-inject.js | ✅ | 35 条测试 |
| 7 | B1-T6 挂载 + 真实会话 | ✅ | 见下方"真实验收" |

**测试**：CI 275 → **334 passed**；dsh-feishu goal-tools 21 + goal-inject 35 全绿。

### 6.1 真实验收（小白马 MINGT，真实 headless 回合）

不是"代码写完"，是**真实 Agent 回合里模型自己调了目标工具**：

```
[goal-inject] inject goals=2 chars=600 used_tokens=224        ← 目标注入生效
[goal-tools] registered goal_search, goal_get, goal_propose,
             goal_revise, goal_set_status                     ← 5 个工具注册成功
request/header: config={provider: dashscope-tokenplan,
                        model: deepseek-v4.1-flash-1017}      ← 订阅档路由
assistant/message → tool-call goal_search {"query":"net_NAV_CAGR","limit":50}
tool/result        → {"goals":[{"id":"gl_6c87e51109",...
assistant/message → tool-call goal_get {"goal_id":"gl_6a6d3d43dc"}
tool/result        → {"goal":{"id":"gl_6a6d3d43dc","status":"active",...
assistant/message → "Goal id: `gl_6a6d3d43dc` — status: `active`."
```

`gl_6a6d3d43dc` 是 `D:\dsh\ci\data\goals.db` 里**真实存在的 active 目标**
（尾盘异常放量过滤阈值的量化标定）。

**反幻觉闸门实测**：让 Agent 用不存在的认知 id 建目标 →
`无效目标：引用了不存在的认知 ['nd_definitely_not_real']——引用必须来自 A 的真实节点`。
目标**建不起来**。

### 6.2 部署位置

- **小白马 MINGT**：`ci` profile（Alpha 的 DSH 宿主）+ `headless` profile（验收用）
- **处暑本机**：feishu profile（生产桥）
- 备份：`D:\dsh\backup\pre-systemb-20261211T081132`

### 6.3 部署过程中发现并修掉的 4 个真实缺陷

| 缺陷 | 症状 | 修法 |
|---|---|---|
| CLI 失败原因丢失 | 退出码 2 时原因在 **stdout**，插件只取 stderr ⇒ 模型只看到命令行回显 | `extractCliError()` 优先读 stdout 的 `ok:false.error` |
| 按字符截断产出非法 JSON | `slice(0, maxChars)` 从 JSON 中间切 ⇒ "Bad control character in string literal" | `truncateResult()` 按结构裁剪，永远产出合法 JSON |
| headless profile 无模型 | 默认 `deepseek-official` ⇒ `MISSING_CREDENTIAL` | 配 `dashscope-tokenplan` 订阅档路由 |
| SCP 传中文 .ps1 弄坏字节 | Windows 上 UTF-8 被弄坏 ⇒ PowerShell 解析报错 | 运维脚本一律 ASCII-only |

### 6.4 本轮不做

B2 及以后（周期运行、统一预算网关、A↔B 闭环、模拟投资、长期演化实验）；
目标数值设定（等用户正式设定）。

---

## 7. 审阅后的修正（2026-12-11 第二轮）

用户审阅指出四处问题，**全部属实**，已改。第二轮顺带把 B2-1 也做了实测。

### 7.1 四处修正与验证

| # | 审阅意见 | 修正 | 验证 |
|---|---|---|---|
| 1 | 没有 active 目标时**根目标也不注入**（`injectEmpty=false` 把整个注入块挡掉） | 根目标与动态分支**分开管理**；`injectEmpty` 不再控制根目标 | 小白马实测：0 个 active 时 `root_text` 仍有根目标，`branch_text` 说"这恰恰是重新思考方向的时候" |
| 2 | 根目标读不到时静默套用默认值 | 新增 `--strict-root`：读不到就显式失败（退出码 2） | 单测 3 条（缺配置失败 / 有配置成功 / 宽松模式仍可用） |
| 3 | 目标状态时效性强，"新旧 id 有交集就保留"会漏掉 active→retired | 判据改成**目标库的权威版本号** `state_version`；版本一变就整体替换分支 | 单测 6 条；小白马实测 `state_version` 从 `ge_aa9cb01e1e:13` 变到 `ge_20d413b9c6:15` |
| 4 | 目标依据不该强制用已有认知；认知库缺失时又不该放行假引用 | 依据分两种形态：**给了 id 必须验真** / **没给 id 必须写 evidence_note**；认知库缺失时引用一律不通过 | 单测 6 条（探索性假设正当 / 无依据被拒 / 假引用仍被拒 / 清空引用需补依据） |

### 7.2 我自己那轮验收里说过头的一句话

上一版 §6.1 写"动态激活的证据：注入里的目标数随目标状态变化 2→3→2"。

**这只能证明注入块变了，不能证明模型上下文里的旧目标已退出**——
审阅指出得对。交集判据下，旧批次里有 B 就不会退，
而 A 已经从 active 变成 retired ⇒ 上下文里还写着"A 是 active"，那是错的。

⇒ 现在才有真正的替换机制（`state_version` 驱动），也才有资格说"旧目标退出了"。

### 7.3 另外补的（审阅 §6）

- `goal_revise` 的工具描述原写"会合并进已有引用"，Python 层实际是**替换**
  ⇒ 描述改正，并写明清空引用时必须给 evidence_note。
- DSH 工具层原来没暴露 `reparent` / `merge` ⇒ 新增两个工具（5 → 7），
  Alpha 现在能自主重组目标之间的关系。

### 7.4 §7 记忆容量：不按原计划收回 300

审阅说"最新实验没发现小容量能带来明显性能优势，不建议到 12-24 机械收回"。**同意。**

实测数据（2026-12-11 查处暑库）：active 547 条 / 358,895 字符，
其中 **430 条真正被用过或注入过**，只有 117 条从没被用过。
回到 300 意味着按"最近最少使用"退役至少 247 条——包括大量确实在用、
只是最近没被召回的认知。

⇒ `~/.dsh/learning.env` 保持 700 / 420,000，但把注释从"12-24 收回默认值"
改成**为什么不该照搬 300**（原上限来自早期上下文管理，不是检索性能的结论；
分层召回修正后"库大伤害召回"这个前提已不成立）。
并写明何时该重新评估（召回变慢 / nightly 退役数持续上升 / 出现"有却召不回"）。

---

## 8. 下一轮（B2）的入口

B2 最难的一条是**统一资源预算**——现在的 `BudgetGateway` 只管 Python Runtime 内的
模型调用，DSH 侧的 Agent/子 Agent/重试消耗**不在账上**。

### 8.1 B2-1 已做（实测，不是推测）

见 `docs/v3/29-b2-1-request-lifecycle.md`。结论摘要：

- ✅ `agent/request` waterfall **覆盖子 Agent**（探针捕获到来自另一个 agent id 的请求）
- ✅ 子 Agent 的消耗**有** usage 记录（3 个子会话各 1 条，10,271–10,279 tokens）
- ❌ 但 payload 里 provider/model 都是 null——路由在 waterfall **之后**才定
- ⇒ 事后结算能覆盖全部；调用前预留**不能按实际模型做**

### 8.2 B2-1 还差三项（已补完，2026-12-12）

用户点名的四类情形，本轮只验了"真实子 Agent"：
**模型切换 / 失败重试 / 额度耗尽**都还没验。

⇒ 已由 `docs/v3/30`（B2-1b）补完：六类场景全部实测，
并发现"失败请求没有 usage"与"session/title 绕过所有拦截且零 usage"两个漏洞。

### 8.3 B2-2 已完成（2026-12-12）

见 `docs/v3/35`（B2-2 预算网关）。要点：

- **拦截点是 `llm/stream`，不是 `agent/request`**——后者拿不到
  provider/model/messages/maxTokens，既估不出输入也拿不到 usage，
  只能做事后统计、**做不了预留**。
- `llm/stream` 与物理补全请求**严格 1:1**（含重试、含并发子 Agent），
  且有否决权（拒绝后物理请求 0）。
- **`session/title` 的调用也走 `llm/stream`**（`purpose === "session-title"`），
  usage 可捕获 ⇒ **可以计入预算**（推翻了 B2-1b 的一个假设）。
- 失败尝试的 usage chunk 是 `{0,0}` 而非缺失 ⇒ 结算按**预留上界**计，不记 0。
- 并发不超发已验（多进程 + 多线程）。

⇒ 下一轮：**B2-3 自主唤醒**，然后 B2-4 额度耗尽与续跑、B2-5 资源申请与主动沟通。
（`dsh-learning` 的预算钩子单列，见 `docs/v3/35` §7。）
