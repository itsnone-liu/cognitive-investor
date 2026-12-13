# Alpha 专用桥：技术方案（2026-12-13）

## 用户的决定（定案）

> 小白马只是一个飞书 bot，我还是想用他做 mingt 机器通用 agent 的消息通道，
> 原来的飞书桥所有功能不变。
> 然后我再申请一个飞书 id，给 alpha 用，直接在 mingt 机器上完成消息收发投递。
> 桥的问题，通用 agent 必须用，如果 alpha 不能复用同一个进程，
> 就再起一个简化版的专门给 alpha。

⇒ **两个飞书 app，两个桥进程，两个通道**：

| | 通用 agent 桥 | **Alpha 桥** |
|---|---|---|
| 飞书 app | app A（现有） | **app B（待申请）** |
| 位置 | 小白马 `D:\dsh\home`（**当前停了**，要恢复） | 小白马 `D:\dsh\alpha\home` |
| 跑的 DSH profile | `feishu` | `alpha`（独立认知库 + 独立目标库） |
| 消息语义 | **命令**（要做的事） | **激活事件**（外面变了，值得看一眼） |
| 功能 | **全部不变**（会话管理、命令、卡片、语音、识图…） | **只收发**（不建 agent） |
| 作用 | 通用任务 + **带外救援通道** | Alpha 的聊天入口 |

⇒ 两个 app ⇒ 两个 WebSocket 长连接 ⇒ **不打架** ✓
⇒ 救援通道完全不受 Alpha 改造影响 ✓

## 为什么"简化版"是对的

Alpha 的桥**不应该**有 agent 能力。理由：

| | 通用 agent 桥 | Alpha |
|---|---|---|
| 何时启动 | 用户发消息 ⇒ 立刻起回合 | **自己决定**何时思考 |
| 结束 | 答完就结束 | 可以持续很久、可以中途休眠 |
| 身份 | 每次 `/new` 都是新 agent | 一个 Agent，`run_id` 跨 Session 不变 |
| 工具 | 通用（bash/fs/planning） | 认知/目标/活动工具 |

如果 Alpha 的桥给它建 agent：
- 那个 agent **没有 Alpha 的 Run**（`run_id` 空）⇒ 激活作用域空
- 会**绕过 Alpha 的自主节奏**（你说一句话它就动）
- 是**另一个意识**（哪怕共用认知库）—— 正是要消除的

## 现成代码能复用多少（实测）

读了 `dsh-feishu` 的源码：

| 模块 | 依赖 ctx？ | Alpha 桥要不要 |
|---|---|---|
| `transport/lark.js`（WebSocket 收发） | **不依赖**（只要 config） | ✅ 复用 |
| `renderer.js`（渲染成飞书卡片） | **不依赖**（只要 transport+config+store） | ✅ 复用 |
| `store.js`（chat→session 绑定） | 不依赖 | ⚠️ 简化（Alpha 不需要会话绑定） |
| `SessionDriver`（建/恢复 agent） | **依赖 `agents`/`sessions`/`llm`…** | ❌ **不用** |
| `commands.js`（`/new` `/resume` `/cwd`…） | 依赖 driver | ❌ 不用 |
| `selfguard.js` / `vision-tool.js` | 依赖 ctx | ❌ 不用（Alpha 有自己的工具集） |

⇒ **可复用 90%**：只有 `SessionDriver` + `commands` 是"通用 agent 专属"。
⇒ Alpha 桥 = `transport` + 一个极简 `router`（收消息→写事件）+ `outbox` 投递循环。

## Alpha 桥的运行时

```
        你（飞书 app B 私聊）
              │
    ┌─────────┴─────────┐
    │                   │
  收：写事件          发：读 outbox
    │                   │
    ▼                   ▼
external_events.jsonl   outbox.db
    │                   │
    │                   ▼
    │            投递（Alpha 自己 enqueue 的）
    │                   │
    └────► Alpha ◄─────┘
          （活动循环，它自己决定什么时候看）
```

**关键：Alpha 桥完全不建 agent、不碰 DSH 会话、不注入目标。**
它只是**一对管道**，两端都指向 Alpha 自己的活动状态文件。

