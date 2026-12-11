# 预算账本的口径核验（2026-12-12 晚）

> 起因：B2-3 收尾时用真实数据校准估算系数，发现**偏差比 0.017**——
> 与担心的"超发"方向相反，是**漏记**。
> 本文记录查出来的根因、修法与修好后的真实数据。

---

## 0. 一句话

**缓存命中的 token 没被计入结算。**
DSH 的 `TokenUsage` 里三个输入相关字段是**互斥**的，
我原先只加了两个 ⇒ 每次调用都少记 80–99% 的输入 token。

修好后偏差比 **0.017 → 0.949（中位）**，
估算从"偏高 60 倍"变成"略偏低 5%"——**保守上界该有的样子**。

---

## 1. 怎么发现的

### 1.1 偏差表说"预留 17,404、实际只记 295"

小白马真账本上跑 `budget_cli calibration`：

```
glm-coding/glm-5.3: n=11 avg_reserved=17404 avg_charged=295 ratio=0.017
```

预留 17,404、实际只记 295 —— **偏高 59 倍**。

第一反应是"估算系数定得太保守"，但那不该是 60 倍。
⇒ 抓**原始** usage chunk（写了个临时探针，打印 usage 对象的所有 key）。

### 1.2 原始 usage 里有第四个字段

```
[usage-probe] RAW USAGE: {"inputTokens":58,"outputTokens":3,
                          "totalTokens":10557,"cacheReadTokens":10496}
[usage-probe] USAGE KEYS: inputTokens,outputTokens,totalTokens,cacheReadTokens
```

`cacheReadTokens: 10496` —— 而我只取了 `inputTokens + outputTokens` = 61。

### 1.3 DSH 源码把口径写得很清楚

`dsh-llm/lib/types/types.d.ts:155-157`：

> Counts are **DISJOINT**: `inputTokens` is uncached input only;
> cached input is reported separately as `cacheReadTokens`/`cacheWriteTokens`
> (**billed input = sum of the three**).

⇒ 计费输入 = `inputTokens + cacheReadTokens + cacheWriteTokens`。
我只加了两个互斥字段中的一个 ⇒ 漏掉 99.5%。

**这是 DSH 文档明写、而我读漏了的**——不是 provider 的怪癖。

---

## 2. 修法

| 层 | 改动 |
|---|---|
| `budget-gate.js` | 结算传 `--cache-tokens`；"有没有 usage"的判据也包含缓存（一次全缓存命中的调用 `inputTokens` 可能为 0，但它是真实消耗） |
| `budget_cli.py` | 收 `--cache-tokens` 并传给网关 |
| `budget.py` | `actual = input + output + cache`；`deviations` 表加 `cache_tokens` 列（+ 幂等补列迁移） |

---

## 3. 修好后的真实数据

### 3.1 偏差比

```
glm-coding/glm-5.3: n=105  avg_reserved=69928  avg_charged=66092
                       median_ratio=0.949  underestimated_rate=0.314
```

| | 修前 | 修后 |
|---|---|---|
| 平均比值（实际/预留） | **0.017** | **0.945**（105 样本均值） |
| 中位比值 | — | **0.949** |
| 低估率（实际 > 预留） | — | 31.4% |

### 3.2 超发的幅度（这是真正要关心的）

```
超预留的样本: 33 / 105
最大比值 1.13   最小 1.01   超发幅度中位 1.05x
累计超发 token: 173,795
```

⇒ 对 49,000,000 的日上限，累计超发占 **0.35%**。
**这是可接受的**——保守上界本来就是"略大于实际"，结算时释放差额；
偶尔超 5–13% 不构成预算失控。

⚠️ 但"低估率 31.4%"本身说明估算**仍有系统性偏低**——
是 `maxOutput` 兜底值（16384）有时不够，
或输入估算在长上下文时偏低。
⇒ 下一轮用这 105 个样本调系数（`calibration` 子命令已经能出这个数据）。

### 3.3 held 泄漏清零

```
held: 0     ← 8 笔"修复前遗留"的 held 已人工清理
```

判据：`calls=0` ⇒ 请求根本没发出 ⇒ 按预留上界计入（保守，不记 0）。

⚠️ **一般性事实**：回收机制只能回收"它自己创建的"预留——
历史数据没有持有者信息时只能保守留着。
⇒ 这也是为什么 `owner_pid` 必须在**预留时**就写进 meta。

---

## 4. 一并修掉的两个真 bug

### 4.1 `goal-inject` 的 `--strict-root` 位置错了

```python
allArgs.unshift("--strict-root")   # ⇒ python --strict-root -m ci.v3.goal_cli ...
```

⇒ **Python 把它当成自己的命令行选项** ⇒ `Unknown option: --strict-root`
⇒ goal_cli 根本没被调用 ⇒ 目标没注入。

后果正好是 strictRoot 要防的那一类"看不见的错误"：
根目标没被注入，而日志里只有一行 warn。

正确位置：`python -m ci.v3.goal_cli --strict-root injection ...`
（`goal_cli` 的 `main()` 自己会把 `"--strict-root"` 从 argv 里摘出来）。

### 4.2 预约锁：被 kill 的回合永久挡住后续唤醒

```
lock owner: {'pid': 38236, ..., 'mode': 'run'}
⇒ pid 38236 已 DEAD，但锁还在
⇒ 之后每一次唤醒都被拒："已有自主回合在运行，不重复启动"
```

两个根因：

1. **没有接管**：预约锁的持有者是"刚做完 check、马上要退出的进程"
   ⇒ 按 pid 回收会误杀 ⇒ 所以不能按 pid 回收
   ⇒ 但这样一来，**真被 kill 的回合**的锁就再也收不掉
   ⇒ 修法：回合真正开始时 `take_over()`，把持有者换成回合进程。
2. **判据看错了对象**：写成了 `mode != "reserve"`（**请求者**的模式）
   ⇒ check 永远用 reserve ⇒ **从不**回收死掉的 run 模式锁
   ⇒ 修法：看 `owner.get("mode")`（**持有者**的模式）。

---

## 5. 测试

| 文件 | 数量 | 锁住什么 |
|---|---|---|
| `tests/test_v3_budget_cache_tokens.py` | 6 | 三个字段互斥、缓存计入 billed、全缓存命中也算有 usage |
| `tests/test_v3_budget_overage.py` | 7 | 超发真实记账 + 硬停 + 偏差记录 |
| `tests/test_v3_budget_reap.py` | 6 | 死进程回收 / 活进程不动 / 异机不动 / 无 owner 不动 |
| `tests/test_v3_wake_lock.py` | 7 | 接管、凭 token 放锁、死锁回收、reserve 不误杀 |
| `test/budget-gate.test.mjs` | 26 | 保守估算、缓存计量、偏差记录、owner_pid |

CI：**423 passed**。
