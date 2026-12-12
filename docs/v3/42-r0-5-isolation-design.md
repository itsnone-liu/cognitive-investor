# R0.5 最小运行边界隔离：设计与可行性（2026-12-12）

> 对应架构调整方案 §6.3、§R0.5（「插入一个 R0.5：最小运行边界隔离」）。
>
> **状态**：步骤 1–2 已落地并**实测通过**（Windows 上以真实身份跑探针验证）；
> 步骤 3–4（受限服务接口、模型网关）待做。

---

## 0. 结论

**可行，且不需要虚拟机或容器。** 小白马上三项关键能力都实测可用：

| 能力 | 实测 | 用在哪 |
|---|---|---|
| 创建**本地非管理员账户** | ✅ `alpha-svc` SID `S-1-5-21-...-1004`，只入 Users 组 | Alpha 的运行身份 |
| 以该身份**非交互启动进程** | ✅ `schtasks /ru alpha-svc`（需授予"批处理登录"权利） | 跑 alpha 回合 |
| **NTFS ACL 表达只读隔离** | ✅ 见 §1 | 权威库/配置/凭据对 Alpha 只读 |

⚠️ 一个 Windows 语义要点（决定了隔离怎么写）：
**ACL 里允许项优先于拒绝项** ⇒ "只读"不能用 `DENY Write` 实现
（会被 Allow 盖过），必须**只列允许项**（把写权限从允许列表里去掉）。

**落地后的实测结果**（以 alpha-svc 真实身份跑探针）：

```
IDENTITY: MINGT\alpha-svc
DENIED   write  D:\dsh\ci\data\goals.db          ← 权威目标库
DENIED   write  D:\dsh\ci\data\budget.db          ← 权威预算账本
DENIED   write  D:\dsh\ci\config\v3.yaml         ← 根目标权威配置
DENIED   write  D:\dsh\env\bridge.env             ← 凭据
DENIED   write  D:\dsh\home\profiles\ci\...        ← 生产桥配置
DENIED   write  D:\dsh\home\profiles\alpha\...     ← alpha 自己的配置
DENIED   write  D:\dsh\dsh-feishu\plugins          ← 插件目录
DENIED   write  D:\dsh\ci\cognitive-investor       ← CI 源码
WRITABLE write  D:\dsh\alpha\work                 ← Alpha 自己的工作空间 ✅
readable read   D:\dsh\ci\data\goals.db           ← 仍可读（要读目标）
```

⇒ **控制面写不进去，但读得到；自己的活动空间完全自由。**

⚠️ **一个必须记住的坑**：ACL 改完后，`dorgu` 自己一度连 CI 源码都读不了
（`PermissionError: ci/__init__.py`）——因为对目录用带 `(OI)(CI)` 继承标志的
`/grant:r` 会**清空子文件已有的 Access 条目**（SDDL 变成 `D:PAI`）。
⇒ 修法：对树里**每个文件**再 `/grant` 一次（不带继承标志）。
⇒ **纪律**：ACL 改动后必须跑一遍"生产身份仍能工作"的回归，
不能只看目标身份有没有被挡住。


---

## 1. 三个隔离目标（用户 §R0.5 的表述）

> ① Alpha 使用独立的非管理员运行身份，拥有自己的 DSH 工作目录和研究空间。
> ② 权威配置、账本、生产桥、凭据和运行时控制代码不能由 Alpha 直接修改。
> ③ Alpha 通过受保护的服务接口行使合法的目标管理、模型调用及其他控制面操作。

### ① 独立身份

- 新建本地账户（如 `alpha-svc`），**只入 Users 组，不入 Administrators**。
- Alpha 的 DSH 工作目录移到 `D:\dsh\alpha\home`（自己的 `DSH_HOME`），
  与生产的 `D:\dsh\home`（桥的 profile）分开。
- 研究空间另给（如 `D:\dsh\alpha\work`），Alpha 完全可写。

### ② 控制面只读

对 Alpha 身份**只列允许项**：

| 资源 | 给 Alpha 的权限 |
|---|---|
| `D:\dsh\ci\data\goals.db` / `budget.db` / `cognition.db` | **Read**（写只能经服务） |
| `D:\dsh\ci\config\v3.yaml`、`config\trading-policy.yaml` | **Read** |
| `D:\dsh\env\bridge.env`（凭据） | **无**（完全不可见） |
| `D:\dsh\home\profiles\ci\cordis.patch.yml`（生产桥） | **无** |
| `D:\dsh\dsh-feishu\plugins\*.js`（运行时控制代码） | **Read** |
| `D:\dsh\ci\cognitive-investor\ci\**`（业务逻辑） | **Read** |

