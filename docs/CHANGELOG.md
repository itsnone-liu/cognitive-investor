# 实验条件变更记录

改实验条件（模型、费率、仓位上限、判定规则、数据目录）必须在这里留痕，否则历史不可比。

## 2026-12-10 系统 A 第一阶段结案（转入生产观察）

**这不是实验条件变更**，是**阶段结案** —— 但它改变了"记忆体系由谁提供"，
所以必须留痕：历史候选不可与切换后的直接比较。

### 变了什么

| | 之前 | 之后 |
|---|---|---|
| 记忆提供方 | evolve（芒种/小白马已停，处暑仍在用） | **体系 A（三台机器统一）** |
| 处暑 | evolve 505 条记忆 | 体系 A 615 条认知（含**迁移来的 507 条**）|
| 容量治理 | 按 `confidence ASC` 排序退役 | **生命周期**：冷却 ≠ 失效（只有 stale/superseded 动 status）|
| 修订机制 | `REFINE` 结论类型**无实现** | 实现：旧的标记 superseded + 新的记 supersedes |

### 三台机器的实测状态

| 机器 | episode | session | 认知 | active |
|---|---|---|---|---|
| 小白马 MINGT | 6042 | 1415 | 113 | 46 |
| 芒种 DESKTOP-N0HHQN3 | 4100 | 1003 | 22 | 11 |
| 处暑 RainYun | 6005 | — | 615 | 547 |

### 关键结论（诚实版）

- ✅ **证明了**：链路在跑 —— 记忆产生 → 召回 → 注入 → 使用（三个循环全通）
- ❌ **没有证明**：认知**改善了工作能力**。至今没有一条"因为这次认知而做得更好"的证据。

⇒ **这是"系统能用"的结论，不是"研究成立"的结论。**
后者的判据是：几个月后，三个 Agent 因工作领域不同而表现出**不同的经验结构**，
且这种差异**确实改善了工作能力**。

### 留痕的理由

三个 Agent 从今天起跑在**不同的记忆体系**上。
任何跨这个时点的对比都要标注这个断点。

详见 `docs/v3/26-phase1-closeout.md`（与 dsh-learning 的 `docs/30-phase1-closeout.md` 同源）。

## 2026-12-07 A 学习闭环修复（第一份方案 §8.2 / 第二份审阅 A02·A05·§6）

这不是实验条件变更，是**缺陷修复**；但它改变了"认知节点何时从 candidate 升 active"，
因而历史候选不可与修复后的直接比较，故留痕。

### 修了什么

| 编号 | 症状（根因） | 修法 |
|---|---|---|
| **A02** | `runtime.py` 写 `kind="research"`，`learn.select_seeds()` 只取 prediction/reflection/run_error/decision 四类 → **主动性循环 100% 的产出不回流学习**（最贵的那部分被丢掉） | `select_seeds` 新增 research 分支，并**按主题聚类**（同一 objective 的多次研究合成一个证据组） |
| **A05** | `covered = {r["derived_from"] for r in ...}` 把逗号拼接的多 ID（`"ep1,ep2"`）当整串比 → `ep["id"] not in covered` 恒真 → **已消化的种子被反复选中**，抽象层无限重复 | 逐 ID 展开；另加 `nodes_derived_from_any()` / `node_ancestor_episodes()` 做多 ID 匹配 |
| **A01 后半** | 晋升只看"证据条数 ≥ promote_span"，同轮凑够条数即 active，既无事后验证也可能自证 | 新增 `_assess_span()`：条数 **且** 跨轮（严格更早轮次的证据）**且** 非同题自证，三条同时成立才升 active |
| **§6 预算** | `budget.py` docstring 写"宁可高估，不许漏记"，但 `budgeted_router` 把各层 usage 求和后按 `settled` 记账——**fallback 中超时/网络失败那层供应商没给 usage，真实消耗被当 0 抹掉** | 新增 `settle_partial()`：缺 usage 的层按单层预留上界折算，总额标 `unknown`，差额不释放 |

### 新增的两个机制（两份文档都没提，但修好 A02 之后就必须有）

1. **自证链条标记**：`episode_inputs` 表记录"这条 episode 是带着哪些认知做出来的"
   （`runtime.py` 落 `ws.injected_nodes`）。没有它就无法判定"这条候选是自己证明自己"。
