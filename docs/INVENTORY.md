# 阶段 0 盘点（2026-11-02）

本文件记录实施前的实测事实。标 **[实测]** 的是本次亲自跑出来的，标 **[待核]** 的尚未验证。

## 1. 两台机器

| 项 | 本服务器 | 汤圆服务器 |
|---|---|---|
| 主机名 | RainYun-c438TDGn | RainYun-0IJCAcNO |
| SSH | 本机 | `ssh -i /root/.ssh/id_ed25519 root@199.68.217.229` **[实测]** |
| Tailscale | 100.94.254.42 | 100.93.62.110 |
| 系统 | Linux | Ubuntu 22.04.5 LTS, kernel 5.15.0-187 **[实测]** |
| CPU/内存 | 4 核 / 7.8G | 2 核 / 3.8G（可用 2.7G）**[实测]** |
| 磁盘 | — | / 78G，已用 28G，剩 50G **[实测]** |
| Python | 3.10（系统）/ 3.11（hermes venv） | 3.10.12 + uv **[实测]** |
| 互通 | → 汤圆 SSH 直连 | → 本机 tailscale ping 65ms **[实测]** |
| 外网 | 有 | baidu/github 200 **[实测]** |

**汤圆只有 2 核、可用内存 2.7G，且已跑生产服务**：`thesis-web`(:8000,:8840,:8861,:8862)、`fabric-node`、`ds2api`(:5001)、`nginx`、`tailscaled`。新 Agent 必须独立用户、独立目录、资源限额，不能与 thesis-web 抢内存。

## 2. 本机股票数据与工具

### 2.1 通达信日线（主行情源）

- 路径 `/root/tdx_data/vipdoc/{sh,sz,bj}/lday/*.day`
- 覆盖：sh 6916 / sz 8565 / bj 361 个文件 **[实测]**
- 新鲜度：文件 mtime 2026-11-02 18:01（当日收盘后已同步）**[实测]**
- 同步脚本：`/root/project/workspace/a-share-clean/sync_vipdoc_daily.py`
- 格式：通达信 `.day` 二进制，32 字节/记录，**纯 struct 可解析，不需要 pandas**

### 2.2 stock-selector-v2

- 目录 `/root/project/workspace/stock-selector-v2`（15G）
- CLI 子命令：`universe / trends / after-close / realtime / board / bottom-volume / backtest / decide / replay`
- **解释器坑（重要）**：
  - 项目 `.venv` 是 py3.10 + pandas 2.0.3 → 代码用 `resample("ME")` 需要 pandas≥2.2，**跑不了** **[实测]**
  - 系统 `/usr/bin/python3` 的 pandas 二进制损坏（numpy dtype size 96 vs 88），**跑不了** **[实测]**
  - `/root/.hermes/hermes-agent/venv/bin/python3`（py3.11, pandas 3.0.2, numpy 2.4.4）**可以跑** `decide` **[实测]**
- 结论：调用 stock-selector 的包装器必须写死可用解释器，并在启动时做自检，**不能假定 `python3` 能用**。

### 2.3 capital-observer

- 目录 `/root/project/workspace/capital-observer`，`data/capobs.db` 559M
- 表：`fact_observation` 1,345,409 行；`asset` 8458；`raw_artifact` 1270；`job_run` 788
- **已有 PIT 字段**：`effective_at / published_at / available_at / revision_id / supersedes_id / quality_status` —— 直接满足实验的"当时可得性"要求
- 指标族：`etf_total_shares`(77万) / `fund_nav`(9.2万) / `margin_fin_balance`(6.7万) / `margin_fin_buy` / `margin_sec_volume` / `sw_amount`,`sw_close`(申万) / `sf_*_net`(申万四级资金流 1.4万) / `etf_amount`,`etf_close` / `tdx_amount`,`tdx_close`
- **数据陈旧**：`fact_observation` 最大 `effective_at` = **2026-09-16**，`etf_total_shares` 到 2026-09-15 **[实测]**
- API `:8120` 当前**未运行** **[实测]**
- 结论：作为"已有认识"来源可用；作为**前瞻日更数据源需要先恢复调度**，否则 Agent 会读到过期数据而不自知 → 网关必须返回数据截止日期，Agent 侧必须做时效断言。

### 2.4 其他

- `a-share-clean`：TDX vipdoc 增量同步脚本
- `tdx-node`：采集/归档管线（3.3M 代码 + raw）
- `shanggu-atlas`：上古图谱
- 本机 crontab 有 EI-5P 盘中采集（`scripts/ei5_cron.sh`，用项目 `.venv`，日志显示 2026-11-02 跑成功）**[实测]**

## 3. 模型（阿里云百炼 DeepSeek）

**按量端点** `https://dashscope.aliyuncs.com/compatible-mode/v1`
- Key：`/etc/dsh.env` 的 `DASHSCOPE_API_KEY`（35 字符）
- 可用 DeepSeek：[实测] `deepseek-v4-pro`、`deepseek-v4.1-flash`、`deepseek-v4.1-flash-1017`、`deepseek-v4-pro-0813`、`deepseek-r1` 等
- 基础完成：`deepseek-v4-pro` 正常，带 `reasoning_tokens` **[实测]**
- **Function calling：`deepseek-v4-pro` 实测返回合法 `tool_calls`** **[实测]**

**订阅（Token Plan）端点** `https://token-plan.cn-beijing.maas.aliyuncs.com/compatible-mode/v1`
- Key：`/root/.hermes/.env` 的 `TOKENPLAN_API_KEY`（`sk-sp-...`）
- `deepseek-v4.1-flash` 正常返回 **[实测]**（需 `enable_thinking:false` 否则正文可能被 reasoning 吃掉）

**待核**：各模型上下文窗口与单价（百炼目录页未直接列出 deepseek）；Token Plan 的 5 小时窗口限额实际行为。

## 4. 由此确定的技术约束

1. 网关**不得依赖 pandas**（本机 pandas 环境已损坏）：行情用 struct 直读 `.day`，capobs 用 sqlite3 直读。
2. 需要复用 stock-selector 时，用固定解释器子进程 + 启动自检，失败要显式报错而不是静默返回空。
3. 汤圆内存只 2.7G 可用，Agent 常驻进程 RSS 目标 < 300M，研究重活按需短进程 + 限额。
4. 所有数据接口必须返回 `as_of` / `data_through` 元信息，供 Agent 做时效判断。