### 收（你 → Alpha）

```
消息文本 → activity_cli event --kind user_message --text "..." --source feishu
```
- 事件只有"外面有东西变了"，**没有**"该做什么"
- Alpha 在睡 ⇒ 事件唤醒它（你唯一能叫醒它的方式）
- Alpha 在活动 ⇒ 排队到下一轮（**不打断**）
- Alpha 可以用 `activity_events` 工具主动看

### 发（Alpha → 你）

```
Alpha → outbox.enqueue(kind, body, why_now) → Alpha 桥的投递循环 → 飞书 app B
```
- 复用现成 `ci/v3/outbox.py`（dedup 7 天、每日上限 3 条、urgent 例外）
- 复用现成 `ci/v3/notify.py` 的 `feishu_sender`
- **投递是桥的独立循环，不是 Alpha 的工具调用** ⇒ Alpha 暂停时不会偷偷外发
- `kind` 覆盖你的三类需求：`research`/`finding`（主动汇报）、
  `resource_request`（批复请求）、`report`（进展）

## Alpha 桥要不要做成 DSH 插件？

**不必。** 它不需要 DSH 的任何 agent 服务。

两个选择：

| | 做成 DSH 插件（cordis） | **做成独立 node 进程** |
|---|---|---|
| 复用 transport/renderer | ✅ | ✅（直接 import） |
| 依赖 DSH | 要（但只用到 `ctx.on('session/event')` 这种，可省） | **不依赖** |
| 抢长连接 | 同一个 app 只有一个 | app B ⇒ 独立无冲突 |
| 崩溃影响 | 整个 alpha profile | **只影响聊天通道**（Alpha 的自主活动不受影响） |
| 部署 | 挂在 alpha profile 里 | 独立计划任务 |

⇒ **我倾向独立 node 进程**：
- 通道挂了不影响 Alpha 的自主活动（隔离性最好）
- 不需要改 alpha profile（少动一处）
- 复用 `dsh-feishu` 的 transport/renderer（import 即可）

⚠️ 但它要访问 `D:\dsh\alpha\work\` 和 `D:\dsh\alpha\data\mailbox.db`
⇒ **用 alpha-svc 身份跑**（与 Alpha 同身份）⇒ 隔离一致。

## 实施清单

### 1. 你这边
- [ ] 申请**第二个飞书 app**（app B），拿到 app_id / app_secret
- [ ] 把 app B 加进同一个飞书群/私聊（或新建一个给 Alpha）

### 2. 小白马侧（我来做）
- [ ] `D:\dsh\alpha\bridge\`：Alpha 桥（独立 node 进程，alpha-svc 身份）
- [ ] `D:\dsh\alpha\bridge\config.json`：`appId`/`appSecret`（app B）、`chatId`（登记白名单）
- [ ] 计划任务 `R05ALPHABRIDGE`：开机自启
- [ ] 恢复**通用桥**：`D:\dsh\home` 的 feishu profile（app A）⇒ 救援通道回来
- [ ] 两个桥的 app 凭据分离验证（长连接不互踢）

### 3. 顺带
- [ ] 小白马桥 config.json 里的**明文百炼 API key** 改成环境变量引用
      （`vision.engines[].apiKey` = `sk-5010…` 明文）

## 还没解决的一个点

**通用桥恢复后，它跑的是 `D:\dsh\home` 的 feishu profile ⇒ 用共享的
`D:\dsh\learning\learning.db` 和 `D:\dsh\ci\data\goals.db`。**

按你的划分："通用任务 agent 是不设目标库的，也不用体系 B" ⇒
通用桥**不该有** goal-inject / goal-tools / a1-recall 这些 CI 插件。

⇒ 恢复通用桥时，**把那些 CI 插件从它的 profile 里摘掉**，
让它变成真正的"通用任务 agent"（不碰目标体系、不碰 Alpha 的认知库）。
⇒ 这样两个 agent 的边界才彻底清楚。

（这条我会在恢复通用桥时一并处理。）
