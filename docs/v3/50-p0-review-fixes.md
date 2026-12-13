# P0 修复：消息可靠交付与凭据边界（2026-12-13 审阅后）

> 用户审阅独立核对源码后指出四个 P0 与一个核查项。本轮只修这些，
> **不增加新的核心机制**。

## 一、P0-1：交付顺序（最严重）

### 问题

```
v3_wake_run.py   在启动模型之前把事件标记为已消费   （第 405 行）
goal-inject.js  只注入尚未消费的事件
```

⇒ **Runtime 认为消息已交付，但模型可能根本没看到正文。**

### 修法：接续 → 入上下文 → 确认 → 消费

| 阶段 | 谁做 | 时机 |
|---|---|---|
| 接续 | Runtime | 唤醒决策通过 |
| 入上下文 | goal-inject（`agent/pre-step`） | **模型调用之前** |
| 确认 | Runtime | **回合 rc=0 之后** |
| 消费 | Runtime | 确认之后 |

⇒ 消费**推迟到回合成功后**；回合失败 ⇒ **消息保留**，下一轮还在。

### 实测

```
{"events_pending_delivery": 1}      ← 启动前，只记录不消费
... 回合 ...
{"events_consumed": 1, "round_ok": true}
```

## 二、P0-2：消费标识用秒级时间戳

**问题**：同一秒内的多条消息用 `at`（秒级）做标识 ⇒ 一起被标记消费，
其中一条可能根本没被模型看到。

**修法**：
- 事件新增**稳定 `id`**：优先用**飞书原始 message_id**，否则 uuid
- `at` 改成**微秒精度**
- 桥把 `msg.messageId` 传给 CLI（`--message-id`）

**测试**：`test_same_second_messages_are_distinguished`

## 三、P0-3：消费时重写整个 JSONL

**问题**：`read_text → 改 → write_text` **重写整个文件**；
若此刻飞书桥恰好追加了一条新消息 ⇒ **那条消息被抹掉**。

**修法**：
- 事件写入改成 **append + flush + fsync**（不重写）
- 消费改成**写临时文件 + 原子替换**，且写回前**再读一次**，
  把期间新增的行**按 id 比对**后补回来
  （⚠️ 按行文本比对会被当成"新行"补回去 ⇒ **消费被撤销** —— 实测踩到）

**残余窗口**：读→写之间的极窄并发窗口。彻底消除需要 append-only + 墓碑文件
（消费记录单独存），属于更大的改动 ⇒ **观察期不做**。

**测试**：`test_consume_does_not_lose_concurrent_append`

## 四、P0-4：凭据隔离回退

**问题**（用户指出，已实测确认）：

| 事实 | 后果 |
|---|---|
| `alpha_feishu.env` 的 ACL 含 `alpha-svc: Read` | Alpha 进程（也是 alpha-svc）**能读飞书应用凭据** ⇒ 可绕过 outbox 直接调飞书 API |
| 桥与 Alpha **同为 alpha-svc** | 两者之间没有身份隔离 |
| `allowedOpenIds: []` | **允许所有来源** |
| chat id 从第一条消息**学习** | 谁先发消息谁就成为对话对象 |

### 修法（三项，按用户建议）

1. **飞书桥使用独立受保护的运行身份**
   - 新建本地账户 `alphabridge`
   - 桥的任务改用它
   - `alpha_feishu.env` 的 ACL 去掉 `alpha-svc`，只留 `alphabridge`(Read) + dorgu/Admins/SYSTEM
   - ⇒ **Alpha 读不到飞书凭据**，只能通过 outbox 说话

   ⚠️ **本机限制**：`secedit` 在这台机器上被策略挡住（`/export` 与 `/configure`
   都失败），所以无法给新账户加"作为批处理作业登录"权限
   ⇒ 任务无法以 `alphabridge` 运行。
   ⇒ **待你决定**：是否用别的方式授予该权限，或接受"桥与 Alpha 同身份"
   但**靠 ACL 让 Alpha 读不到凭据**（见下面 §4.1 的折中）。

2. **明确绑定授权用户及聊天对象**
   - `ALLOWED_OPEN_IDS`：**只接受你的 open_id**（不是空 = 全允许）
   - `ALLOWED_CHATS`：**显式列出**允许的 chat
   - **不再从第一条消息学习 chat id** —— 改为从**配置**读
     （"学习"是调试期的做法；正式入口必须是显式授权）

3. **Alpha 只拥有消息队列接口**
   - Alpha 侧没有飞书凭据 ⇒ 只能 `outbox.enqueue` ⇒ 由桥投递

### §4.1 折中方案（如果第 1 项因系统限制做不了）

**即使桥与 Alpha 同为 alpha-svc**，也能保住边界：

- `alpha_feishu.env` 的 ACL **去掉 alpha-svc** ⇒ **Alpha 读不到凭据**
- 桥改成**不直接读文件**，而是：
  - 凭据由 **R05GW 那样的独立服务**持有？⇒ 又是长连接争抢
  - 或者：桥以 **dorgu** 身份跑（凭据在 dorgu 手里）⇒
    但那样桥能读 Alpha 的工作空间（写权限）⇒ 换成**只读**授权

⇒ 最简可行：**桥以 dorgu 跑 + 凭据只给 dorgu + 桥对 Alpha 工作空间只读**
⇒ Alpha 读不到凭据（它是 alpha-svc）✓
⇒ 桥不能改 Alpha 的状态（只读）✓
⇒ 但桥与通用 agent 同身份（dorgu）—— 那本来就一样，可接受

## 五、核查项：后台学习来源

**核查结果**（实测）：

| 任务 | 身份 | 学习来源 |
|---|---|---|
| `R05ALPHA` | alpha-svc | `DSH_LEARNING_DB=D:\dsh\alpha\cognition\learning.db` ✓ |
| `DSH-CI-BRIDGE`（通用 agent） | dorgu | `DSH_LEARNING_DB=D:\dsh\ci\cognition\learning.db` ✓ |
| `DSH-LEARNING-TESTS` | dorgu | 仅测试 |

⇒ **两个 agent 的召回/反思/写入来源已分离** ✓
⇒ 但发现**一个遗漏**：`R05SVC`（账本服务）仍用
`--goals-db D:\dsh\ci\data\goals.db`（**旧库**）
⇒ **Alpha 通过账本服务做的目标写入落在旧库** ⇒ 目标体系 B 实际未完全独立

**已修**：账本服务改指 `D:\dsh\alpha\data\goals.db`。

## 六、变更清单

### cognitive-investor
```
ci/v3/activity.py        事件 id（message_id/uuid）+ 微秒时间戳 + 原子追加
                         consume：按 id 匹配、原子替换、补回并发新增行
ci/v3/activity_cli.py    --message-id
scripts/v3_wake_run.py   消费推迟到回合成功之后；失败保留消息
scripts/v3_isolate_goals.py  目标库独立（幂等脚本）
```

### dsh-feishu
```
alpha-bridge/alpha-bridge.mjs   传 message_id；显式白名单（不再学习 chat id）
plugins/goal-inject.js          （不变）
```

### 新增测试
```
test_v3_delivery_order.py   5 个：稳定 id / message_id / 同秒可区分 /
                            并发不丢 / 消费幂等
```

CI：495 → **500 passed**
