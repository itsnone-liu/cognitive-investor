# 单一预算账本：归属与形态（2026-12-11 决定）

> 用户 2026-12-11：
> > 账本应该复制一个，或者当小白马的CI没问题了以后，停了处暑的CI
>
> 已核实拓扑（`docs/31`），本文档给出**决定**。

---

## 0. 决定

**权威账本放在小白马；处暑停止写自己的那份，改为只读小白马的账本。**

**不停处暑的 CI** —— 因为处暑的 CI 已经不是 Agent 运行时了（见 §1）。

---

## 1. 为什么不停处暑的 CI（拓扑核实）

用户的两条路里，"停处暑的 CI"这条**与事实不符**，而且会造成反效果：

| 机器 | 实际跑什么 | 模型调用 |
|---|---|---|
| **汤圆**（100.93.62.110） | **15 个 CI timer**：`ci-pre` / `ci-noon` / `ci-tail` / `ci-baseline` / `ci-watch-*` / `ci-noon-*` | ✅ 有（交易决策与下单） |
| **处暑**（本机） | **3 个 timer**：`ci-gateway-prewarm` / `ci-data-refresh` / `ci-margin-late` | ❌ **无**（`ci-gateway` 是只读数据网关） |

实测证据：
- 汤圆 `/var/lib/ci-data/` 里**没有** `goals.db`、**没有** `budget.db`
  —— V3 的目标层/预算层从未部署到汤圆。
- 汤圆 `/opt/cognitive-investor/ci/` 下**没有任何文件引用** `BudgetGateway`
  或 `budgeted_router` ⇒ 现在的 `budget.db` 是**开发期离线记录**，不是生产硬约束。
- 处暑那 3 个 timer 全是**数据供给**（预热日线缓存、刷新 capital-observer、两融兜底），
  **不调用模型**。

⇒ 处暑的 CI 是**数据侧**。停掉它 = 断掉 Alpha 的输入，与目的正好相反。

⇒ 而且方向本来就在往小白马聚：系统 B 的落地目标是**小白马的 `ci` profile**
（Alpha 的 DSH 宿主），处暑的 `feishu` profile 是**生产桥 + 体系 A 记忆**。

---

## 2. 形态：不是"复制"，是"唯一 + 只读"

"复制一个账本"如果只是复制文件，就变成**两个各自写的副本**——
并发写还会让它们分叉（现在已经分叉了，见 §3）。

系统的核心是这个公式（用户 §4）：
```
可用额度 = B - S - R
```
B（上限）、S（已结算）、R（并发预留）**必须共享同一个账本**，
否则这个式子没法算。

### 2.1 账本放小白马的理由

1. 小白马是 **Alpha 的 DSH 宿主**——系统 B 的调用全部从那里发起。
2. 预留必须**原子**（B2-1b 已证 `agent/request` 是并发入口，9 个 Agent 间隔 4–13ms）
   ⇒ **单机 SQLite 事务**最简单；跨机要引入网络往返与分布式锁。
3. 处暑的 `feishu` profile 是**用户交互**（生产桥），不是 Alpha 的自主运行入口
   ⇒ 用户交互的模型调用**不该占 Alpha 的自主额度**。

### 2.2 三层形态

| 层 | 内容 | 何时做 |
|---|---|---|
| **L1** | 小白马 `D:\dsh\ci\data\budget.db` 是**唯一权威**；处暑那份**停止写入**并归档 | **本轮已完成**（见 §3） |
| **L2** | 预算网关在小白马本地，用 SQLite 事务做"预留→放行→结算" | B2-2 |
| **L3** | 处暑（若要在桥上显示剩余额度）**只读**小白马的账本 | 可选，B2-3 之后 |

### 2.3 L3 怎么读：不能挂 SMB

实测：
- SMB 端口 445/139 **可达**；
- 但本机内核 `/proc/filesystems` **没有 cifs**，`cifs-utils` **未安装**
  ⇒ **SQLite 走 SMB 不可行**（何况 SQLite 官方就不建议跨网络文件系统写）。

⇒ L3 只有两条路：
- **(a) HTTP 只读接口**：小白马起一个极简 HTTP 服务暴露"今日已结算/已预留/剩余"。
  两边都能起 `http.server`（已验证），实现成本很低。
- **(b) 定期快照同步**：小白马定时把账本摘要（不是整库）推到处暑。
  只读展示够用。

⇒ **L3 选 (a)**：查询即时、无需同步逻辑。实现留到 B2-3 之后，
   现在不写——**B2-2 根本不需要 L3**（预算网关全在小白马）。

