# 身份边界补齐（2026-12-13）

> 这不是新增机制，是 R0 隔离和系统 A 通用化留下的**身份边界缺口**。
> 补齐后进入观察期，核心机制冻结。

## 一、认知实例独立（已完成）

### 实测的问题

`D:\dsh\learning\learning.db`（60 MB）被 **5 个 profile 共享**
（alpha / ci / feishu / headless / pilot-a1），且库里混着
**三台机器、三个不相关项目**：

| 表 | 内容 |
|---|---|
| cognition | 330 `cognitive-investor`(MINGT) / 45 `AI-Teaching-Assistant`(mangzhong) / 42 `stock-selector-v2`(RainYun) / 8 `dsh-ws`(RainYun) |
| episode | 3471 `stock-selector-v2` / 1434 `dsh-ws` / 854 `AI-Teaching-Assistant` |
| research_trail | 1142 行（`ci-*` 种子 = CI/Alpha 的研究历史） |

⇒ Alpha 的股票认知对**所有**这些 profile 可见；
   反过来，Alpha 也会召回别的 DSH 活动产生的认知。

### 做法（**不改 dsh-learning 内部架构**）

系统 A 的 `scope` 是 `{machine, project}`，**没有 Agent 维度**。
但按现有配置能力：**每个 Agent 一个 learning.db ⇒ 物理隔离**。

```
Alpha            → D:\dsh\alpha\cognition\learning.db   （独立实例 A₁）
普通 DSH Agent   → D:\dsh\learning\learning.db           （保持现状 A₂）
```

**Alpha 的实例内容**（从通用库继承适合它的，其余**原地保留**给别的 profile）：

| 表 | 通用库 | Alpha 实例 | 说明 |
|---|---|---|---|
| cognition | 443 | **340** | 只留 `cognitive-investor` + MINGT 机器级 + user 级 |
| cognition_rel | 37 | 37 | 无断链 |
| cognition_note | 28 | 28 | 全是 (project=None, MINGT) |
| episode | 6042 | **148** | 只留本机 Alpha 的（cognitive-investor/ws/dorgu） |
| stage_event | 1842 | 1438 | 按 episode 清理 |
| research_trail | 1142 | **505** | 保留全部 `ci-*` 种子（CI/Alpha 的研究历史） |

验证：`foreign_cognition = 0`（Alpha 实例零污染），通用库 443 条原样保留。

### 指针全部切换（不止数据库）

- profile 的三个插件 `dbPath`（note / reflect / recall）
- CI 侧目标引用校验（`DSH_LEARNING_DB`）
- ops 脚本（后台学习 / 观察汇总）

### 备份

`D:\dsh\backup\learning.db.<时间戳>.bak`

## 二、飞书双向沟通（待定）

### 现状

| 模块 | 状态 |
|---|---|
| `ci/v3/outbox.py` | **已有**：outbox（Alpha 只 enqueue）+ inbox（用户回复） |
| `ci/v3/notify.py` | **已有**：飞书投递（幂等、重试、不重复） |
| Alpha profile | R0 隔离时**摘除了**飞书桥 |
| Alpha 自主运行入口 | **未接入**主动沟通 |

`outbox.py` 的设计正好对应你要的语义：

> 1. **Alpha 不直接调飞书 API**：它只 enqueue，发送由独立投递器做
> 2. **dedup_key**：同一件事 7 天内只发一次
> 3. **频率分级**：urgent 立即发；其余合并，每日上限 3 条
> 4. **inbox** 记录用户回复，Agent 在**下一次 tick**读取，不打断当前任务；
>    回复是"待验证输入"，不是事实

### 关键约束（你的要求）

> 飞书消息最终进入的必须是 Alpha 本身的认知活动，
> 而不是另一个普通 DSH Agent 代替 Alpha 回答。

⇒ 桥必须跑在 **alpha profile** 下（这样它加载 alpha 的插件、
   alpha 的认知库、alpha 的目标库），而不是另起一个 DSH。

### 技术路径（已验证可行性）

- 小白马上 `D:\dsh\dsh-feishu` 是完整包（有 `src/` + `node_modules/`）
- alpha profile 起桥实测通过：所有插件正常加载，认知库指向已隔离的实例
- 模型走同一网关（`http://127.0.0.1:8788`）⇒ **计量正确**
- 网关是 `ThreadingHTTPServer` ⇒ **桥对话与自主回合可并发**
- 桥的 chat→session 绑定可持久化 ⇒ 可以绑定到 Alpha 的某个 Session

### 需要你决定的两点

**① 桥跑在哪里**

| 方案 | 说明 | 代价 |
|---|---|---|
| A. 桥在**本地**（现在的 dsh-feishu），但指向 Alpha 的认知库 | 改配置即可；飞书凭据不出本地 | 桥不是 alpha profile ⇒ **拿不到 alpha 的插件**（目标工具、认知工具、活动工具）⇒ Alpha 回答时会缺能力 |
| B. 桥在**小白马**的 alpha profile 下 | Alpha 身份完整（工具+认知+目标+活动） | 需要把飞书凭据放到小白马 |

**② 你的消息怎么进入 Alpha**

| 方案 | 说明 |
|---|---|
| A. 独立会话 | 你的消息开一个 Alpha 的会话；自主回合照旧（两个来源，同一个认知主体） |
| B. 作为**外部激活事件** | 你的消息写进 inbox，**并触发一次唤醒**（类似 `next_wake.json`，但立刻）；若 Alpha 正在活动，则排队到下一轮 |

我倾向 **B + 桥在小白马**：
- 你的消息成为 Alpha 的**外部激活事件**（不是任务派发）
- 排队语义 ⇒ **不打断**进行中的自主活动
- Alpha 醒来后自己决定怎么用（可能是讨论、可能是改变方向、也可能判定当前环境变了而改计划）