2. **同题自证判定**：A 注入认知 → 带认知做同题研究 → 研究回流 A → 下次再研究同题
   带上次结论 → 每轮都显得"有进展"但证据始终来自自己。
   `nodes.self_referential` 列 + `LearningReport.self_referential` 计数。

**设计修正记录**：最初把"硬自证环"（节点祖先就是本组证据本身）作为判据，
但**该情形在 CI 里结构上不可达**——`covered` 机制保证已被消化的 episode 不会再被
选为种子，节点无法再派生自已消化的证据。改为可达的"同题自证"判据，
并配了对照组测试（跨题依赖不得被误判为自证）。

### 跨轮验证口径

照搬 dsh-learning 的做法（`docs/07` §3「循环验证」）：验证必须严格晚于来源 episode
结束时间。CI 原来只数条数不数时间，会自证。

### 验证

- 新增 `tests/test_v3_learn_loop.py`（12 条）、`tests/test_v3_budget_partial.py`（7 条）。
- 全部 v3 测试文件逐个跑（绕开整包 pytest 的 SIGKILL）：**16 个文件全绿**，
  累计 122 passed。
- **已知遗留**：`tests/test_v3_runtime.py::test_forced_convergence_on_last_step`
  在**改动前的原始代码上同样挂起**（已用 `git stash` 对照验证），非本次引入，
  未修。原因待查。

### 附带修的桥缺陷（不在本仓库，另记）

`/root/dsh-ws/dsh-feishu`：DSH 0.2.1-rc.3 移除了 `Session.events` getter，
`driver.js` 的 `lastModelOf()` 仍在读它 → resume 时会话**永远不保留上次用的模型**，
一律落回 `glm-coding/glm-5.3` → GLM 窗口满则又触发 fallback 切 GPT → 桥一重启
又回 GLM。12-07 一天内循环 3 次，表现为"模型自动切到 GLM 然后会话静默"。
详见 `/root/dsh-ws/dsh-feishu/docs/DX-2026-12-07-bridge-glm-unexpected-switch.md`。

## 2026-12-07 A/B 体系：闭环修复 + 结构层 + 架构修正

- **A 学习闭环**（`5af8261`）：A02 research episode 回流学习（按主题聚类）、A05 covered 逐 ID 展开、
  晋升判定加"跨轮 + 非同题自证"、预算 `settle_partial`（缺 usage 的层按上界折算，不再当 0）。
- **桥 rc.3 迁移遗漏**（`3ed7258`）：`Session.events` getter 在 rc.3 被删 → resume 丢模型 → 回 GLM →
  fallback → 重启循环（一天 3 次）。另两处同源：probe 探错模型、`PI_AI_ERROR` 不可重试。
- **注入去重器**（`552a145` `76bcb52` `42aaba3`）：evolve 注入在长会话里重复 17 次 →
  按内容指纹 surface replace。**幂等修复后实测：真实会话请求字符 2,267,702 → 2,249,752（−0.8%）**——
  记忆注入只占上下文 ~4%，大头是 assistant/message 与 tool/result。
- **停桥窗口**（`scripts/dsh_stop_bridge_window.sh`，实测 22 秒）：evolve project 回填 73 条 →
  本项目可见记忆 184 → 123；`memoryMaxChars` 80000 → 160000。
- **B 架构修正**（`a5f3beb`）：目标选择从"程序按分数选"改为"**程序提供事实，模型决定方向**"。
  原设计的实测缺陷：两个目标实质分相同（8.0），差别全在"可续跑 +30" → 一直研究旧问题。
  新设计在真实数据上选到了不同方向（理由：旧目标已烧 100 万 token 且两次卡在同一缺口）。
- **B05 按用途区分**（`133ce5d`）：候选认知可作**研究起点**（✓ 允许），不可作**已成立事实**（✗ 拒绝）。
- **证据引用逐条核验**（`1ff6410`）：引用必须能回到具体的那条经历；核验不通过就不入库。
- **dsh-learning**：三处致命缺陷修复（redact 破坏 JSON / normalizeSession 无兜底 / 漏扫 984 个归档会话）、
  两处闸门缺陷（候选自证、证据跨度虚高）、checkpoint 从未被调用、active 集合重审（33 → 30）、
  主题 id 改稳定指纹。

## 2026-12-07 模型通道：只走订阅，禁按量

