# 小白马上的桥：现状核实（2026-12-13 修正）

## 更正

之前说"小白马上的桥停了"是**错的** —— 我找的是 `feishu` profile，
但实际跑的桥在 **`ci` profile** 下。

## 实测

| | 位置 | profile | 飞书 app | 状态 |
|---|---|---|---|---|
| 本地桥 | 本机 `~/.dsh/feishu` | `feishu` | `cli_aa0f9fa0…` | **在跑**（当前对话） |
| **小白马通用桥** | `D:\dsh` | **`ci`** | `cli_aaa9c8ed…` | **在跑**（pid 36940） |
| Alpha 桥 | `D:\dsh\alpha` | `alpha` | **app B（待申请）** | 不存在 |

小白马通用桥的启动：
- 计划任务 `DSH-CI-BRIDGE`（dorgu，Running）⇒ `D:\dsh\start-ci-bridge.ps1`
- 独立的 `DSH_FEISHU_DATA_DIR = D:\dsh\ci\feishu`（不碰别的 profile 的数据）
- ⚠️ 但 `DSH_LEARNING_DB = D:\dsh\learning\learning.db` ⇒ **仍共享通用认知库**

⇒ **两个飞书 app 已经天然分离** ⇒ 两个长连接不打架 ✓
⇒ **救援通道是活的**（小白马桥在线）✓

## 但有一个边界问题

小白马通用桥的 profile（`D:\dsh\home\profiles\ci`）**没有** goal-tools /
goal-inject / budget-gate ⇒ 它不写目标体系 ✓（符合你的划分）。

但它有 `a1-recall`，而 a1-recall **会写认知**（note.mjs / reflect.mjs）
⇒ 通用 agent 的认知写进**共享** `D:\dsh\learning\learning.db`。

按你的划分："通用任务 agent 是不设目标库的，也不用体系 B" ——
这说的是**目标体系**。**认知**呢？

两种可能：
- **认知也是每个 agent 独立的** ⇒ 通用桥该有自己的库
  （`D:\dsh\ci\cognition\learning.db`），与 Alpha 的 A₁ 并列
- **认知可以共用**（通用 agent 的经验对通用 agent 有用）⇒ 保持现状

⇒ **这一点需要你确认。** 它决定了要不要再搬一次库。

## 明文密钥（顺带发现）

`D:\dsh\home\feishu\config.json` 里有明文百炼 key：
    vision.engines[1].apiKey = "sk-5010…"（qwen3-vl-plus）
⇒ 按上次凭据处理原则（"检查任务定义、脚本、日志及 Git 历史"），
   应改成环境变量引用。

## Alpha 桥的定位（定案）

用户 2026-12-13：
> 小白马只是一个飞书 bot，我还是想用他做 mingt 机器通用 agent 的消息通道，
> 原来的飞书桥所有功能不变。然后我再申请一个飞书 id，给 alpha 用，
> 直接在 mingt 机器上完成消息收发投递。
> 通用 agent 必须用，如果 alpha 不能复用同一个进程，
> 就再起一个简化版的专门给 alpha。

⇒ **Alpha 桥 = 独立简化版**，用 app B，跑在 `D:\dsh\alpha`，
   **只收发、不建 agent**。

### 为什么不能复用同一进程

桥的插件依赖全是 agent 服务：
    inject = ['agents','sessions','agentDefaultModel','userQuestions',
              'approval','permissionPresets','llm','agentPresets','tools']
且 Alpha 桥若建 agent ⇒ 那个 agent 没有 Alpha 的 Run（run_id 空）、
会绕过 Alpha 的自主节奏、且是**另一个意识**。

⇒ 简化版是对的。**好消息：可复用 90%**——
   `transport/lark.js`（WebSocket 收发）和 `renderer.js`（渲染卡片）
   **都不依赖 ctx**，只有 `SessionDriver` + `commands` 是通用 agent 专属。

⇒ Alpha 桥 = transport + 极简 router（收→写事件）+ outbox 投递循环。
   独立 node 进程，alpha-svc 身份。
   ⇒ 通道挂了**不影响** Alpha 的自主活动（隔离性最好）。

### Alpha 自己的资产（三库齐了）

    认知 A₁ = D:\dsh\alpha\cognition\learning.db   （foreign=0）
    目标 B₁ = D:\dsh\alpha\data\goals.db            （11 目标/53 事件/5 任务）
    消息 M₁ = D:\dsh\alpha\data\mailbox.db         （outbox/inbox，刚建）
