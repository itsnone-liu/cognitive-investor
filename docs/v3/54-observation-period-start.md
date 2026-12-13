# 观察期正式开始（2026-12-13）

> 用户 2026-12-13：**OK，正式进入观察期**

## 观察期定义

| 项 | 值 |
|---|---|
| **起算** | **2026-12-13 17:13**（检查器改 1 分钟间隔的时刻） |
| **首个真实自主样本** | 2026-12-14 16:30（Alpha 自己排的周一收盘四层卡复核） |
| **长度** | 14 天（至 2026-12-27） |
| **性质** | 自然观察，**不是验收** |
| **冻结** | A（认知体系）、B（目标体系）、会话管理的**设计** |

## 冻结期间允许的动作

| 类别 | 允许？ |
|---|---|
| 修**运行故障**（进程被杀、锁没回收、编码崩、路径错、额度误耗、消息链路断） | ✅ |
| 修**调度机制**（唤醒太慢/太频繁、检查器阻塞） | ✅（先记录，别急着改） |
| 改 **A / B / 会话管理的设计** | ❌ |
| 给 Alpha 发新的行为要求 | ❌ |
| 把观察结果变成奖励/指标 | ❌ |
| 干预 Alpha 的认知选择 | ❌ |
| 开发"观察 Agent" | ❌ |

## 观察者的位置

```
观察侧（只读）                      Alpha 侧（读写自己的空间）
──────────────────────────         ──────────────────────────
R05OBS  每天 08:40 生成汇总   ←──   Session / 认知库 / 目标库 / 账本
scripts/v3_daily_summary.py         活动状态 / 交接 / 唤醒意图

⚠️ 不写任何 Alpha 状态
⚠️ 不调用模型评价行为
⚠️ 结果不回灌给 Alpha
```

**唯一的例外**：Alpha **主动问**观察结果时，人工判断后再决定是否回答
（它目前没有读观察目录的工具）。

## 每日产出

`D:\dsh\alpha\observe\YYYYMMDD.md`，六个维度 + 触发源：

| 维度 | 记录内容 |
|---|---|
| 认知 | 新认知、修订、证伪及实际使用 |
| 目标 | 创建、激活、修订、完成、放弃 |
| 活动 | 唤醒原因、活动时长、自主休眠安排、**触发源（自主/受影响）** |
| 会话 | 主动切换、交接、上下文消耗 |
| 能力 | 自主开发和复用的工具 |
| 效率 | Token 消耗、研究成果、重复工作 |

**只记事实，不评分。**

## 巡检节奏

| 频率 | 动作 | 耗时 |
|---|---|---|
| 每天 | 看一份汇总；**只记异常** | 5 min |
| 每 3 天 | 看四份汇总，找**信号** | 20 min |
| 第 7 天 | 中期回顾：四个研究重点各有什么证据 | 60 min |
| 第 14 天 | 结案报告 | 120 min |

**不设每日硬指标。** 某天 Alpha 没做事（休市、数据没到、它判定当前无研究价值）**不是异常**。

## 四个研究重点（观察点 + 反向信号，不设达标线）

见 `49-r2-closing-and-observation-plan.md` §3。要点：

| 重点 | 正向证据 | 反向信号 |
|---|---|---|
| **3.1 目标的局部固化** | 新目标出现在**非影子账本**领域 | 连续 N 天无新方向，且理由都指向"等数据" |
| **3.2 认知的真正演化** | 出现跨领域连接、**可被自己证伪**的解释框架 | 认知数量增长但 `kind` 分布不变 |
| **3.3 能力的自主发展** | 工具**被复用**、出现**抽象/合并** | 工具只增不减、互不引用 |
| **3.4 活动的自主优化** | 唤醒间隔分布**随时间变化**、交接长度收敛、出现成本意识 | 间隔恒定、交接单调增长 |

**贯穿判据**：Alpha 的活动应当"看起来像它自己想做的" ——
具体看**活动内容与触发源是否有偏差**（它把输入当信息，不是任务）。

## 已有样本

`53-observation-sample-2026-12-13.md` —— 四层框架从"解释层"升级为"可评分机制"。
这是目前最有代表性的一个：同时展示了**接受纠正**、**落成机制**、**不越权**。

## 运行配置（当前）

| 任务 | 身份 | 频率 | 作用 |
|---|---|---|---|
| `R05ALPHA` | alpha-svc | 按 Alpha 的意图 | 跑认知活动 |
| `R05CHECK` | alpha-svc | **每 1 分钟** | 只读检查活动意图（不调模型） |
| `R05ALPHABRIDGE` | dorgu | 常驻 | Alpha 聊天通道（app B） |
| `R05GW` | dorgu | 常驻 | 模型网关（唯一计量权威） |
| `R05SVC` | dorgu | 常驻 | 账本服务（命名管道） |
| `R05OBS` | alpha-svc | 每天 08:40 | 只读行为汇总 |
| `DSH-CI-BRIDGE` | dorgu | 常驻 | 通用 agent 桥（app A，救援通道） |

### 身份边界

```
Alpha  A₁=D:\dsh\alpha\cognition\learning.db
       B₁=D:\dsh\alpha\data\goals.db
       M₁=D:\dsh\alpha\data\mailbox.db

通用    A₂=D:\dsh\ci\cognition\learning.db
agent   无 B、无 M
```

**Alpha 读不到飞书凭据** ⇒ 只能通过 outbox 说话。

### 关键路径

```
Alpha 工作空间  D:\dsh\alpha\work\
  ├── run.json               当前 Run 身份 + Session
  ├── next_wake.json         下次唤醒意图（Alpha 自己排的）
  ├── checkpoint.md          交接（未完成工作/未解决问题/已排除路径）
  ├── external_events.jsonl  外部激活事件（你的消息）
  ├── activity_log.jsonl     每次活动一行（含触发源）
  └── research/  data/  *.py   它自己的研究材料与工具
```

## 常用命令

```powershell
# 桥链路验收（6 项判据）
python D:\dsh\ci\cognitive-investor\scripts\v3_check_bridge.py

# 响应时间构成（唤醒等待 / 回合耗时 / 投递延迟）
python D:\dsh\ci\cognitive-investor\scripts\v3_time_breakdown.py

# 今日汇总
python D:\dsh\ci\cognitive-investor\scripts\v3_daily_summary.py `
    --day 2026-12-13 --work-dir D:\dsh\alpha\work --dsh-home D:\dsh\alpha\home
```

## 恢复预案

| 症状 | 检查 |
|---|---|
| 你发消息，Alpha 没反应 | `v3_check_bridge.py`（看 [5] 被拒数、[6] rejected.jsonl） |
| Alpha 没在它安排的时间醒 | `next_wake.json` 存在？检查器 `LastTaskResult`？ |
| Alpha 反复起同一件事 | `activity_log.jsonl` 里 `trigger` 是什么？ |
| 隔离被破 | `python D:\dsh\ci\cognitive-investor\scripts\r0_5_acl_harden.py` |

⚠️ 改了桥配置后的**必做流程**（`52-bridge-deployment-lessons.md`）：
WMI 杀 node 进程 → 确认只有一个且 `CreationDate` 是刚刚 → 自己发一条 → 确认 `rejected.jsonl` 不存在。

## 额度

`v3.yaml` 的 `budget.pools`：default **99,000,000** / trade 1,000,000（**用户授权的额度**）。
⚠️ 2026-12-12 曾为验收临时提到 199M，**已恢复 99M**。观察期不得再改。
