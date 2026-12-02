# 运维手册

## 部署拓扑

| 组件 | 主机 | 位置 | 守护 |
|---|---|---|---|
| `ci-gateway`（只读数据网关） | 本机 100.94.254.42 | `/root/project/workspace/cognitive-investor` | `ci-gateway.service` |
| `ci-data-refresh`（每日数据刷新） | 本机 | 同上 | `ci-data-refresh.timer`（Mon-Fri 21:00） |
| Agent（盘前/盘后） | 汤圆 100.93.62.110 | `/opt/cognitive-investor` | `ci-pre.timer`(08:10) / `ci-post.timer`(18:30) |
| 看门狗 | 汤圆 | 同上 | `ci-watch-pre.timer`(09:00) / `ci-watch-post.timer`(19:30) |
| 机械基线账户 | 汤圆 | 同上 | `ci-baseline.timer`(18:45) |
| Agent 数据 | 汤圆 | `/var/lib/ci-data` | — |

敏感配置：

- 本机 `/etc/cognitive-investor/gateway.env`（600，网关 token 与数据源路径）
- 汤圆 `/etc/cognitive-investor/agent.env`（640 root:investor，模型 key 与网关 token）

## 日常检查

```bash
# 本机
systemctl status ci-gateway
systemctl list-timers ci-data-refresh.timer
curl -s -H "X-CI-Token: $(cat /etc/cognitive-investor/gateway.token)" \
  http://100.94.254.42:8770/health | python3 -m json.tool

# 汤圆
systemctl list-timers ci-pre.timer ci-post.timer
journalctl -u ci-pre.service -n 50 --no-pager
journalctl -u ci-post.service -n 50 --no-pager
sudo -u investor bash -lc 'cd /opt/cognitive-investor && set -a && \
  . /etc/cognitive-investor/agent.env && set +a && ./.venv/bin/python -m ci.cli status'
```

## 常见故障

### 数据过期

```bash
cd /root/project/workspace/cognitive-investor
python3 scripts/refresh_data.py 45        # 补齐 capital-observer + 东财资金流
python3 /root/project/workspace/a-share-clean/sync_vipdoc_daily.py --tdx-dir /root/tdx_data/vipdoc
```

判断标准：`/health` 里 `market.index_last_date` 应为最近交易日；
`capital_data_through` 落后超过 3 天要告警。`margin_fin_balance` 天然滞后 1 个交易日。

### 口径校验说"存在偏差"

先看 `/var/lib/ci-data/noon_probe/verify_<日期>.json` 的 `official_error` 与 `ratio`：

```bash
# 官方口径（本地日线全样本复算；日线约 18:00 落盘，之后才有当日数据）
TOK=$(grep -oP '(?<=CI_GATEWAY_TOKEN=).*' /etc/cognitive-investor/gateway.env)
curl -s -H "Authorization: Bearer $TOK" \
  "http://100.94.254.42:8770/market/breadth?date=20261202"
```

- `available: false` → 日线还没落盘（或同步失败），**不是**口径偏差，等 21:10 那次重跑；
- `ratio.advancers` 偏离 1 超过 2% → 再看是分时侧（15:08 快照）还是日线侧异常；
- 若日线侧 `universe` 明显小于 5000 → `sync_vipdoc_daily.py` 没跑全，先补数据。

### 网关不可达

```bash
systemctl restart ci-gateway
journalctl -u ci-gateway -n 50 --no-pager
```

注意：网关绑定 tailscale IP。Tailscale 掉线时服务本身没问题但不可达。

### 模型全部失败

`ci.cli health` 看熔断状态；`failover-test` 验证切层。
若三层全挂，Agent 会显式失败（不会编造），当日任务在下次 tick 时自动重试
（`runs` 表里 status 为 `step_limit`/`running` 会续跑）。

### 任务中途被杀

检查点每步落盘。重跑同一 `trade_date` 的同一 `task_type` 会从断点继续：

```bash
./.venv/bin/python -m ci.cli resume-test    # 验证续跑机制本身
```

### 想重跑某天

```bash
./.venv/bin/python -m ci.cli post-market --date 2026-11-03
```

注意 `tick` 发现当天已 `done` 会跳过；要强制重跑用 `--force`（`tick` 内部命令）。

## 三档下单通道（tick 窗口）

| order_type | 提交窗口 | 成交价 | 备注 |
|---|---|---|---|
| `open`（默认） | 前一交易日任意时间，或当日 09:25 前 | 该交易日开盘价 | 决策在前一日盘后或当日盘前 |
| `pm_open` | 当日 11:25-12:55 | 当日 13:00 开盘价 | 午盘通道，11:32 快照之后 |
| `close` | 当日 14:45-14:56 | 当日 15:00 收盘价（收盘集合竞价） | 尾盘通道，14:48 快照之后 |