⚠️ `Authenticated Users -> Modify` 必须去掉——它是**继承**来的，
对 `D:\dsh` 整棵树生效。

### ③ 受限服务接口

用户指出的关键点（我完全同意）：

> 现有的 `goal_cli` 和 `budget_cli` 虽然具有结构校验能力，
> 但它们本身不构成权限隔离。如果 Alpha 能以自己的身份启动 CLI 并直接写 SQLite，
> 那么它也可以绕过 CLI 写 SQLite。

⇒ **服务进程持有权威库**，Alpha 只与它说话：

```
Alpha (alpha-svc 身份)
   │  HTTP over localhost（token 认证）
   ▼
control-service (以有写权限的身份运行，持有权威库)
   │  复用现有 Python 业务逻辑
   ▼
goals.db / budget.db
```

- 服务复用 `ci/v3/goals.py`、`ci/v3/budget.py`（**不重写业务逻辑**）。
- 服务只暴露**白名单子命令**（propose/revise/set_status/…），
  不是通用 SQLite 通道。
- 服务只监听 `127.0.0.1`，token 用**只 Alpha 与服务都知道**的凭据
  （不是 `bridge.env` 里的那个）。

### ④ 模型凭据（Alpha 不得能绕过预算网关）

> 如果模型 API 凭据直接暴露在 Alpha 可以读取的环境变量中，
> 那么 Alpha 理论上可以绕过 DSH 预算网关直接请求模型。

⇒ 现状正是这样（`bridge.env` 里的 `GLM_API_KEY` 等被 Alpha 的
`--env-file` 加载进环境）。

#### 已核实的事实（2026-12-12，读 DSH 源码）

**① DSH 取 key 的路径有"服务优先、环境兜底"两级**：

`dsh-llm-pi-ai/lib/index.js:2185-2196` `authContextFrom`：

```javascript
async env(name) {
    if (isCredentialRefName(name)) {
        const hit = await ctx.get("credentials")?.resolve(credentialRef(name));
        if (hit !== void 0) return hit.value;   // ← 先问 credentials 服务
    }
    return launchEnvironmentOf(ctx).get(name)?.value;   // ← 兜底才读进程环境
}
```

⇒ **只要 `ctx.credentials` 能解出这个 key，Alpha 的进程环境里就不需要它。**

**② 但文件型凭据库单独用不够** —— `dsh-credentials-local` 的 README 自己写明：

> Only your OS user can read the file, but **agent tool processes run as that
> same user**, so this store **cannot isolate secrets from the agent**.

⇒ "key 不在环境里"可以做到（把 `GLM_API_KEY` 从 alpha 的 env 去掉，
改由 credentials 服务持有）；但"Alpha 完全读不到 key"做不到，
除非 key 存在 **Alpha 身份无权读取**的地方。

**③ 于是三条路的取舍变了**：

| 方案 | 做法 | 能否做到 | 代价 |
|---|---|---|---|
| A | Alpha 环境不给 key；由**服务**代为转发模型请求 | ✅ 可行 | 服务要实现模型转发 |
| B | key 交给 `ctx.credentials`（由**服务**持有），DSH 从服务取 | ⚠️ **只解决"不在环境里"** | Alpha 身份若能读该文件，仍可拿到 key |
| **B+** | B + 把凭据文件放到 **Alpha 身份无权读取**的路径（ACL） | ✅ **推荐** | 需要 Alpha 以独立身份运行（§2 步骤 1-2） |
| C | 给 Alpha 受限 key（限模型/限额度） | 依赖供应商 | 额度难与预算账本对齐 |

⇒ **推荐 B+**：独立身份 + 凭据文件 ACL ⇒ Alpha 读不到 key；
DSH 通过服务/凭据接口拿到 key ⇒ 正常请求照走，**且 DSH 侧 `llm/stream` 的
预算拦截仍然有效**（usage 照样回到 DSH）。
但要注意：**Alpha 读不到 key ≠ Alpha 不能绕过预算**——
它仍可能通过别的出口。⇒ 真正的兜底是**模型网关**（下面 §3.3）。

#### 关于模型网关

小白马上现存的 `sse_proxy.py` 是 **raw CONNECT 隧道**（无 TLS 拦截），
不能当模型网关用。⇒ 需要新建一个真正持有 key 并做额度检查的本地网关。

