# V3 P0 基线清单（冻结）

**冻结时间**：2026-12-06T22:31+0800
**执行**：P0 第 1 步（只读采集；未改任何生产配置、未动 V1 账户、未下单）
**用途**：V3 切换前的可比基线；任何后续"变好/变差"的判断都以本文为参照。

---

## 1. 版本冻结

| 对象 | 标识 | 说明 |
|---|---|---|
| cognitive-investor (main) | `6105a0b0cb4ac4f1d25c05c3b0b1f1afb6a7031f` | tree `9282dc6f7ceade046b7fc2ea5c0fbc33322ffe03`，与 origin/main 同步 |
| dsh-learning (main) | `2e0f2f2d6acc7b5e00d9115ffa52eeac9a098075` | `feat(notify): weekly experience digest`，工作区干净 |
| DSH | `0.1.0-rc.7` | `/root/.nvm/versions/node/v22.22.1/bin/dsh` |
| dsh-feishu 桥 | `4aa0c48` | 2026-11-24，`/root/dsh-ws/dsh-feishu` |
| 汤圆部署副本 | 内容等价于 `6105a0b`（偏差见 §2） | `/opt/cognitive-investor`，非 git 仓 |

## 2. 部署实况（汤圆 100.93.62.110）

**哈希对账**（36 个 `.py` 逐个对比 HEAD）：34 个逐字节一致，2 个偏差：

| 文件 | 部署 | 结论 |
|---|---|---|
| `scripts/refresh_data.py` | = `HEAD~1` 版本 | 今日本地提交（`6105a0b`）尚未 rsync；该脚本由本机跑，不影响汤圆 |
| `tests/test_broker.py` | 早于最近 3 个提交 | **汤圆上的测试是旧的**（断言仍是"超过持仓"，T+1 前的版本）。在汤圆跑 pytest 会误报，不能作为门禁依据 |

**配置漂移**（预期内，环境相关，勿用 git 覆盖）：`config/prod.yaml`、`config/default.yaml`、`docs/CHANGELOG.md`、`docs/RUNBOOK.md` 与仓库不同 —— 前者含环境密钥引用与路径，后两者是文档滞后。

**数据**：`/var/lib/ci-data/ci.db` 16 MB（最后写入 2026-12-04 18:45）；`security_meta.db` 12 KB；`audit/` 256 KB。

**调度实况**（16 个 timer，全部 `OnCalendar=Mon-Fri`，故周末无运行、一切正常）：

```
08:10 ci-pre        09:00 ci-watch-pre   11:32 ci-noon-am    11:33 ci-noon
13:02 ci-noon-pmsnap 13:05 ci-noon-exec  14:46 ci-tail-probe 14:49 ci-tail
15:05 ci-intraday   15:08 ci-noon-pm     15:12 ci-tail-exec  15:20 ci-tail-watchdog
18:30 ci-post       18:45 ci-baseline    19:30 ci-watch-post 19:40/21:10 ci-noon-verify
```

## 3. 账户与账本（**最重要的基线事实**）

| 账户 | 现金 | 持仓市值 | NAV | 回撤 |
|---|---|---|---|---|
| `alpha` | 1,000,000.00 | 0.00 | **1,000,000.00** | 0.00 |
| `baseline-v1` | 258,638.57 | 766,001.00 | 1,024,639.57（+2.46%） | **9.81%** |

`nav_history` 覆盖 2026-11-02 → 2026-12-04，两账户各 25 个交易日。

**`alpha` 从未交易过一次。** 证据：

- `orders` 表 15 行，`account_id` 只有 `baseline-v1`（12）与 `smoke-noon`（3），**无 alpha**；
- `fills` 9 行，同样只属 baseline-v1 / smoke-noon；
- `positions` 6 行，无 alpha 持仓；
- alpha 的 NAV 25 天恒为 1,000,000（现金未动）。

alpha 的决策分布：`hold` 22、`hold_cash` 5、`regime_gate` 3（均为"不作为"）、`buy` 3（**全部是 11-30 的 smoke test**，`model_target='smoke'`，不是真实交易）、`baseline_entry` 8（11-02/11-03 早期把机械规则跑在 alpha 账户上的遗留，11-04 后改用 baseline-v1）。

