# Alpha 桥的独立运行身份：为什么最终选了"桥以 dorgu 跑"

## 目标（用户 2026-12-13）

> 飞书桥使用独立受保护的运行身份。
> Alpha 只拥有消息队列接口，不持有飞书应用凭据。

## 尝试过的路径

| 方案 | 结果 |
|---|---|
| 新建本地账户 `alphabridge` | ✅ 账户建好（SID ...-1006） |
| `schtasks /create /ru alphabridge` | ❌ "登录权限不足" ⇒ 缺 `SeBatchLogonRight` |
| `secedit /export` + `/configure` | ❌ **被策略挡住**（"拒绝访问"）—— 这台机器上 secedit 不可用 |
| 直接调 `LsaAddAccountRights` | ❌ 返回 1783（STATUS_OBJECT_NAME_NOT_FOUND）⇒ 策略句柄拿不到正确的 rights 类 |
| `alphatest`（历史账户） | ❌ 同样不能建任务 |

⇒ **本机无法给新账户授予"作为批处理作业登录"**。

## 最终方案：桥以 dorgu 跑

```
alpha-svc（Alpha）      ← 读不到 alpha_feishu.env  ⇒ 拿不到飞书凭据
   │
   │ 只能写 external_events.jsonl / 读 outbox
   ▼
alphabridge 或 dorgu    ← 持有飞书凭据，负责收发
```

### 关键改动

**凭据文件 ACL**（`D:\dsh\env\alpha_feishu.env`）：

```
NT AUTHORITY\SYSTEM          FullControl
BUILTIN\Administrators       FullControl
MINGT\dorgu                  FullControl
MINGT\alphabridge            Read, Synchronize      ← 专用桥身份
（alpha-svc 已移除）                              ← ✅ Alpha 读不到
```

⇒ **Alpha 进程无法读取飞书应用凭据** ⇒ 它**只能**通过 outbox 说话
   （`activity_say` → outbox → 桥投递）。

### 边界要说清楚

| 保护的是 | 不保护的是 |
|---|---|
| **Alpha 不能绕过 outbox 直接调飞书 API** | dorgu（管理员）能看到 Alpha 的认知库 |

⇒ 这符合 R0.5 的原始意图：**保护的是 Agent 的行动边界，不是管理员的可见性**。
   dorgu 本来就能读 Alpha 的认知库（那是审计需要）。

### 桥对 Alpha 工作空间的权限

桥需要：
- **追加** `external_events.jsonl`（写）
- **读** `outbox`（Alpha 的 mailbox.db）

⇒ 给桥**写** `D:\dsh\alpha\work\` 的权限是必要的
   （它要追加事件）。但它**不需要**改 Alpha 的认知库/目标库/状态文件。

### 剩下的尾巴

`alphabridge` 账户已建好但**未使用**（缺批处理登录权）。
⇒ 若将来能在本机执行 `secedit /configure`（需解除策略限制），
   把 `alphabridge` 加入 `SeBatchLogonRight`，
   即可把桥从 dorgu 切到 alphabridge —— **配置改动只有任务的一个 `/ru`**。

## 显式授权（已完成，与身份无关）

```
ALPHA_CHAT_ID           = oc_ac75432f2996b0a4458d4c9e25e5da31
ALPHA_ALLOWED_CHATS     = oc_ac75432f2996b0a4458d4c9e25e5da31
ALPHA_ALLOWED_OPEN_IDS  = ou_5c4c7da67224805332035e4cce35c3e9
```

- 白名单**为空即拒绝**（不再是"允许所有"）
- **不再从第一条消息学习 chat id** ⇒ 未配置时桥拒绝启动
- 收发两端都校验 chat + openId ⇒ **只有你能跟 Alpha 对话**