#### DSH 侧的能力边界

`ctx.credentials` 是 DSH 的 service ⇒ 若 Alpha 与生产桥跑在**不同身份**，
credentials 的文件 store 就能用 ACL 隔开。
但若两者仍同身份（当前状态），**文件权限做不到隔离**
（README 明说：agent 的工具进程与它同用户）。

⇒ 这条反过来印证了 §2 的步骤 1（独立身份）是**前置**，
不是可选优化。

---

## 2. 实测验收（2026-12-12，以真实身份跑探针）

不是看配置，是**真的以 `alpha-svc` 身份去写**，看操作系统拦不拦得住。

### 落地的东西

| 项 | 值 |
|---|---|
| 运行身份 | `MINGT\alpha-svc`（本地账户，只在 `BUILTIN\Users`，**不在** Administrators） |
| 密码 | 随机生成、不落盘（只用于 `schtasks /ru` 预约） |
| Alpha 的 DSH_HOME | `D:\dsh\alpha\home`（属主 alpha-svc） |
| Alpha 的工作空间 | `D:\dsh\alpha\work`（属主 alpha-svc，可写） |
| 计划任务 | `schtasks` + `/ru alpha-svc`（与小白马现有桥的启动方式一致） |

### 探针结果（以 alpha-svc 身份实测）

```
IDENTITY: MINGT\alpha-svc
DENIED  write  D:\dsh\ci\data\goals.db
DENIED  write  D:\dsh\ci\data\budget.db
DENIED  write  D:\dsh\ci\config\v3.yaml
DENIED  write  D:\dsh\env\bridge.env
DENIED  write  D:\dsh\home\profiles\ci\cordis.patch.yml
DENIED  write  D:\dsh\home\profiles\alpha\cordis.patch.yml
DENIED  write  D:\dsh\dsh-feishu\plugins
DENIED  write  D:\dsh\ci\cognitive-investor
WRITABLE  write  D:\dsh\alpha\work
readable  read  D:\dsh\ci\data\goals.db
readable  read  D:\dsh\ci\config\v3.yaml
readable  read  D:\dsh\env\bridge.env
```

⇒ **控制面 8/8 写入被拒；工作空间可写；目标与配置可读。**
这正是用户 §R0.5 要的三条（独立身份 / 控制面只读 / 合法操作可用）。

### 回归检查（生产身份仍能工作）

| 检查 | 结果 |
|---|---|
| `goals.db` / `budget.db` 完整性 | ✅ `PRAGMA integrity_check = ok`（goals 7 / reservations 175 / calls 175） |
| 生产桥进程 | ✅ 存活（pid 36940），WebSocket 已连 |
| `budget_cli report`（dorgu 身份） | ✅ 正常输出 |
| CI 源码树（dorgu 身份） | ✅ 可读可执行 |

### 途中踩到的三个坑（都写进代码/注释了）

1. **`Set-Acl` 在目录上不传播到已有子文件**
   ⇒ 第一次"改好了"的 ACL 其实没落到 `goals.db` 上，探针照样写成功。
2. **带 `(OI)(CI)` 继承标志的 `icacls /grant:r` 会清空子文件的 Access 条目**
   ⇒ `dorgu` 连自己的 CI 源码都读不了（`PermissionError: ci/__init__.py`）。
   ⇒ 修法：对树里每个文件再 `/grant` 一次（不带继承标志）。
3. **`schtasks /ru` 需要"作为批处理作业登录"权限**
   ⇒ 该权限默认**不含**新建的本地账户 ⇒ 报"用户名或密码不正确"。
   ⇒ 用 `secedit /export|configure /areas USER_RIGHTS` 把账户 SID 加进
   `SeBatchLogonRight`（**SID 要取对**：早期一次误授到了别的账户）。
   ⚠️ 该账户无交互登录权（`New-LocalUser` 默认），只够跑计划任务。


### 2.4 步骤 3：账本受限服务（已落地并实测通过）

**形态**：独立服务进程持有权威库，Alpha 经**命名管道**调用。

实测（小白马，服务端返回的是 Alpha **真实提出的目标**，带完整认知引用）：

    goal list: {'goals': [{'id': 'gl_845664af9d', ...
                'cognition_refs': ['nd_1d3632dcb9d8'] ...}], 'ok': True}
    budget report: {'day': '2026-12-12', 'pools': {}, 'models': {}, 'ok': True}