**由此产生的三个基线后果，必须在 V3 评价里显式处理：**

1. **投资维度无 alpha 基线可依**。「切换后收益是否变好」不能拿 alpha 的历史收益当对照（它是 0 波动的现金曲线），只能用 `baseline-v1`（同期 +2.46%，回撤 9.81%）与市场参照。
2. **V3 的第一个可观测变化可能是"它开始行动"**，而不是"它更聪明了"。评价必须把"是否出手"与"出手是否更好"分开记，否则会把"从零交易到交易"误读为认知进步。
3. **一个月的"不作为"本身是需要解释的基线现象**：23 个交易日、45 次封存决策、22 次 hold。是风控判断、是数据新鲜度受阻、还是工具链让它无法下单？（见 §6 待查）这决定了 V3 换掉 Runtime 之后首先会改变什么。

## 4. 运行实况

`runs` 61 条，2026-11-02 → 2026-12-04：

| task_type | done | error |
|---|---|---|
| pre_market | 23 | 1 |
| noon | 5 | 1 |
| post_market | 25 | 0 |
| tail | 2 | 0 |
| user_feedback(1–4) | 4 | 0 |

2 次 error，均已定位：

- `pre_market-2026-11-11`：`PermissionError: /var/lib/ci-data/audit/llm-2026-11-11.jsonl` —— audit 文件属主/权限问题导致整轮盘前失败（写日志失败拖死了主任务）。
- `noon-2026-11-30`：`LLMError: all_targets_failed`（tokenplan 三档全挂，auth/额度）。

两条都是 **V3 §15.1 H04/H05 的现成反例**：日志写入不应能杀死决策任务；模型全挂时应有确定性降级路径。

## 5. 认知与预测实况

`cog_nodes` 21（active）、`cog_edges` 28、`cog_versions` 42、`evidence` 40、`problems` 5、`explanations` 18、`reflections` 58、`world_model` 47、`revision_log` 33。

`predictions` 68：**checked 29、refuted 14（48% 被推翻）、inconclusive 20、open 5**。

两个数据卫生问题（V3 迁移前必须清）：

1. 存在 4 条占位预测（`pr_0ef751f8f1` "placeholder to check existing prediction"、`pr_49e9ccfbb7` "placeholder - will be deleted" 等），会被当成真实预测参与兑现率统计。
2. 5 条 `open` 预测已到期（check_date 12-04/12-05）未核验，因周末无 `post_market`，将在 12-07 补核 —— 兑现核验依赖交易时段，跨周末会积压。

`dsh-learning` 侧（A 线的现有实现）：`learning.db` 18 MB，最近一次 nightly 于 12-06 04:40 完成；研究种子 6 个、16 次模型调用、结论 6×`NOTHING`（即当晚无新抽象，属正常）。**一条告警需要注意**：`agent memory both: pending=43/50 confirmedChars=185989/80000` —— 确认记忆字符数已超软上限 2.3 倍，A 的容量治理在 V3 接管前就会撞墙。

## 6. 账本对账：`submit()` 不预留资金的"假账"问题

**代码事实**（`ci/broker/paper.py`）：

- `submit()`（`:140-207`）对买入单**不校验现金、不预留资金、不校验单票/总仓上限**；只校验卖出侧 `available_qty`（T+1）与时段窗口。
- 现金不足、`max_position_pct 15%`、`max_gross_pct 80%` 全部在 `execute()`（`:335-350`）才判，判不过即 `rejected`。
- 盘前单（`open`）按现有语义到**盘后 18:30** 才 execute。

**因此在 noon(11:33) / tail(14:49) 的上下文中，当日盘前已提交的买单不占用任何现金** → 三次出手机会实际可在同一现金池上重复承诺，后几单在 18:30 被"现金不足/超仓"静默拒绝。

**当前状态：latent（尚未触发）** —— alpha 零订单，baseline-v1 的 `open` 单只在 18:45 由 `ci-baseline` 走独立路径、且当日只提交一次。**但 V3 一旦让 alpha 真的在三个窗口出手，第一天就会触发。**

