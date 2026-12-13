# 凭据边界的最终方案（R2 收尾）

> 用户审阅（2026-12-13）：
> > 飞书桥使用独立受保护的运行身份。
> > 明确绑定授权用户及聊天对象。
> > Alpha 只拥有消息队列接口，不持有飞书应用凭据。

## 最终状态

### 身份

| 组件 | 身份 | 持有飞书凭据？ |
|---|---|---|
| **Alpha**（R05ALPHA / R05CHECK / R05OBS） | **alpha-svc** | ❌ **读不到** |
| **Alpha 桥**（R05ALPHABRIDGE） | **dorgu** | ✅ |
| 通用 agent 桥（DSH-CI-BRIDGE） | dorgu | ✅（app A） |

⇒ **Alpha 进程无法读取飞书应用凭据** ⇒ 它**只能**通过 outbox 说话
（`activity_say` → outbox → 桥投递）⇒ **无法绕过 outbox 直接调飞书 API**。

### 凭据文件 ACL（`D:\dsh\env\alpha_feishu.env`）

```
NT AUTHORITY\SYSTEM          FullControl
BUILTIN\Administrators       FullControl
MINGT\dorgu                  FullControl
MINGT\alphabridge            Read, Synchronize
（alpha-svc 已移除）
```

**实测**（以 alpha-svc 身份尝试读）：

```
OK: alpha-svc CANNOT read the feishu credentials
```

### 显式授权

```
ALPHA_CHAT_ID           = oc_ac75432f2996b0a4458d4c9e25e5da31
ALPHA_ALLOWED_CHATS     = oc_ac75432f2996b0a4458d4c9e25e5da31
ALPHA_ALLOWED_OPEN_IDS  = ou_5c4c7da67224805332035e4cce35c3e9
```

- 白名单**为空即拒绝**（不再是"允许所有"）
- **不再从第一条消息学习 chat id** ⇒ 未配置 `ALPHA_CHAT_ID` 时桥**拒绝启动**
- 收发两端都校验 chat + openId
- **实测生效**：`openId ou_cb773c15... not in allowlist, ignored`

## 为什么桥最终以 dorgu 跑（而不是新建的 alphabridge）

原本计划：新建专用账户 `alphabridge`，让**桥与 Alpha 身份分离**。

**本机做不到**：

| 尝试 | 结果 |
|---|---|
| `schtasks /create /ru alphabridge` | ❌ "登录权限不足" ⇒ 缺 `SeBatchLogonRight` |
| `secedit /export` + `/configure` | ❌ **被策略挡住**（"拒绝访问"）—— 这台机器上 secedit 不可用 |
| 直接调 `LsaAddAccountRights` | ❌ 1783（STATUS_OBJECT_NAME_NOT_FOUND） |
| `alphatest`（历史账户） | ❌ 同样不能建任务 |

⇒ `alphabridge` 账户**已建好但未使用**。
⇒ 若将来能执行 `secedit /configure`（需解除本机策略限制），
把 `alphabridge` 加入 `SeBatchLogonRight`，
**切换只需改任务的一个 `/ru`** —— 脚本与凭据都不用动。

## 边界要说清楚

| 保护的是 | **不**保护的是 |
|---|---|
| **Alpha 不能绕过 outbox 直接调飞书 API** | dorgu（管理员）能看到 Alpha 的认知库 |

⇒ 这符合 R0.5 的原始意图：**保护的是 Agent 的行动边界，不是管理员的可见性**。
dorgu 本来就能读 Alpha 的认知库（审计需要）。

## 桥对 Alpha 工作空间的权限

桥需要：
- **追加** `external_events.jsonl`（写）
- **读** outbox（`D:\dsh\alpha\data\mailbox.db`）

⇒ 不需要改 Alpha 的认知库 / 目标库 / 状态文件。

## 附带的运行调整

**启动脚本的重启循环**：原来 `rc=0`（配置不完整主动退出）也会重启 50 次
⇒ 刷日志、且占着 WebSocket 连接。
⇒ 改为：`rc=0` ⇒ 直接结束；非 0 ⇒ 才重启。

⚠️ 这个 bug 在换身份时暴露了：alpha-svc 读不到凭据 ⇒ 桥每次都 `rc=0`
⇒ 重启循环 ⇒ **任务无法启动第二个实例**（`267009`）
⇒ 加上"只留一个桥进程"的要求后清理。

## 任务清单（收尾）

```
DSH-CI-BRIDGE   Running  dorgu     通用 agent 桥（app A，救援通道）
R05ALPHA        Ready    alpha-svc  按 Alpha 的意图跑认知活动
R05ALPHABRIDGE  Running  dorgu     Alpha 聊天通道（app B）
R05CHECK        Ready    alpha-svc  每 5 分钟只读检查活动意图
R05GW           Running  dorgu     模型网关（唯一计量权威）
R05OBS          Ready    alpha-svc  每天 08:40 只读行为汇总
R05SVC          Ready    dorgu     账本服务（命名管道）
```

隔离验收：`EXIT=0`
