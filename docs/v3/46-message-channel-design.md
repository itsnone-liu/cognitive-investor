# Alpha 的消息通道设计（2026-12-13）

> 用户的要求：
> > 通用任务 agent 和目标 agent 用不同的 dsh 实例是符合逻辑的。
> > 与通用 agent 不同，桥的作用是管理会话传递相关命令，
> > 而目标 agent 是自己管理会话自己运行，
> > 消息通道相当于一个聊天入口而已。
> > 这个聊天一方面了解 agent 动态，批复相关要求，提供思考建议。

## 一、两种 agent 的分工（决定架构）

| | **通用任务 agent** | **目标 agent（Alpha）** |
|---|---|---|
| 跑在 | `D:\dsh\home\profiles\{ci,feishu,headless,...}` | `D:\dsh\alpha\home\profiles\alpha` |
| 身份 | dorgu（人） | **alpha-svc**（独立身份） |
| 认知库 | `D:\dsh\learning\learning.db`（通用） | **`D:\dsh\alpha\cognition\learning.db`**（A₁） |
| 目标库 | **不设** | **`D:\dsh\alpha\data\goals.db`**（B₁） |
| 活动状态 | 无 | `D:\dsh\alpha\work\{run,next_wake,checkpoint,external_events}` |
| 谁决定何时思考 | **用户发消息** | **Alpha 自己**（`next_wake.json`） |
| 桥的角色 | **会话管理 + 命令传递** | **聊天入口**（只进出消息） |
| 消息语义 | **命令**（要做的事） | **激活事件**（外面变了，值得看一眼） |

⇒ **两者不能共用一个桥实例**，因为桥的语义不同：
   通用 agent 的桥"管理会话、传递命令"；
   目标 agent 的桥"只是个聊天入口"。

## 二、为什么不复用桥的现有 agent 机制

桥现在做的：收到消息 ⇒ 找/建一个 **live agent** ⇒ `submit` ⇒ 渲染回答。

这在通用 agent 上是对的（请求-响应）。
但对 Alpha 是错的：

| | 桥的 agent | Alpha |
|---|---|---|
| 何时启动 | 用户发消息 ⇒ 立刻起回合 | **自己决定**何时思考 |
| 结束 | 答完就结束 | 可以持续很久、可以中途休眠 |
| 身份 | 每次 `/new` 都是新 agent | 一个 Agent，`run_id` 跨 Session 不变 |
| 工具 | 通用（bash/fs/planning） | 认知/目标/活动工具 |

如果让桥给 Alpha 开 agent：
- 那个 agent **没有 Alpha 的 Run**（run_id 是空的）⇒ 激活作用域空
- 它会**绕过 Alpha 的自主节奏**（你说一句话它就动）
- 它是**另一个意识**（哪怕共用认知库）—— 正是我们要消除的

⇒ **Alpha 的桥不创建 agent。** 它只做两件事：收（写事件）、发（读 outbox）。

## 三、通道设计

```
        你（飞书私聊）
              │
   ┌──────────┴──────────┐
   │                     │
  收：写事件            发：读 outbox
   │                     │
   ▼                     ▼
external_events.jsonl   outbox（Alpha 自己 enqueue）
   │                     │
   │                     ▼
   │              投递器（独立进程，独立凭据）
   │                     │
   └─────► Alpha ◄───────┘
            │
     活动循环（它自己决定什么时候看事件）
```

### 收（你 → Alpha）

- 你的消息 → `external_events.jsonl`（**只有"外面有东西变了"**）
- **不是**"该做什么" ⇒ Alpha 可以采纳、可以忽略、可以判定环境变了而改方向
- 若 Alpha 正在活动 ⇒ 排队到下一轮（**不打断**）
- 若 Alpha 在睡 ⇒ 事件让它醒来（这是你唯一能叫醒它的方式）

### 发（Alpha → 你）