**P0-2 已完成，结论与最初假设不同（证据：`tests/test_v3_ledger_phantom.py`，4 个用例固定现行为，19 个 broker 测试全绿）：**

1. **现金永远不是约束。** 总仓上限 80% 总是先于现金生效（现金剩余恒为 `100%−已投`，比 80% 的天花板多 20 个百分点），所以"下单一堆单、收盘时因现金不足被拒"这条路径实际不可达。用例 4 验证：连下 6 张 15% 的买单提交期全 accept，执行时第 6 张按 `gross_limit` 被拒。
2. **真正的失效是"当日换仓被伪拒绝"。** 用例 3：08:10 卖两只（`open`，18:30 才成交）→ 11:33 买三只新的（`pm_open`，13:05 成交）→ 三张买单在提交期全部返回 `ok`，13:05 只成交第一张，另两张按 `gross_limit` 被拒——因为卖出的仓位此刻还没释放。**而在"卖出已结算"的世界里，这三张单合计 74% ≤ 80% 完全合法。** 也就是说：模型规划正确，却被账本时序判死。
3. **失败延迟到收盘后可见。** 11:33 拿到 `ok`，13:05/18:30 才知道被拒；到那时窗口已关，当日无法补救，A 只能从"我卖了却买不进"里抽象因果——这是会污染认知层的那类错误样本。
4. **`state()` 不扣减未成交买单**（用例 1），但 `context.py:59` 会列出 pending 单，所以模型**理论上可以自己折算**。这把"缺陷"从"信息缺失"降级为"约束不强制、依赖模型自觉"——用户审批的 V3 不能建立在"模型自觉"上。

**修法（P1 前必修，二选一，需用户定）**：
- **A（保守）**：`submit()` 按 `execute()` 同一口径做占用投影——卖出单释放的额度按"预计成交后"计入，订单终态释放。不改任何交易时点语义。
- **B（改语义）**：把 `open` 单的成交时点从 18:30 前移到开盘（09:30 后），使卖出回款当日可用。**这会改变"盘前决策→开盘价成交"这一实验设定，需用户批准。**

在 A/B 都未落地前，V3 的三窗口交易不得启用。

## 7. 预算实测（25 个交易日）

`audit/llm-*.jsonl` 全量汇总：

| 项 | 数值 |
|---|---|
| 总调用 | 576 次 |
| 总 token（prompt+completion） | **14,899,808** |
| 日均 | ≈ 596,000 |
| 峰值日 | 2026-12-04：37 次调用 / 1,192,657 token |
| 模型分布 | tokenplan-deepseek-pro 11,951,636（80.2%）；bailian-deepseek-pro 2,948,172（19.8%，**全部产生于 11-11 切换前**）；两档 flash 与 fallback 均为 0 |

**结论：按量档（bailian）自 11-11 起零消耗，全部走订阅池。** 近 8 个交易日（11-25→12-04）单日 55 万–119 万 token，未见增长趋势。

**对 V3 预算口径的直接含义**：现网全量 ≈ 0.6M token/日，用户给定的 5,000 万/日 ≈ **84 倍余量**。因此"每日 token 上限"不是 V3 的紧约束 —— 真正的紧约束是"什么值得做"与"上下文工作集预算"，而不是额度。这一点要写进 §16.2 的解释框架：如果 V3 启动后 token 用量暴涨到千万级而成果没变，那是目标系统在空转，不是额度不够。

## 8. P0 第 1 步结论

1. 版本基线干净、可复现：代码 = `6105a0b`（两处已知偏差，均不影响交易链路）。
2. **alpha 零交易是本阶段最重要的发现**，它同时废掉了"用 alpha 历史收益当对照"的可行性，并使"是否出手"成为 V3 的第一观测维度。
3. 账本假账问题确认存在但尚未触发；V3 放权前必修。
4. 预算充裕（84×），不构成瓶颈；`dsh-learning` 的记忆容量已超限 2.3×，是 A 线真实瓶颈。
5. 汤圆上的测试文件是旧版，**不可作为验收门禁**；未来门禁必须在本机仓跑完后才 rsync 或使用独立测试环境。