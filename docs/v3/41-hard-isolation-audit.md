# 硬隔离现状审计（2026-12-12）

> 对应架构调整方案 §6.3「技术自由必须有真实的隔离」与 §R3 的前置条件。
>
> **结论：当前没有隔离。** Alpha 与 CI 生产桥用**同一个 Windows 管理员账户**，
> 对全部控制面资源有写权限。
> ⇒ 在补上隔离之前，**不得开启持续无人值守生产运行**（方案 §R3 末尾的约束）。

---

## 1. 实测证据

```
RUN_AS=MINGT\dorgu
IS_ADMIN=True
```

`MINGT\dorgu` 的 ACL（`D:\dsh\ci\data\goals.db`）：

| 主体 | 权限 |
|---|---|
| `MINGT\dorgu` | **FullControl** |
| `BUILTIN\Administrators` | FullControl |
| `NT AUTHORITY\SYSTEM` | FullControl |
| `NT AUTHORITY\Authenticated Users` | **Modify** |
| `BUILTIN\Users` | ReadAndExecute |

⇒ Alpha（跑在 `dorgu` 下）**可以直接改权威目标库**。

## 2. Alpha 现在能碰到的控制面资源

| 资源 | 路径 | Alpha 可写？ |
|---|---|---|
| 权威目标库 | `D:\dsh\ci\data\goals.db` | ✅ FullControl |
| 权威预算账本 | `D:\dsh\ci\data\budget.db` | ✅ |
| **根目标权威配置** | `D:\dsh\ci\config\v3.yaml` | ✅ |
| **凭据文件** | `D:\dsh\env\bridge.env` | ✅ |
| **生产桥配置** | `D:\dsh\home\profiles\ci\cordis.patch.yml` | ✅ |
| alpha 自己的配置 | `D:\dsh\home\profiles\alpha\cordis.patch.yml` | ✅ |
| **插件目录** | `D:\dsh\dsh-feishu\plugins\` | ✅ |
| **CI 代码树** | `D:\dsh\ci\cognitive-investor` | ✅ |

## 3. 这为什么是硬边界问题（不是"风格问题"）

方案 §6.3 的原话：

> 如果 Alpha 拥有与控制面相同账户的任意 Shell 权限，且能够直接修改 SQLite 权威库、
> 插件配置、密钥、生产脚本或外呼 provider，那么**仅仅要求其不要这样做不能构成硬约束**。

⇒ 当前部署正好落在这个描述里。
⇒ "预算网关拦住模型调用"这条也**不覆盖**它：网关拦的是 `llm/stream`，
拦不住"直接写 goals.db 改掉自己的目标"或"改 `budget_cli` 让检查永远通过"。

## 4. 缺什么（最小可行隔离，按方案 §6.3 的"实际可落地的最小隔离"）

方案给的方向是：**独立 Alpha 运行身份、受控 CLI/服务接口、只读快照和受保护的配置/账本**。

落到 Windows 上，最小可行的一组：

| 控制面 | 需要的权限收敛 | 由谁持有 |
|---|---|---|
| `D:\dsh\ci\config\v3.yaml`（根目标） | Alpha **只读** | 授权维护者（另一个账户） |
| `D:\dsh\ci\data\goals.db` | Alpha **不能直接写**；写操作只经 `goal_cli` | goal_cli 进程以授权身份运行；或 SQLite 文件对 Alpha 只读 + 写经服务 |
| `D:\dsh\ci\data\budget.db` | 同上（经 `budget_cli`） | 同上 |
| `D:\dsh\env\bridge.env` | Alpha **不可读** | 服务进程持有；插件用受限凭据接口 |
| `D:\dsh\home\profiles\ci\` | Alpha **不可写** | 授权维护者 |
| `D:\dsh\dsh-feishu\plugins\` | Alpha 不可写（需要写插件时走受控流程） | 授权维护者 |
| `D:\dsh\ci\cognitive-investor` | Alpha 可**读**（它要读代码/写研究产物），但控制面文件受保护 | 授权维护者 |
| 研究工作区 | Alpha **可写** | Alpha 自己的目录 |

⚠️ **难点（要如实说）**：Alpha 需要**写目标库**（goal_propose/revise/set_status
是模型可选调用的工具），而同一份库又是权威源。
⇒ "只读快照"不能直接用——模型要能写目标。
⇒ 可能的方向（都需要实测，不能拍脑袋）：
1. 目标库由**服务进程**持有，Alpha 只经 `goal_cli` 的受控接口写
   （`goal_cli` 本身做结构校验，但**它运行的账户必须有写权** ⇒ Alpha 仍能绕过它直接写文件）；
2. Alpha 账户对 `goals.db` **可写**，但对**权威副本**（生产/备份/审计链）不可写，
   并有外部审计（事件流 + 定期快照比对）能发现越界写入；
3. 用文件系统 ACL 把 Alpha 账户与"授权维护者"账户分开，
   `goal_cli` 以授权身份运行 ⇒ **但 Alpha 可以改 `goal_cli` 源码** ⇒ 需要第 2 条兜底。

⇒ 这不是 R0 能定的事，**属 R3 的设计工作**，需要实测验证。

## 5. 当前采取的保守姿态

在 R3 验收之前：
- alpha 只做**受控试验**（手动触发、单回合、有明确的运行记录）
- **不**开启定时/事件驱动的持续无人值守
- **不**给 alpha 任何真实交易权限（本来也没有）
- 每次试验后核对目标库与预算账本是否被越界改动
  （R0 已建立备份：`D:\dsh\backup\r0-20261211T230633\`）
