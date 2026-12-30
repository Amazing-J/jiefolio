# JieFolio • Open-Source Edition 1.0

JieFolio is a self-hosted CNY, HKD and USD ledger. Track holdings, close a month, compare investment return with savings, and model allocation changes. The interface is in Chinese. [中文说明](#中文说明)

**Not Financial Advice (NFA).** This software is for recordkeeping and educational analysis. It provides no investment, tax or legal advice. Verify marks, currency rates, disclosures and assumptions independently. You choose the data sources and are responsible for authorization, accuracy and provider terms. No quotes, commercial data rights or trading services are included.

## Explore a synthetic portfolio

Use Python 3.12 on Linux or macOS. In a clean checkout run

```sh
python3 -m venv .venv
. .venv/bin/activate
python3 -m pip install -r requirements-core.txt
python3 -B app.py --demo
```

Open [the local app](http://127.0.0.1:8765) and choose **进入演示账本**. A banner identifies the fictional balances and policy. No account or data mount is required. Use Ctrl+C to discard the temporary book. Anyone with access to the demo can inspect the sample. Never enter private information in it. Use a separate browser profile for real records. If the port is busy, add `--port 8877` and open [that address](http://127.0.0.1:8877).

* **总览** reconciles CNY 135,000 of assets less 5,000 of debt to 130,000 net. Positive allocation assets are 123,000. Investable net excludes 12,000 of restricted savings. Expand **模拟调仓沙盒** and run the employer or cash preset to compare three stress scenarios. Simulation never places an order.
* **配置与风控** combines the two Orbit listings into CNY 25,000 of exposure. The synthetic 15% cap is breached. Fund look-through shows a 20% overlap lower bound because one disclosure is partial. Explore the maturity calendar, targets and funding simulator.
* **复盘** shows annual and monthly charts, attribution and dividends. Choose the trailing 12 months to see the last full month. Investable net rises from 110,000 to 118,000 with 6,000 of net savings and 2,000 of return. That return includes price changes of 1,300, FX of 500, dividends of 100, interest of 150 and fees of 50 deducted.
* **持仓** supports search, sticky headers, manual editing and CSV import in persistent books. **月末** walks through the monthly checklist. Use [mobile glance](http://127.0.0.1:8765/#glance) for a compact view.
* **Shift+P** or the privacy button opens an anonymous, read-only view. Cycle through masking, normalization and the regular workspace. Current net equals 100 units, so demo cash is 15.38 units. Distinctive proportions may identify a portfolio. Share only synthetic screenshots.

## Create a persistent ledger

Stop the demo first. Use a dedicated owner-only directory. The default is `~/.jiefolio`. Override it with `JIEFOLIO_DATA_DIR`. Run both commands as the same unprivileged user.

```sh
python3 -B app.py --create-admin
python3 -B app.py
```

Enter an administrator name and a 12–128 character password when prompted. A new book contains only the CNY base rate. Add accounts and exchange rates, then enter holdings or use the CSV template. Save your own targets and risk limits, or explicitly adopt a recommendation. Review incomplete valuations before relying on returns. In the account panel the administrator can issue one-use invitations, manage users and toggle public registration. Each user has a separate ledger.

## Docker

Use a fresh named volume. Compose publishes only on loopback. The image runs as UID 10001.

```sh
docker compose build
docker compose run --rm jiefolio --create-admin
docker compose up -d
docker compose ps
```

Stop with `docker compose down` and keep the named volume. To run the disposable demo separately without a volume, build the image first and run

```sh
docker run --rm --read-only --cap-drop ALL --security-opt no-new-privileges \
  --tmpfs /tmp:rw,nosuid,nodev,noexec,mode=1777 -p 127.0.0.1:8765:8765 jiefolio:local --demo
```

## Configuration and data boundaries

| Variable | Default | Meaning |
|---|---|---|
| `JIEFOLIO_DEMO` | `0` | `1` forces an offline, disposable portfolio. |
| `JIEFOLIO_REGISTRATION` | `closed` | `open` opts in when creating the first administrator via CLI. Afterwards use the administrator settings. |
| `JIEFOLIO_TRANSPORT` | `local` | Local and proxy bind loopback. The image uses `container` on all container interfaces. |
| `JIEFOLIO_ORIGIN` | unset | Required for proxy mode. Use an exact HTTPS authority and review [SECURITY.md](SECURITY.md). |
| `JIEFOLIO_NETWORK` | `off` | External integrations require `on` and explicit adapter selection. |
| `JIEFOLIO_ADAPTERS` | `manual,csv` | Add only the sources you intend to use, separated by commas. |

For optional public market integrations select `manual,csv,market` and enable networking. A refresh may send symbols, dates and fund identifiers to third parties. Paid services require your own permissions and configuration. Additional adapters include `tushare`, `hithink`, `futu`, `ths_ledger`, `schwab` and `snaptrade`. Gateway software, optional SDKs, credentials and callback setup are separate. Some reconciliation paths require an existing compatible account mapping. The private desktop pairing service is excluded. Live providers are outside the offline verification suite. Keep them disabled until independently reviewed.

Use one process per data directory. Stop the service before copying the entire directory to encrypted storage. Read [security guidance](SECURITY.md) and [contribution and verification steps](CONTRIBUTING.md). Licensed under [Apache-2.0](LICENSE).

## Read-only MCP server

**Start with the synthetic book.** The server uses Python 3.12 and the standard library. It reads one JSON-RPC message per line on stdin. Your AI client starts the process, so running a command directly waits for input. No web server or listening port is needed.

```sh
python3 -B jiefolio_mcp.py --demo
python3 -B jiefolio_mcp.py --db ./closed-ledger.sqlite3
```

**Enabling these tools sends their selected outputs to your AI client.** Its model provider, logs and retention settings may apply. The server itself runs offline. It replaces holding names with labels such as `H001` and excludes account numbers, tickers, private notes and credentials. The default `--unit unit100` sets the current positive net value to 100 for the entire session. Ratios, dates and rare holdings can still identify a portfolio. Use `--unit cny` only if you intend to share monetary amounts. Keep real database paths out of shared configuration.

For **Claude Desktop** or **Cursor**, merge this entry into the client's MCP server configuration. Replace the script path with the absolute path in your checkout and use an absolute Python executable if necessary.

```json
{
  "mcpServers": {
    "jiefolio": {
      "command": "python3",
      "args": ["-B", "/opt/jiefolio/jiefolio_mcp.py", "--demo"]
    }
  }
}
```

For **Codex**, add the same local command with `codex mcp add jiefolio -- python3 -B /opt/jiefolio/jiefolio_mcp.py --demo`. For **OpenClaw**, use a local stdio-capable MCP bridge. Register `jiefolio` with command `python3` and the argument array above. For a container demo use `docker run --rm -i --network none --read-only --entrypoint python jiefolio:local -B /opt/jiefolio/jiefolio_mcp.py --demo`.

To inspect one authorized book, stop its writer and use a closed, checkpointed SQLite snapshot. Replace `"--demo"` with `"--db", "/mnt/ledger/closed-ledger.sqlite3"`. The server rejects pending journals and nonempty WALs, opens the main file with `mode=ro&immutable=1` and enables `query_only`. Never delete sidecars to force a file open. Use a new snapshot and restart the client after changes. This interface relies on local file permissions and has no web login or tenant selector. Never give the client access to a shared data directory or the authentication database.

| Tool | Example arguments |
|---|---|
| `overview` | `{}` |
| `holdings` | `{"asset_class":"equity","limit":10}` |
| `red_lines` | `{"only_breaches":true}` |
| `maturity_calendar` | `{"days":30,"kind":"vesting"}` |
| `review_summary` | `{"start_month":"2025-12","end_month":"2025-12"}` |
| `simulate_rebalance` | `{"legs":[{"from":"new_cash","to":"fixed_income:CNY","amount":5}]}` |

The MCP demo is fixed at December 31, 2025. The web demo shifts the same scenario to the most recently closed month. Reviews span up to 12 months and separate recorded external flows from unexplained residuals. Holdings use stored marks and FX rates without refresh. Missing values disable normalization and simulation. Weights and limits are in basis points. Simulations accept 1–20 legs, use `amount` in normalized mode (minimum 0.01 units, up to two decimal places) or `amount_cny` in CNY mode and never place orders. Use `new_cash` as a source, a label such as `holding:H001`, or a bucket such as `cash:CNY`, `equity:USD`, `fixed_income:HKD` or `gold:CNY`. Income projections cover only positions with available assumptions.

## 中文说明

JieFolio 是可自行托管的多币种资产账本，支持人民币、港币和美元。支持持仓搜索与编辑、CSV 导入、组合穿透、风控红线、资金分配、到期日历、调仓模拟与三种压力测试、月末核对、年度与月度复盘、收益归因及分红汇总。

**不构成投资建议（NFA）。** 本软件仅用于记账和学习，不提供投资、税务或法律建议。数据源由用户自行选择、配置及授权，使用前请核对行情、汇率、披露完整性与估算假设，并遵守服务条款。软件不附带行情授权，也不执行交易。

### 体验演示

按上方命令创建 Python 3.12 虚拟环境并安装依赖。运行 `python3 -B app.py --demo`，打开[本地页面](http://127.0.0.1:8765)，选择「进入演示账本」。演示使用独立临时目录和虚构组合，禁用外部网络，正常退出时清除。请勿输入真实信息。

总览净资产为 13 万元，可配置正资产为 12.3 万元，投资净资产为 11.8 万元。展开「模拟调仓沙盒」查看压力测试。在「复盘」选择近 12 个月可查看上个完整月份的 6,000 元净储蓄与 2,000 元投资收益。按 Shift+P 可切换打码、100 份归一化与正常视图。比例仍可能暴露身份，请仅分享演示截图。手机可打开[速览](http://127.0.0.1:8765/#glance)。

### 使用自己的账本

先关闭演示，依次运行 `python3 -B app.py --create-admin` 和 `python3 -B app.py`。管理员密码为 12 至 128 个字符。也可按上方 Docker 命令启动。默认目录为 `~/.jiefolio`，仅限本人访问。新账本仅初始化人民币基准汇率。先添加账户、汇率和持仓，再自行保存目标与风控参数。默认关闭公开注册，管理员可创建一次性邀请码、管理账号或明确开放注册。

默认只启用手工录入和 CSV。使用外部行情需同时设置 `JIEFOLIO_NETWORK=on` 和 `JIEFOLIO_ADAPTERS=manual,csv,market`。券商及其他接口需另行启用并完成授权，部分核验流程依赖已有关联。请在启用前核查传输内容与权限。请勿直接向公网开放容器端口。备份前停止服务，将整个数据目录复制到加密存储。

### 只读 MCP 服务

使用 Python 3.12 标准库，无需启动网页服务。先用 `python3 -B jiefolio_mcp.py --demo` 体验固定于 2025 年 12 月 31 日的合成组合。程序通过标准输入输出逐行收发 JSON-RPC 消息，由客户端启动，直接运行会等待输入。

**启用工具会把选定的工具输出发送给 AI 客户端。** 模型提供方、日志和保存策略也可能涉及这些数据。服务自身离线运行。默认使用 `unit100`，将当前正净资产设为 100 份，持仓用临时编号替代，不返回账户号码、股票代码、私人备注和凭据。比例与日期仍可能暴露身份。仅在明确同意共享人民币金额时使用 `--unit cny`。

Claude Desktop 和 Cursor 可合并上方 JSON 配置，将脚本路径换成本机绝对路径。Codex 可运行 `codex mcp add jiefolio -- python3 -B /opt/jiefolio/jiefolio_mcp.py --demo`。OpenClaw 请在支持本地标准输入输出的 MCP 桥接工具中添加 `jiefolio`，命令为 `python3`，参数为 `["-B", "/opt/jiefolio/jiefolio_mcp.py", "--demo"]`。

如需读取已授权的单个本地账本，先停止写入服务，使用已正常关闭且完成检查点的 SQLite 快照。例如 `python3 -B jiefolio_mcp.py --db ./closed-ledger.sqlite3`。客户端参数中的 `"--demo"` 改为 `"--db", "/mnt/ledger/closed-ledger.sqlite3"`。服务通过文件权限控制访问，不使用网页登录。请勿授权整个数据目录或认证数据库。遇到待处理日志或非空 WAL 文件时服务会拒绝启动，请勿手工删除这些文件。更换快照后须重启客户端。

上表列出了总览、持仓、风控红线、到期与归属日历、复盘和调仓模拟的调用示例。持仓采用已保存的报价和汇率，不主动刷新。复盘最多覆盖 12 个月。调仓模拟接受 1 至 20 笔，默认用 `amount` 表示份数（最少 0.01 份，最多两位小数），人民币模式下用 `amount_cny`。模拟不修改账本，也不下单。