- 用户指令："不能按量计费，必须走订阅，只配订阅"。
- 改动：`config/prod.yaml` 与 `config/default.yaml` 的 `models.targets` 从"按量主力 + 按量次档 +
  订阅兜底"改为**两档全订阅**：`tokenplan-deepseek-pro`(deepseek-v4-pro) 主、
  `tokenplan-deepseek-flash`(deepseek-v4.1-flash) 次；端点统一
  `https://token-plan.cn-beijing.maas.aliyuncs.com/compatible-mode/v1`，key 统一 `TOKENPLAN_API_KEY`。
  按量档（`bailian-*` @ dashscope.aliyuncs.com / `DASHSCOPE_API_KEY`）**整档删除**，不再作兜底。
- 上一版把按量档留作"429/1308 时的第三档兜底"，该设计作废：订阅侧限流时宁可等待或失败，
  不回落按量（回落等于偷偷计费，正是要杜绝的）。
- 结构性保护：新增 `models.subscription_only: true` + `ci/config.py:_assert_subscription_only()`，
  加载时拒绝任何非订阅端点；回归测试 `tests/test_config_subscription.py`（6 条）。
- 实测（12-07 16:3x）：订阅端点 `/models` 返回 24 个模型，含 `deepseek-v4-pro`、
  `deepseek-v4.1-flash`；经 `ModelRouter` 真调用 `deepseek-v4-pro` 返回正常。
- **注意**：本机 `/root/.hermes/.env` 只有 `TOKENPLAN_API_KEY`，没有 `DASHSCOPE_API_KEY`——
  旧的按量档其实根本调不通（空 key），这次改动与事实一致。
- 遗留待定（未改）：主档 `deepseek-v4-pro` 走路由时未带 `enable_thinking: false`，
  实测一次"只回复两个字"也产生 193 reasoning tokens（7.4s）。是否也关掉思考链，待用户定。

## 2026-11-02 初始化

- 账户：`alpha`，初始资金 100 万元，单票上限 15%，总仓位上限 80%，滑点 5bp，
  佣金 0.025%（最低 5 元），印花税卖出 0.05%，过户费 0.001%。
- 主模型：`bailian-deepseek-pro`（deepseek-v4-pro，百炼按量端点）。
- 交易时点模型：V1 只支持 `open`（次日开盘成交），不支持盘中。
- 起始认知：用户提供的宏观/微观两条种子 + Capital Decision Program 冻结结论 6 条，
  自 `scripts/seed_cognition.py` 写入，共 8 个节点、3 个活跃问题。
- 数据目录：汤圆 `/var/lib/ci-data`（首次落在 `~/ci-data`，23:17 迁移并切换
  `CI_CONFIG=config/prod.yaml`；此前仅 1 次运行记录，迁移后状态一致已核验）。
- fallback 能力判定：`model_not_found` / `does not exist` / `no permission`
  归为能力问题→切层；其余 bad_request 仍直接失败（避免掩盖我方参数错误）。

## 2026-11-02 追加

- **基线账户 `baseline-v1`**：100 万，机械动量 top-5 等权（单票 15%），
  筛选参数 `min_amount_yi=0.5, limit=30`，退出规则「收盘 < MA60 → 次日开盘卖出」。
  不用决策栈 gate —— 实测 2026-11-02 全市场候选中 decide 通过率 0/5，
  加 gate 会导致基线零成交、失去对照意义；该通过率作为诊断单独记录。
- **订单顺延机制**：订单 `trade_date <= 执行日` 即参与成交（节假日/停牌自动顺延），
  超过 5 个自然日未成交则作废。此前按 `trade_date == 执行日` 严格匹配，
  遇到节假日会整批失效。
- **候选筛选工具 `market_screen`**：全市场 5600 只 → 流动性/上市时长/ST/价格过滤 →
  4063 只 → 按透明 composite 排序。计算口径：日/周/月均线多头、20日均额、量比、
  20/60日涨跌、距60日高点回撤。5.9 秒（名称缓存命中）。

## 2026-12-02 口径修复 + 尾盘通道

**一、数据口径校验（`ci-noon-verify`）为什么一直是"需人工复核"**

- 根因：`verify` 用 TDX 的 `sh880005/sh880006` **日线**当官方口径，而这两个是通达信自编
  指标分支，日线接口长期返回空 → `official_daily` 永远 `null`，结论只能是"存在偏差"。