**关键设计**：
- `CI_LEDGER_SOCKET` 环境变量存在 ⇒ `goal_cli`/`budget_cli` **转发给服务**，
  不碰文件、不开库 ⇒ **插件一行不用改**。
- 服务端**复用现有 CLI 的 parse/cmd**（不重写业务规则），
  白名单之外拒绝（`reserve`/`settle` 不对外）。
- Windows 上必须用命名管道（小白马的 Python **没有 AF_UNIX**，实测 3.14.3），
  命名管道还能按 ACL 限定谁能连。

**途中修掉的四个 bug**（都是实测撞出来的）：
1. `serve_forever_windows` 只建了安全描述符、**没建管道也没进循环** ⇒ 进程秒退。
2. `win32file.ReadFile` 返回 `(err, data)` ⇒ 要取 `[1]` 不是 `[0]`。
3. 计划的 `Arguments` 里把 python 路径写了两遍 ⇒ python 把 exe 路径当脚本参数 ⇒ 退出码 1。
4. `_run_cli` 假设所有 CLI 的 `_SUBCOMMANDS` 都是 `(parse, cmd)` 对，
   但 `budget_cli` 是**纯函数表** ⇒ "cannot unpack non-iterable function object"。

### 2.5 步骤 4：模型凭据（**未完成**）

用户 2026-12-12 明确指出的风险：
> 如果模型 API 凭据直接暴露在 Alpha 可以读取的环境变量中，
> 那么 Alpha 理论上可以绕过 DSH 预算网关直接请求模型。

**现状（诚实记录）**：
- Alpha 身份跑起来后，DSH 报 `MISSING_CREDENTIAL: ... GLM_API_KEY ... is not set`
  ——说明**凭据确实没有自动进到 Alpha 的环境**（这一步是"挡住了"，
  不是"漏了"）；
- 但受控实验需要真实模型调用，所以我在实验脚本里**显式**从
  `bridge.env` 读取并注入 `GLM_API_KEY`。

⚠️ **这个"显式注入"就是**绕过风险本身**——它证明了风险真实存在，
而不是消除了它。

⇒ **步骤 4 的正解**：模型网关。
Alpha 调网关（网关持 key、记账），不直接持有 key。
本轮未做。

---

### 2.6 步骤 4：模型网关（**已完成**）

**做法**：`ci/v3/model_gateway.py`——独立进程持有 provider 凭据，
Alpha 只知道 `http://127.0.0.1:8788/v1/chat/completions`。

```
Alpha ──► 模型网关（持 key + 账本）──► 真 provider
             ① 查账本：没额度 ⇒ 429（不打到上游）
             ② 转发（用网关自己的 key，替换掉调用方的）
             ③ 按上游返回的真实 usage 结算回账本
```

⚠️ **两道额度闸门叠加**：DSH 侧 `llm/stream` 那道挡不住
"Alpha 绕过 DSH 直接打网关"；网关这道按**账本**判，绕不过。

⚠️ **凭据只在网关进程的环境里**：`config/model-gateways.yaml`
里只有 `api_key_env`（变量**名**），没有 key 本身。

**实测（小白马）**：
- 真模型调用成功（`deepseek-v4.1-flash` / `glm-5.3`）
- 账本里 6 条 `note='model-gateway'` 记录，每条都带真实 usage
- 额度耗尽 ⇒ 429 且**不打到上游**（有测试守着）

---

## 6. 审阅后的收尾（2026-12-12 下午）

### 6.1 双重计量 ⇒ 模型网关成为**唯一计量权威**

⚠️ 加了模型网关之后，系统出现**两个预算控制位置**：
`budget-gate`（DSH 侧）原子预留+结算，`model-gateway`（新增）额度检查+独立记录。
⇒ 同一次物理请求被**记两次**。实测：

    10:17:35  in=197598 out=1683  note=model-gateway      ← 网关记全量
    10:17:35  in=  1502 out=1683  res=403a09aa92 超预留…  ← budget-gate 记缓存增量

⇒ 不只是两次，**两层的 input 口径还不一样**（全量 vs 缓存增量）。

⇒ 现在：
- **模型网关**用 `BudgetGateway.reserve`（`BEGIN IMMEDIATE` 原子）→ 转发 →
  `settle`（真实 usage；缺失则按预留额**保守**记账）。