- Alpha 用 `outbox.enqueue(kind=..., body=..., why_now=...)`
- **投递是独立进程的事** ⇒ Alpha 暂停时不会有消息偷偷外发
- 现有 `kind` 已覆盖你的三类需求：

| kind | 对应你的诉求 |
|---|---|
| `research` / `finding` | 主动汇报有价值的研究发现 |
| `resource_request` | 需要资源/权限/信息时主动提出请求 |
| `report` | 进展同步 |

- `dedup_key` 7 天去重 + 每日上限 3 条（urgent 例外）⇒ 不会刷屏

## 四、桥要不要改？

### 现状的问题

桥现在的收消息路径是 `#agentFor(chatId) → driver.submit`，
对 Alpha 是错的（会创建另一个 agent）。

### 改造方案：**按 chat 分流**

桥加一个配置：`alphaChats: [chatId…]`。
命中这些 chat 的消息，**不走 agent 路径**，而是：

```
text → activity_cli event --kind user_message --text "..." --source feishu
```

投递方向：桥发消息前先查 outbox（`activity_cli` 加一个 `outbox pending`），
有 pending 就发出去。**或者**更干净：**投递器独立跑**（用现成的 `notify.py`），
桥完全不参与发送。

⚠️ **投递器独立更符合原设计**：
`outbox.py` 的设计前提就是"发送是独立进程的事"。

### 所以桥只需要改**一处**

```
收：命中 alphaChats ⇒ 写事件（不建 agent）
发：不做（交给独立投递器）
```

改完之后，**Alpha 对话通道和通用桥共用同一个飞书 bot，但走不同 chat**。

## 五、救援通道必须保持确定性（不能混）

记忆里的经验：
> 飞书桥就是带外恢复通道 —— 把精确到行级的修复指令发给那台机器上的 bot，
> 由它本机执行。

⚠️ **如果救援也走"激活事件"语义，就废了**：
救援指令要的是**确定性执行**，而 Alpha 可能判定"当前环境变了，先自己看看"。

⇒ **救援通道保持现状**（本地桥 → 小白马的 DSH profile，确定性执行）。
⇒ **Alpha 对话是新通道**（激活事件语义）。
⇒ 一个 bot、两个 chat：
  - 专用群/私聊 = 救援通道（现状，不动）
  - 另一个私聊 = Alpha 对话（新语义）

## 六、凭据放在哪

| 组件 | 在哪 | 需要什么凭据 |
|---|---|---|
| 桥（收） | **本地** | 飞书 app 凭据（已有） |
| 桥 → 小白马写事件 | SSH（dorgu） | SSH 密钥（已有） |
| 投递器（发） | **小白马** | 飞书 app 凭据（**要新放**） |

⚠️ 桥以 dorgu 身份 SSH 到小白马写 `D:\dsh\alpha\work\external_events.jsonl`
⇒ **需要确认 alpha-svc 的 ACL 允许 dorgu 写**（R0 隔离时 alpha-svc 是受限身份，
   dorgu 是管理员，通常可以，但要实测）。

## 七、待你确认的三点

1. **桥改造 vs 独立进程**：我倾向"桥只改收的一处 + 投递器独立"，
   但也可以做成"完全独立的 Alpha 通道进程"（不动桥的代码）。
2. **投递器凭据**：飞书 app 凭据放小白马（`D:\dsh\env\feishu.env`，ACL 限 dorgu/Admins）？
3. **ACL**：dorgu 能否写 `D:\dsh\alpha\work\`？（要实测）

## 八、附带结论

**目标库已独立**（与认知库对称）：

    认知 A₁ = D:\dsh\alpha\cognition\learning.db   （foreign=0）
    目标 B₁ = D:\dsh\alpha\data\goals.db            （11 目标/53 事件/5 任务）

通用 DSH 实例（ci / agy / feishu / headless / pilot-*）**不设目标库**，
它们本来就没有目标体系 —— 旧库原样保留即可。
