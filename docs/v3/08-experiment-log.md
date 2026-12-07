# V3 实验日志与交接（截至 2026-12-07 16:10）

**给下一位接手的 agent 或未来的我**：读这一份就能续上，不用回看会话历史。

---

## 0. 一句话状态

A（无上限记忆 + 有界召回）与 B（分级目标 + 注入）都已建成并在本机真实运行过；
Agent 已能"自己想目标 → 真查数据 → 结论回流 A → 发飞书"。
**影子模式，不下真单；汤圆生产零改动；Alpha 账户仍零交易。**

- 仓库：`https://github.com/itsnone-liu/cognitive-investor`（私有）
- HEAD：`1fbf0a5`，本地与 origin 同步，测试 150 全绿
- 运行根目录：`/root/.dsh-v3/`（本机 100.94.254.42）

## 1. 目录与文件

```
/root/.dsh-v3/
  config/v3.yaml          # 根目标(aspiration 未设)、预算池 4900万+100万、每阶段≤3单、飞书 chat_id
  data/budget.db          # 预算网关（两阶段记账）
  data/stage.db           # 阶段令牌（一阶段一枚，nonce 一次性）
  data/mailbox.db         # outbox / inbox
  data/cognition.db       # **A 的主库**
  data/goals.db           # **B 的主库**
  data/intraday_cache.db  # 分钟数据本地缓存
  shadow/shadow.db        # alpha-shadow 影子账户（1,000,000 现金，零交易）
  work/ logs/             # 研究隔离区、日志
```

代码（`ci/v3/`）：`cognition.py`(A存储/召回) · `ingest.py`(CI→A导入) · `learn.py`(抽象回路) ·
`goals.py`(B) · `working_set.py`(注入组装) · `runtime.py`(工具循环) · `budget.py` ·
`budgeted_router.py` · `stage_token.py` · `outbox.py` · `notify.py` · `remote_data.py`
脚本（`scripts/`）：`v3_learn_once.py` · `v3_shadow_run.py` · `v3_initiative.py` ·
`v3_ledger_replay.py` · `v3_memory_rescope.py`

文档（`docs/v3/`）：`00-baseline-manifest` · `02-runtime-contract` · `05-migration-plan` ·
`06-test-and-evaluation`（预注册阈值） · 本文。

## 2. 当前实况（2026-12-07 16:05 快照）

**A**：episodes 187（导入历史 182 + 研究产出 5）｜nodes 44（active 39 / candidate 5）｜
evidence 52｜open_problems 10｜recall_log 23。

真跑产出的认知（非导入，带边界+反例）：

1. BULL regime 确认条件过于宽松（滞后于实际恶化）
2. 支撑位首次回踩在宏观冲击下不可靠
3. 单一 ETF 承接指标不可代表市场（510300 与 159915 可背离）

**B**：goals 6 条 —— active 2、**blocked 1**、retired 3（都是它自己判的重复/被替代）。
goal_events 13、tasks 5。

- active①「尾盘异常放量过滤阈值的量化标定」（退条件：N≥20 样本下过滤后 pm/am 与次日超额收益的 Spearman 秩相关不显著）
- active②「外部利好传导失效作为 regime 退化前置信号」
- blocked「尾盘…标定」的另一分支：它自己报"缺批量日内分钟数据"

**预算**：12-07 已花 171,856 token（default 池 4,900 万，余量极大）。
**飞书**：4 条消息已发到「股票agent」群（`oc_c034ac4717eb5346ad7558c83f3a9d17`），0 卡死。

## 3. 不可违反的设计约束

1. **A 存储无物理上限**（用户 2026-12-06 定）：episodes/nodes 只增不删、无字符预算；
   限制只在"每次注入多少"。秩序靠归类/归纳/抽象。
2. **B 三道硬门槛**：目标必须有 `why_contributes` + `cognition_refs`（且必须真实存在，
   `ref_validator` 校验）+ `falsifier_or_retire`，缺一即拒。
3. **根目标只读**：来自 `v3.yaml`，模型不可写；aspiration 暂不设（只记实际值）。
4. **结构性禁下单**：runtime 拦 `order_submit/submit_order/trade/buy/sell`；
   下单属受限账本服务（阶段令牌把关），研究模式拿不到令牌。
5. **outcome 四态**：`concluded / nothing / blocked / step_limit / error`。
   "无事可做"不是成功；"缺数据"必须走 blocked 而不是 nothing。