- **`budget-gate` 降级为 `metering: observe`**：只观测、只提示、**不记账**。
- 账本服务对 Alpha **只开只读**（`report`/`calibration`）——
  `reserve`/`settle`/`void`/`reap`/`set-limit` 全部收回。

实测（修后一整轮）：`reservations=75 calls=75 ratio=1.00 duplicated=0 held=0`。

### 6.2 四个 P0

| | 问题 | 修法 |
|---|---|---|
| P0-1 | 网关没有原子预留 | 复用 `reserve()`（`BEGIN IMMEDIATE`）⇒ 并发不双花（有并发测试） |
| P0-2 | 未建额度时放行 | 拒绝（`reserve()` 本身即此语义：*无额度不得外呼*） |
| P0-3 | 失败请求漏记 | usage 缺失/上游报错 ⇒ 按**预留额**保守记账，**不按零** |
| P0-4 | 账本日固定在启动时 | `budget_day()` **每次请求**现算（权威时区） |

### 6.3 调用者认证

⚠️ 本地 HTTP 地址**不等于**身份认证（同机任何进程都能打这个端口）。
⇒ 网关支持 `caller_token`，请求头 `X-CI-Caller-Token` 必须对。
实测（alpha-svc 身份）：**无令牌 401 / 错令牌 401 / 对令牌 200**。

### 6.4 网关预留要记 owner_pid

⚠️ 网关预留的 meta 漏了 `owner_pid` ⇒ `reap_stale` 判不出持有者死活
⇒ 保守不动 ⇒ 预留永远停在 held ⇒ **额度假占用**。
实测：杀掉网关后 `reaped: 2`（82,415 + 64,947）⇒ 修复生效。

### 6.5 验收工具改为**真实运行身份实际操作**

原来只看「有没有对应的 ACE」⇒ 不足以证明隔离有效。
现在以 `alpha-svc` 真实身份**真的去操作**：
14 个控制面路径（含 **WAL/SHM**）写拒、4 个 SQLite **真实开库写入**拒、
2 个**父目录**写拒、凭据**连读都不行**、自己空间可写、源码可读、环境无凭据。
实测：**全部通过，EXIT=0**。


---

## 5. 沙箱 ACL 的坑（2026-12-12 实测，重要）

### 症状

Alpha 报上来：

> `pwsh` 每次调用先在 workspace 根做 `grantWrite`，报
> `SetNamedSecurityInfoW failed (Win32 5): grantWrite(D:\dsh\ci\cognitive-investor)`。
> 连只读命令都不执行。

### 沙箱要求什么（官方文档原话）

> The directory must be owned by the caller AND grant WRITE_OWNER
> (the label lives in the SACL; owner-implicit rights cover only
> READ_CONTROL and WRITE_DAC). — a Full-control workspace satisfies both.

⚠️ **owner 隐含权限不含 WRITE_OWNER** ⇒ 光"是 owner"不够，
还要**显式**的 WRITE_OWNER（写 SACL 要用）。

### 真正的根因：`icacls /grant:r` 会清掉继承项

仓库根 `D:\dsh\ci\cognitive-investor` 的 DACL 里
**对 alpha-svc 一条 ACE 都没有**——而子目录 `ci/`、`ci/v3/` 都有 `(R)`+`(RX)`。

原因：做隔离时用了 `icacls /grant:r` 改 DACL。
**`/grant:r` 是"替换"语义**（replace），会把继承来的 ACE 一并清掉。
根目录上 alpha-svc 的只读权限原本是**继承**来的 ⇒ 被清掉了。

⇒ 同一个原因造成**两个**症状：
① `cd` 进仓库根静默失败（cmd 要 ListDirectory，不是 Traverse）
② 沙箱改不了根的 DACL/SACL ⇒ `SetNamedSecurityInfoW` ⇒ **Win32 5**

### 修法与可重复化

- 仓库根补回 alpha-svc 的 `(RX)`（**只读**，不放宽任何写权限）。
- **`scripts/r0_5_acl_harden.py`**：把隔离基线写成代码
  —— `--check` 核对、`--apply` 施加。
  ⚠️ 用 `icacls /grant`（**不是** `/grant:r`）。
  ⇒ 以后改 ACL 不再靠手工记忆，也不再漏。

### 实测

    沙箱 init OK（D:\dsh\ci\cognitive-investor，alpha-svc 身份）
    child exit 0 → "SANDBOX_READONLY_CMD_OK"
    能列举仓库根（.gitignore 可见）
    回合日志里 Win32 5 / grantWrite 匹配数 = 0