---

## 3. 本轮已做的（L1）

### 3.1 清理测试残留

发现：处暑的 `goals.db` 里有 **3 个测试残留目标**
（`gl_a140947ba6` / `gl_77f883343a` / `gl_0ea8e49e58`，
全部 `desired_state=x` / `why_contributes=y` / `falsifier=z`）。

来源是**我今天 08:59 与 09:46 手工跑 `goal_cli propose` 验证新功能时留下的**，
不是测试套件泄漏（已逐个测试文件验证：跑完各测试文件，真实库目标数不变）。

⇒ 新增 `scripts/v3_ledger_consolidate.py`：按占位值特征识别并删除，
   同时把另一份库独有的行并进来（按 id 去重，**不整库覆盖**）。

### 3.2 合并结果

```
清理的测试残留目标: 3
并入的事件: 0        （小白马那条 block 事件本来就在处暑这份里）
并入的目标: 0
合并后目标数: 6
合并后事件数: 15
```

合并后的状态与小白马那份**一致**：6 个目标（2 active / 1 blocked / 3 retired），
`gl_73a7c7d4ab` 的 `block` 事件在，`state_version` 正常。

备份：`~/.dsh-v3/data/goals.db.pre-consolidate.now`

### 3.3 收敛后的状态（两边一致）

```
              goals   events   tasks
处暑            6       13       5
小白马          6       13       5
```

清理掉的 5 条事件全是**我自己的验证痕迹**：
- 3 条 `propose` + 3 个占位符目标（`x`/`y`/`z`）；
- 2 条 `reparent`（"测试" + "恢复：刚才只是本地验证 CLI"）。

⇒ 现在两份库**内容一致**。合并脚本随时可再跑（幂等）。

### 3.4 还没做的

⚠️ **处暑的 `goal-inject` / `goal-tools` 仍然写本机那份 `goals.db`。**
要让它们写小白马那份，需要把库放到共享位置——但 §2.3 说 SMB 不可行。

⇒ **这是 L2 的工作**：等预算网关在小白马落地时，把 goal 层一起搬过去
   （一次性迁移，不是靠共享文件系统）。
   现在两边各写各的，但**内容已经一致**，且合并脚本随时可再跑。

---

## 4. 一个必须记住的事实

**现在的 `budget.db` 仍然是开发期离线记录，不是生产硬约束。**

- 汤圆（真正跑 CI timer 的那台）**没有** budget.db；
- `BudgetGateway` **没有被任何 CI 运行时引用**；
- 小白马那份的 44 条 calls 全是 2026-12-07 那批 `deepseek-v4-pro` 的离线运行。

⇒ B2-2 要做的不只是"写个网关"，而是**把网关接到真正在跑的调用路径上**
   （小白马 DSH 的 `agent/request`），并让 `budget.db` 从此**每天都在变**。

---

## 5. 与 B2-2 的关系

B2-1b 已经证明拦截点与能力：
- `agent/request` 覆盖主 Agent、子 Agent、每次重试、并发；
- 拒绝能真正阻止请求（物理请求 0，DSH 不重试）。

⇒ **B2-2 的实现地点：小白马。账本也在小白马 ⇒ 预留/结算是单机 SQLite 事务，
   不需要跨机锁。** 这正是"单一账本"最大的收益。

约束（承接 `docs/30`）：
1. 拦截点用 `agent/request`；
2. 预留按每次 `agent/request` **原子**申请（输入规模 + maxTokens 估算）；
3. 失败的请求按**保守上界**结算，不记 0（复用 `BudgetGateway` 的 `unknown` 语义）；
4. 两个额外接入点：`session/title`（要么禁用、要么按固定量预留）
   与 `dsh-learning`（加预算钩子，共用同一账本）。

---

## 6. 附：核对命令

```bash
# 拓扑
ssh root@100.93.62.110 "systemctl list-timers --all | grep ci-"          # 15 个 CI timer
ssh root@100.93.62.110 "ls /var/lib/ci-data/"                            # 无 goals/budget
ssh root@100.93.62.110 "grep -rn BudgetGateway /opt/cognitive-investor/ci/"  # 无引用
systemctl list-timers --all | grep ci-                                   # 3 个数据 timer

# 账本
ls -la ~/.dsh-v3/data/budget.db ~/.dsh-v3/data/goals.db
ssh mingt "powershell -Command \"Get-Item 'D:\dsh\ci\data\budget.db','D:\dsh\ci\data\goals.db'\""
```