三档都遵守同一条铁律：**决策时看不到成交价**（开盘价在 09:25 前不存在、13:00 价在 11:30 前
不存在、收盘价在 15:00 才产生），成交价取不到就拒单，绝不回退到别的价。

**T+1 的实际执行点**（2026-12-02 收紧）：

1. `submit` 卖出校验的是 `available_qty`（可卖数量），不是持仓量；
2. 盘中结算（`exec-noon` 13:05、`exec-tail` 15:12）传 `unfreeze=False`，当日买入不因盘中
   结算而变成可卖；
3. 盘后结算（`exec-post` 18:30）才把 `available_qty` 置为持仓量 —— 即当日买入的份额
   下一个交易日才能卖。

## 两个账户

| 账户 | 谁在管 | 用途 |
|---|---|---|
| `alpha` | Agent（模型） | 实验主体 |
| `baseline-v1` | 固定代码规则 | 对照：机械动量 top-5，MA60 破位退出 |

基线参数冻结在 `ci/baseline.py:PARAMS`。**改参数 = 换基线**，必须新开账户并写进 CHANGELOG。

## 告警

任务未按时完成时，看门狗写 `/var/lib/ci-data/alerts.log` 并让 systemd 单元返回非零：

```bash
tail -20 /var/lib/ci-data/alerts.log
systemctl --failed | grep ci-
```

## 变更纪律

- 改 `config/default.yaml` 的模型/费率/仓位上限 = 改实验条件，需记录生效时间。
- 改 `ci/broker/` 或 `ci/cognition/` 的判定规则会影响历史可比性，必须写进 `docs/CHANGELOG.md`。
- 部署：本机改完 `rsync` 到汤圆并 `chown -R investor:investor`，然后

```bash
rsync -az --exclude '.git' --exclude 'var' --exclude '__pycache__' \
  -e "ssh -i /root/.ssh/id_ed25519" ./ root@199.68.217.229:/opt/cognitive-investor/
```

## 资源限额

- 汤圆：2 vCPU / 可用内存约 2.7G，与 `thesis-web` 共用。Agent 服务 `MemoryMax=1200M`，`Nice=10`。
- 本机网关：`MemoryMax=512M`。
- 单次任务最多 30 步（`agent.max_steps`），最多 40 次模型调用（`router.max_total_calls_per_task`）。

## 每日时间线（Asia/Shanghai）

| 时间 | 主机 | 动作 |
|---|---|---|
| 08:10 | 汤圆 | `ci-pre`：盘前研究 → 封存决策 → 提交**当日**订单（须 09:25 前，成交按当日开盘价） |
| 11:32 | 汤圆 | `ci-noon-am`：上午快照（probe label=am） |
| 11:33 | 汤圆 | `ci-noon`：午盘决策 → 可提交 `pm_open` 单（11:25-12:55，按 13:00 开盘价成交） |
| 13:05 | 汤圆 | `ci-noon-exec`：执行 `pm_open` 单（盘中结算**不解冻**，T+1） |
| **14:48** | 汤圆 | **`ci-tail-probe`：尾盘快照（label=tail，交易系统里还没收盘）** |
| **14:52** | 汤圆 | **`ci-tail`：尾盘决策 → 可提交 `close` 单（14:45-14:56，按 15:00 收盘价成交）** |
| 14:57 | — | 进入收盘集合竞价，当日单通道关闭 |
| 15:00 | — | 收盘 |
| 15:05 | 汤圆 | `ci-intraday`：分时落库（末根 bar 含收盘集合竞价成交价） |
| **15:12** | 汤圆 | **`ci-tail-exec`：执行 `close` 单（收盘价成交，盘中结算不解冻）** |
| **15:20** | 汤圆 | **`ci-tail-watchdog`：尾盘任务未完成则写 `alerts.log`** |
| 18:00 后 | 本机 | TDX 日线同步（既有 cron） |
| 18:30 | 汤圆 | `ci-post`：按当日开盘价执行到期订单 → **结算 NAV（解冻 T+1）** → 复盘 → 核查预期 |
| **19:40 / 21:10** | 汤圆 | **`ci-noon-verify`：口径校验（分时宽度 vs 网关复算的官方日线宽度）** |
| 21:00 | 本机 | `ci-data-refresh`：capital-observer + 东财板块资金流 |
| 09:00 | 汤圆 | `ci-watch-pre`：检查盘前任务是否完成，缺失则写 `alerts.log` 并标红 |
| 18:45 | 汤圆 | `ci-baseline`：基线账户结算 + 机械调仓（不经模型） |
| 19:30 | 汤圆 | `ci-watch-post`：检查盘后任务是否完成 |

注：18:30 的盘后任务使用的是当日已落地的数据；若 TDX 尚未同步，Agent 会被
`market_freshness` 提示数据未更新并据此降级判断。