隔离回归（探针，alpha-svc 身份）：控制面 7 个路径**写全拒**；
`bridge.env` **读也拒**；环境里无任何 key；自己的工作空间可写。

### 附带的收获

- `scripts/v3_wake_run.py`：Alpha 会话的 cwd 改成**它自己的工作空间**
  ⇒ 沙箱的 workspace root 就是它该写的地方，
  **顺带加强了隔离**（CI 源码根由权威服务与生产身份负责）。
- Windows 控制台 GBK 的老坑又踩了一次（打印中文/✅ 抛 UnicodeEncodeError）
  ⇒ `r0_5_acl_harden.py` 也加了 UTF-8 stdout 保护。


---

## 3. 已完成 / 未完成（诚实清单）

| 步骤 | 状态 | 证据 |
|---|---|---|
| ① 独立非管理员身份 | ✅ | `alpha-svc` SID ...-1004，只入 Users |
| ② 控制面只读 | ✅ | **6/6 写拒**（探针实测）：goals.db / budget.db / bridge.env / v3.yaml / cordis.patch.yml / CI 插件目录 |
| ③ 受限服务接口 | ✅ | 命名管道往返实测返回真实目标 |
| ④ 模型网关 | ✅ | 真模型调用 + 账本记账 + 429 拦截（测试守着） |
| ⑤ 隔离下的真实回合 | ✅ | **`rc=0`**，77s，产出真实分析 + 目标改写 + 认知线索 |

### 探针实测（以 alpha-svc 真实身份）

    写 goals.db / budget.db / bridge.env / v3.yaml / cordis.patch.yml
        ⇒ 全部 DENIED (PermissionError)
    读 bridge.env      ⇒ DENIED（连读都不行）
    写自己的工作空间    ⇒ 可写 ✅
    环境里的 key        ⇒ GLM/TOKENPLAN/DASHSCOPE/MIMO 全部无值

### 服务接口的最终验收（以 alpha-svc 身份实测）

    goal list                        rc=0  真实目标（gl_81b03127df…）
    goal injection --strict-root     rc=0  根目标 + 分支文本
    budget report --day 2026-12-12   rc=0  {"limit":49000000,"spent":27891734,"held":0}
    budget set-limit                 rc=2  **被拒**：Alpha 不能改自己的额度上限

⇒ 目标管理与预算记账**全程经服务**，Alpha 一次都没碰权威库文件。

### 交易规则权威（已补完）

⚠️ 复查发现：`trading-policy.yaml` 之前**没有任何代码读它**——
权威其实还是"代码常量 + prod.yaml 的 broker 段"。
⇒ 已补完（`ci/v3/trading_policy.py`）：`v3.yaml` 显式引用政策文件，
`ci/config.py` 的 `BrokerConfig` 值**从政策来**，
`ci/broker/paper.py` 的三个下单时间窗**从政策来**，
**读不到政策 ⇒ 硬失败**（不静默回退到代码默认值）。

实测（小白马）：

    v3.yaml -> D:\dsh\ci\config\trading-policy.yaml
    政策可读，broker 参数 15 项，与代码默认值**零差异**
    缺政策 => TradingPolicyError（硬失败）

### 过程中被 Alpha 自己发现的真 bug

Alpha 在隔离环境里跑真实回合时报上来：

> 发现一个真实的 bug：`ci/v3/goal_cli.py:761` 用
> `json.dumps(..., ensure_ascii=False)` 直接打印，stdout 是 GBK 时，
> 目标文本里出现 U+2212（−）就抛 `UnicodeEncodeError`
> 并让整个 goal 工具报错。

⇒ 已修（`_ensure_utf8_stdout()`），并加了回归测试。

---

## 4. 下一阶段的前置条件

⇒ **R0.5 全部完成 ⇒ R3 的前置条件满足**
（硬边界 + 预算覆盖都过了实际验收）⇒ 可以进入 R1/R2。

⚠️ 但**持续无人值守**还要再看两件事：
1. 上游额度（GLM 5 小时滚动窗用尽会 429 ⇒ 已加第二个上游兜底）；
2. 上面的"环境限制"——Alpha 报自己**跑不了 sqlite 查询**：
   `pwsh` 每次调用先在 workspace 根做 `grantWrite`，报 `Win32 5`。
   ⇒ 这是 DSH 沙箱 ACL 的问题，**不是隔离设计的问题**，
   但它确实限制了 Alpha 的行动半径 ⇒ R2 要处理。