6. **汤圆不动**：生产代码哈希 `paper.py=ee4ce0c4`、`registry=14a68b0b`、`context=ccd68504`，
   `ci.db` 最后写入 2026-12-04T18:45。V1 代码冻结在 `5754f88`，不升级到新账本语义。
7. **部署归属**：最终 agent 在本机；汤圆只做受限账本/数据服务（见 02 §2.0）。

## 4. 实测踩过的坑（别再踩）

| 坑 | 现象 | 正解 |
|---|---|---|
| 工具目录没写进提示 | 模型连传两次错误参数，任务直接废 | 每次调用把 `name(params)` 目录写进提示 |
| "无事可做"当成功 | 评估被过程指标骗 | outcome 四态分开记 |
| `pending()` 只查 `pending` | 重试永不发生，消息永久卡 | 取 `pending + retry` |
| FTS5 逐字查中文 | unicode61 把整段中文当一个 token，召不回 | LIKE 候选 + 二元组 Jaccard 排序 |
| 重复调用烧步数 | goals_list×2 占掉 2/8 步 | 重复调用不消耗步数（仍留痕） |
| `daily_usage()` 用 UTC | 本地 00:00–08:00 用量恒 0 | 改本地日（Asia/Shanghai） |
| 直接改 evolve 记忆库 JSON | 插件内存持有，改完不可见且被覆盖 | 必须停桥窗口内改（脚本已备） |
| 模型开思考链跑抽象 | 单次调用 8min 无响应 | `enable_thinking: false`（9s 返回） |

## 5. 待办（按优先级）

1. **A 的 candidate 升级与验证周期**：5 条 candidate 需要"被后续研究引用/被反证"才升 active。
   现在的升级规则只有"证据跨度 ≥3"，缺"事后验证"这一维。
2. **shadow 的决策封存那条腿**：目前只演练到"结论"，没有 `decision_seal → 影子订单 → 结算"的完整影子账本对账。
3. **记忆回填（71 条 `project` 字段）**：映射在 `/root/.dsh/backups/rescope_map_20261206.json`，
   脚本 `scripts/v3_memory_rescope.py`，**必须停桥窗口执行**（会短暂中断飞书对话）。
4. **网关补 `/intraday` 只读端点**：现在走 ssh 桥（`remote_data.py`），能用但不是最终形态；
   接进受限账本服务一起做。
5. **P1 剩余**：受限账本服务 6 端点、阶段令牌联调、故障注入与回滚演练（见 05）。
6. **主动性调度**：现在要手动跑 `v3_initiative.py`，没接定时器（接之前先想清楚频率与成本）。

## 6. 需要用户拍板的两件（不要自己决定）

1. **试探仓账户形态**：子账户 `alpha-probe`（推荐，天然分账）还是 `alpha` + `is_probe` 标记。
2. **停桥窗口**：记忆回填 + 网关端点都等这个窗口，需要用户挑时间（会短暂中断飞书）。

## 7. 怎么恢复运行

```bash
cd /root/project/workspace/cognitive-investor
python3 -m pytest tests -q -p no:cacheprovider        # 期望 150 passed

# 一轮主动性（不发送）
python3 scripts/v3_initiative.py --max-steps 8
# 一轮主动性（发到飞书群）
python3 scripts/v3_initiative.py --send --max-steps 8

# 只做学习抽象
python3 scripts/v3_learn_once.py --limit 4

# 影子端到端（目标→工具→结论）
python3 scripts/v3_shadow_run.py --max-steps 6

# 账本回归（历史订单重放，需 12-04 快照）
PYTHONPATH=. python3 scripts/v3_ledger_replay.py \
  /root/project/workspace/stock-selector-v2/.p0/ci_snapshot_20261206.db
```

前置：`/root/.hermes/.env` 的 `TOKENPLAN_API_KEY`（模型）、`/etc/cognitive-investor/agent.env`
的 `CI_GATEWAY_TOKEN`（只读网关）、`/root/dsh-ws/start-feishu-bridge.sh` 里的飞书 App 凭据（发送）。

## 8. 明确不做的事

- 不自动改汤圆生产配置、不动 V1 账户、不 rsync（部署归属：本机跑 agent）
- 不做开放式权重自修改（路线 D 只跟踪文献）
- 不用"注入次数"当召回成功率；不用"消息条数/唤醒频率"当主动性指标
- 不为了表现主动而造目标——"今天没有值得推进的"是合格结论