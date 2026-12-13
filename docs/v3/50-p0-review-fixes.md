# P0 修复：消息可靠交付与凭据边界（2026-12-13 审阅后）

> 用户审阅独立核对源码后指出四个 P0 与一个核查项。
> 本轮只修这些，**不增加新的核心机制**。
> 观察期设计见 `49-r2-closing-and-observation-plan.md`。

## 一、P0-1：交付顺序（最严重）✅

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
{"events_pending_delivery": 1}        ← 启动前，只记录不消费
{"events_consumed": 1, "events_kept": 0, "round_ok": true}
```

## 二、P0-2：消费标识用秒级时间戳 ✅

**问题**：同一秒内的多条消息用 `at`（秒级）匹配 ⇒ 一起被标记消费，
其中一条可能根本没被模型看到。

**修法**：
- 事件新增**稳定 `id`**：优先用**飞书原始 message_id**，否则 uuid
- `at` 改成**微秒精度**
- 桥把 `msg.messageId` 传给 CLI（`--message-id`）

**测试**：`test_same_second_messages_are_distinguished`

## 三、P0-3：消费时重写整个 JSONL ✅

**问题**：`read_text → 改 → write_text` 重写整个文件；
桥恰好追加的消息被抹掉。

**修法**：
- 事件写入改成 **append + flush + fsync**
- 消费改成**临时文件 + 原子替换**，写回前**再读一次**，
  按 **id** 比对把期间新增的行补回来
  （⚠️ 按行文本比对会把刚消费的行当成"新行"补回 ⇒ **消费被撤销** —— 实测踩到）

**残余窗口**：读→写之间的极窄并发窗口。彻底消除需要 append-only + 墓碑文件
（消费记录单独存），属于更大的改动 ⇒ **观察期不做**。

**测试**：`test_consume_does_not_lose_concurrent_append`

## 四、P0-4：凭据隔离回退 ⚠️ 部分完成

### 用户指出的三个事实（已实测确认）

| 事实 | 后果 |
|---|---|
| `alpha_feishu.env` 的 ACL 含 `alpha-svc: Read` | Alpha 进程（也是 alpha-svc）**能读飞书应用凭据** ⇒ 可绕过 outbox 直接调飞书 API |
| 桥与 Alpha **同为 alpha-svc** | 两者之间没有身份隔离 |
| `allowedOpenIds: []` | **允许所有来源** |
| chat id 从第一条消息**学习** | 谁先发消息谁就成为对话对象 |

### 已完成：第 2、3 项 ✅

```
ALPHA_CHAT_ID           = oc_ac75432f2996b0a4458d4c9e25e5da31
ALPHA_ALLOWED_CHATS     = oc_ac75432f2996b0a4458d4c9e25e5da31
ALPHA_ALLOWED_OPEN_IDS  = ou_5c4c7da67224805332035e4cce35c3e9
```

- 白名单**为空即拒绝**（不再是"允许所有"）
- **不再学习 chat id** ⇒ 未配置 `ALPHA_CHAT_ID` 时桥**拒绝启动**
- 收发两端都校验 chat + openId ⇒ **只有你能跟 Alpha 对话**

### 未完成：第 1 项（独立运行身份）⚠️ 需你决定

新建了本地账户 `alphabridge`（专用：只做飞书传输），
但**无法让任务以它运行**：

```
schtasks /create /ru alphabridge → 拒绝访问
```

原因：它缺"**作为批处理作业登录**"（`SeBatchLogonRight`）权限，
而这台机器上 **`secedit` 被策略挡住**（`/export` 与 `/configure` 都失败），
所以无法授予该权限。

（`alpha-svc` 之所以能跑任务，是 R0 部署时用 `secpol.cfg` 授予的；
`D:\dsh\alpha\secpol.cfg` 里还留着那份配置，但 secedit 现在用不了。）

### 三个可选方案

| 方案 | 做法 | Alpha 能否读凭据 | 代价 |
|---|---|---|---|
| **A** | 授予 `alphabridge` 批处理登录权 | ❌ 不能 | 需要能跑 secedit（或手工改 `secpol.cfg` 后由有权限的人执行） |
| **B** | 桥以 **dorgu** 跑，凭据只给 dorgu | ❌ 不能（Alpha 是 alpha-svc） | 桥能读 Alpha 的工作空间 ⇒ 给它**只读**授权即可（它只写事件） |
| **C** | 保持同身份，靠 **ACL 去掉 alpha-svc** | ❌ 不能 | 桥与 Alpha 同为 alpha-svc ⇒ Alpha 仍能通过**进程环境**拿到凭据？⇒ 需确认 |

⇒ **B 最可行**：桥以 dorgu 跑（凭据只给 dorgu），桥对
`D:\dsh\alpha\` **只读**（它只需要追加事件文件 + 读 outbox）。
Alpha（alpha-svc）**读不到凭据** ⇒ 只能通过 outbox 说话。

⚠️ 但 B 有个副作用：桥以 dorgu 身份跑 ⇒ 它能读 Alpha 的**认知库**。
⇒ 那不是漏洞（dorgu 是管理员），但边界上要说清楚：
**保护的是"Alpha 不能绕过 outbox"，不是"dorgu 不能看 Alpha"。**

## 五、核查项：后台学习来源 ✅

### 核查结果（实测）

| 任务 | 身份 | 认知来源 |
|---|---|---|
| `R05ALPHA` | alpha-svc | `D:\dsh\alpha\cognition\learning.db` ✅ |
| `DSH-CI-BRIDGE`（通用 agent） | dorgu | `D:\dsh\ci\cognition\learning.db` ✅ |
| `DSH-LEARNING-TESTS` | dorgu | 仅测试 |

⇒ **两个 agent 的召回/反思/写入来源已分离** ✅

### 顺带发现并修复：账本服务还用旧目标库

`R05SVC` 的 `--goals-db` 指向 `D:\dsh\ci\data\goals.db`（旧库）
⇒ **Alpha 通过账本服务做的目标写入落在旧库**
⇒ **目标体系 B 实际未完全独立**（这是个真漏洞，不只是配置不一致）

⇒ 已改指 `D:\dsh\alpha\data\goals.db` 并重启验证。

## 六、Alpha 在本轮自己发现的两个新缺陷 ✅

### digest 永久滞留（严重）

**问题**：超每日上限（默认 3 条）的消息进 `digest` 状态，
而投递器只取 `pending/retry` ⇒ **10 条回复永久滞留**
（含恒科分析、12-11 判断、A500/科创50 等）——
你 12:57 之后一条都没收到。

**修法**：`pending()` 纳入 `digest`（语义是"不立刻发" ≠ "永远不发"）；
`mark_sent` 也能标记 digest。

⚠️ **旧测试 `test_digest_messages_not_sent_as_pending` 编码了这个 bug**
⇒ 改为正确语义 + 新增 `urgent` 旁路测试。

**实测**：10 条滞留消息已全部投递（14:37:42-47）。

### `message_id = "[object Object]"`

`sendText` 返回**对象** `{ messageId }`，桥直接传给 CLI。
⇒ 修正后新消息 `msg_id=om_x100b7ed7a10774a4c39d2e` ✓

## 七、变更清单

### cognitive-investor
```
ci/v3/activity.py          事件 id（message_id/uuid）+ 微秒时间戳 + 原子追加
                           consume：按 id 匹配、原子替换、补回并发新增行
ci/v3/activity_cli.py      --message-id
ci/v3/outbox.py            pending 纳入 digest；mark_sent 覆盖 digest
ci/v3/outbox_cli.py        （不变）
scripts/v3_wake_run.py     消费推迟到回合成功之后；失败保留消息
scripts/v3_isolate_goals.py 目标库独立（幂等脚本）
```

### dsh-feishu
```
alpha-bridge/alpha-bridge.mjs   传 message_id；显式白名单（不学习 chat id）；
                                修正 message_id 对象问题
```

### 新增测试
```
test_v3_delivery_order.py   5 个：稳定 id / message_id / 同秒可区分 /
                            并发不丢 / 消费幂等
test_v3_notify.py           digest 语义改正 + urgent 旁路
```

CI：495 → **501 passed**