- 修法：新增网关 `/market/breadth?date=YYYYMMDD`，从**本地日线全样本**复算官方口径
  （上涨家数 = close > 前收；涨停家数 = 收盘顶到涨跌停价），可解释、可复现、不依赖网络。
  `verify` 改为「盘中快照 vs 网关复算」，TDX 日线降级为参考项。
- 时间：校验从 **15:10 挪到 19:40 / 21:10** —— 本地日线约 18:00 才落盘，15:10 跑必然拿不到
  当日官方口径。日线没落盘时明确输出"官方口径尚未落盘"，不再误判为偏差。
- capture 的 `market_stat_error` 噪声去掉：`get_market_stat` 在本网络必然超时，宽度走
  880005/880006 分时，该项标记 `unsupported` 即可。
- 顺带修两个真 bug：
  1. **TDX 基金价格标度**：基金/债券在 `.day` 里按「厘」（×1000）存，原代码一律 /100，
     导致 ETF 日线、市值、NAV 大 10 倍（sh510300 收盘显示 41.59，真值 4.159）。
  2. **市场推断**：`normalize_code` 把深市 15xxxx/16xxxx（ETF/LOF）判成沪市，159915 取不到
     日线；改为按前缀判断 + `day_path` 跨市场兜底。

**二、尾盘通道（收盘集合竞价）**

- 新增 `order_type="close"`：14:45-14:56 提交、`trade_date` 必须是当日、按当日 **15:00
  收盘价**成交。取不到收盘价直接拒单，从不回退到开盘价/现价。
- 收盘价来源：`ci.db.intraday_minute` 当日**最后一根 bar**（标签 14:59）。实测 510300 /
  510050 / 159915 在 11-27、12-01 的末根价与官方日线收盘一致 —— A 股分时没有独立 15:00 标签。
- 新增阶段与定时器：`ci-tail-probe`(14:48 快照) → `ci-tail`(14:52 决策) →
  `ci-tail-exec`(15:12 成交) → `ci-tail-watchdog`(15:20 告警)。
- 提示词 `TASK_TAIL`：强调"最后一班车"但仍须事前封存 thesis/falsifier；不因追高而交易。

**三、T+1 收紧（这条是尾盘通道暴露出来的）**

- 旧 `settle()` 无条件 `available_qty=qty`。盘中结算（午盘 13:05 就调用）会把当日买入立刻
  变成可卖 —— 尾盘通道一开，13:00 买、14:50 卖就能成交，T+1 等于架空。
- 现在：`settle(unfreeze=True/False)`；盘中执行路径传 `False`，只有盘后结算解冻；
  `submit` 的卖出校验改用 `available_qty`；`_try_fill` 再检一次（双保险）。
- 订单幂等键加入 `order_type`（非 open 时），避免同标的同数量的 `close` 单吞掉后续
  `pm_open`/`open` 单（旧行为会直接返回上一张单的状态，连窗口规则都不再校验）。

## 2026-12-02 追加：通道隔离（这条不修，T+1 平仓单会被午盘作废）

- 现象：`execute()` 不区分 order_type。13:05 的 `exec-noon` 会把**所有** pending 单拿来执行，
  而盘中当日日线还不存在 → `get_bar=None` → 直接判 `expired("停牌或无行情数据")`。
  于是 08:10 盘前下的「次日开盘卖出」单，会在当天 13:05 被无声作废 —— T+1 平仓根本走不出去
  （10-30 到 12-02 之间所有"当日 open 单"都有这个风险）。
- 修法：`execute(only=...)` 按通道隔离——`exec-noon` 只处理 `pm_open`、`exec-tail` 只处理
  `close`、盘后只处理 `open`；非本通道且下单日已过去的单子才作废（错过窗口），当日的单子跳过。
- 真实价格往返验证（510300，2026-12-01→12-02）：
  D1 14:50 下 close 买单 → 成交 4.1611（收盘 4.159 + 5bp）→ 收盘后 available=1000；
  D2 08:10 下 open 卖单 → 13:05/15:12 两次盘中执行均**不动它** → 18:30 按 D2 开盘价 4.156 成交；
  期末无持仓、现金 999,980.64（成本与滑点导致小额亏损，符合预期）。
- 提示词 `TASK_TAIL` 补上 T+1 用法说明：尾盘买入的份额次日 09:30 起可卖，可在次日盘前/午盘/
  尾盘任一窗口卖出，卖出资金当日可再买入；做 T+1 波段要在封存决策时就写清"次日什么条件下卖"。
