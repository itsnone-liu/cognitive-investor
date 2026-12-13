# Alpha 桥的部署与排查教训（2026-12-13）

## 教训 1：open_id 按 app 维度生成

**症状**：用户发消息，Alpha 完全没反应；桥日志只有一行
`openId ou_cb773c15... not in allowlist, ignored`。

**根因**：同一个用户账号，在**不同飞书 app** 下的 open_id **不同**：

| app | open_id | 用途 |
|---|---|---|
| `cli_aaa9c8ed…` | `ou_5c4c7da67224805332035e4cce35c3e9` | 通用桥 |
| `cli_aaf3347f…` | `ou_cb773c1563e11b8439a7a4d2ca76a178` | Alpha 桥 |

⇒ **不能从别的 app 的配置里抄 open_id**。

**查法**（`scripts/v3_check_openid.py`）：用**目标 app 的凭据**调
`im/v1/chats/{chat_id}/members?member_id_type=open_id`
⇒ 列出的是**这个 app 视角**的成员。

⚠️ `chat_id` 是**跨 app 相同**的（同一个群/会话），只有 open_id 不同。

## 教训 2：拒绝必须可见

现在被拒的消息会：
- 日志打印当前允许列表 + `hint: open_id is per-app`
- 追加到 `D:\dsh\alpha\logs\rejected.jsonl`（含 chatId / openId / 正文片段）

⇒ "用户说 Alpha 不理人"能一眼定位，不再需要猜。

## 教训 3：`schtasks /end` 杀不掉有重启循环的进程

**症状**：改了桥的代码 + 重启了任务 ⇒ **跑的还是旧代码**。

**原因**：启动脚本里有重启循环（`goto loop`）。
`schtasks /end` 结束任务 ⇒ 但**子进程（node）还活着** ⇒
循环里的 `timeout /t 5` 后又把它拉起来 ⇒ 旧代码继续跑。

⇒ **正确做法**：用 WMI `Terminate` 杀掉 node 进程，再 `schtasks /run`。

```powershell
Get-CimInstance Win32_Process -Filter "Name='node.exe'" |
  Where-Object { $_.CommandLine -like '*alpha-bridge*' } |
  ForEach-Object { Invoke-CimMethod -InputObject $_ -MethodName Terminate }
```

⇒ 已在 `alpha-bridge.log` 里加了 `started=` 便于确认进程新鲜度。

⚠️ 顺带把启动脚本改成：**`rc=0` 直接结束**（不重启），
否则"配置不完整主动退出"也会被重启 50 次 ⇒ 刷日志 + 占着 WebSocket 连接
⇒ 导致任务起不来第二个实例（`267009`）。

## 教训 4：只有一个长连接

飞书**一个 app 同时只能有一个 WebSocket 长连接**。
两个桥进程（哪怕同 app）会互相踢下线 ⇒ 消息随机丢失。

⇒ 部署后必须确认：**只有一个** `alpha-bridge` 进程。

```powershell
Get-CimInstance Win32_Process -Filter "Name='node.exe'" |
  Where-Object { $_.CommandLine -like '*alpha-bridge*' } |
  ForEach-Object { "$($_.ProcessId) $($_.CreationDate) $((Invoke-CimMethod -InputObject $_ -MethodName GetOwner).User)" }
```

## 当前部署

| 项 | 值 |
|---|---|
| 任务 | `R05ALPHABRIDGE`（dorgu，每 5 分钟触发 + 自动重启） |
| app | `cli_aaf3347fe378dcdd`（app B） |
| ALPHA_CHAT_ID | `oc_ac75432f2996b0a4458d4c9e25e5da31` |
| ALPHA_ALLOWED_CHATS | 同上 |
| ALPHA_ALLOWED_OPEN_IDS | `ou_cb773c1563e11b8439a7a4d2ca76a178` |
| 凭据 | `D:\dsh\env\alpha_feishu.env`（alpha-svc **读不到**） |

## 检查清单（改桥配置后照着走）

1. 改配置 → `schtasks /end` → **WMI 杀 node 进程** → `schtasks /run`
2. 确认**只有一个**桥进程，且 `CreationDate` 是刚刚
3. 确认日志末尾没有 `not in allowlist`
4. 自己在目标 app 里发一条 → 确认 `external_events.jsonl` 里出现
5. 确认 `rejected.jsonl` **不存在**（或为空）
