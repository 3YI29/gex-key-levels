# GEX 关键位看板 / GEX Key Levels

中文 · [English](#english)

基于 Yahoo Finance 和本地 Black-Scholes 计算的桌面看板。查看期权未平仓量对应的正负 Gamma 集中位、Gamma Flip 和邻近行权价。支持六种语言、浅色与深色主题、CNN 情绪指标和 2800 像素宽 PNG 导出。

## 三步启动

需要 Python 3.11 或以上版本及 Tcl/Tk。Windows 用户解压后双击 `start.bat` 即可自动完成三步。

1. 创建虚拟环境。运行 `python -m venv .venv`。
2. 激活并安装依赖。在 Windows 命令提示符运行 `.venv\Scripts\activate.bat`，在 macOS 或 Linux 运行 `source .venv/bin/activate`，再运行 `python -m pip install -r requirements.txt`。
3. 运行 `python -m gex`。使用 `python -m gex --provider demo` 可离线查看带标记的模拟行情。加 `--no-cnn` 可关闭情绪请求。

手动点「刷新选中」可清除 Yahoo 的本地 60 秒限流等待，正常请求间隔继续生效。

## 看板图解

| 标记 | 含义 |
| --- | --- |
| 蓝色虚线 | 当前现价或已标注的盘外估算价 |
| 琥珀色点线 | Gamma Flip：零 Gamma 价位（假设价格移动并按各合约隐含波动率重算后，总 Gamma 由负转正的价格） |
| 绿柱 / 红柱 | 该行权价的正 / 负净 Gamma 敞口估算 |
| 左图 / 右图 | 0DTE 或最近可用到期日 / 已加载到期日汇总 |

默认标的为 SPY、QQQ、SPX、NDX、SMH、MU、NVDA。输入代码后按回车或点击「+ 添加」。点击卡片的「×」移除标的，至少保留一只。配置保存在 `~/.gex_key_levels/config.json`。顶部「导出图片」保存当前主题、选中标的两张图和看板摘要。

## Public.com 实时期权链（可选）

在 Public.com 的 API 设置页生成密钥（见 [快速入门](https://public.com/api/docs/quickstart)），然后设置环境变量 `PUBLIC_API_SECRET_KEY`，或写入 `~/.gex_key_levels/config.json` 的 `"public": {"secret_key": "..."}`。密钥只保存在本机，不要提交到仓库。在数据源下拉框选择「Public.com（实时）」，或运行 `python -m gex --provider public`。

Public.com 模式默认每 60 秒刷新一次（`public.refresh_seconds`），报价和隐含波动率为实时数据。Gamma 默认仍用本地 Black-Scholes 由隐含波动率计算，与 Yahoo 模式一致。设 `use_public_gamma` 为 `true` 可改用 Public.com 返回的 Gamma。未平仓量来自 OCC，每个交易日只更新一次，与数据源无关。API 限额为每账户每秒 10 次请求，默认看板每分钟约用 20 到 30 次。多个券商账户时可用 `account_id` 或 `PUBLIC_API_ACCOUNT_ID` 指定账户。

## 自选股 GEX 提醒

每次刷新完成后，监控会检查全部自选股，不为监控单独请求接口。先用全部已加载到期日的净 Gamma 定方向：附近以正 Gamma（看涨）为主则偏多，以负 Gamma 为主则偏空；同时参考最近到期日的看跌/看涨未平仓量比（`put_call_up` 以下偏多，`put_call_down` 以上偏空）。两者一致或其一中性时取该方向，方向相反时保持安静。每次刷新会为最多两只自选股补充全部到期日数据，使每只标的约每 10 分钟更新一次方向。再用最近到期日（左图）找回调触发：偏多时，支撑位为价格下方最大的正 Gamma 行权价或 Flip，价格回落到距支撑 `touch_pct` 以内并从低点反弹 `bounce_pct` 时提醒买入看涨；偏空时，阻力位为价格上方最大的负 Gamma 行权价或 Flip，价格反弹至阻力并回落 `bounce_pct` 时提醒买入看跌。价格穿越该位超过 `buffer_pct` 则放弃该机会。旧的突破触发（`flip_up`、`flip_down`、`call_break`、`put_break`）可在 `triggers` 中重新开启。价格需越过关键位 `buffer_pct` 并连续保持 `confirm_refreshes` 次刷新才算穿越；两侧 Gamma 太小的 Flip 会被忽略；首次看到某只标的时只记录位置；同一标的同一规则在冷却期内只提醒一次，同一价位每天只提醒一次，收盘前 `quiet_last_minutes` 分钟内不再发出新提醒。为了只提醒最好的机会，每个触发都会按方向强度、看跌/看涨比、关键位占附近 Gamma 的比例、SPY/QQQ 近半小时走势和入场距离打 0–100 分，只有不低于 `min_score` 的才提醒，全部自选股每天最多 `max_alerts_per_day` 条。所有打分的触发（无论是否发出）都会写入 `alert-candidates.log`，便于调整门槛。提醒以屏幕右下角弹窗和提示音显示，顶部「提醒」按钮可查看记录，记录同时写入数据目录的 `alerts.log`。阈值在配置文件的 `alerts` 中调整：`bias_threshold`、`put_call_up`、`put_call_down`、`min_flip_share`、`min_wall_share`、`buffer_pct`、`cooldown_minutes`、`total_refresh_minutes`、`counter_bias`（是否也提醒逆势触发）、`popup`、`sound` 和 `enabled`。提醒只是基于期权持仓的估算，不构成交易建议。

### 期权链快照（用于回放）

使用 Public.com 等实时数据源时，每次刷新都会把每只标的的期权链（价格、各行权价 Gamma 与未平仓量）在交易时段（美东 9:30–16:00）压缩保存到数据目录的 `snapshots/日期/代码.jsonl.gz`，保留 `snapshots.keep_days` 天（默认 14 天），以便之后用真实的盘中数据回放并调整提醒算法。实时接口无法查询历史期权链，所以只能从开启当天起积累。设置 `snapshots.enabled` 为 `false` 可关闭。运行 `python -m gex.replay`（或指定日期，如 `python -m gex.replay 2026-12-14`）即可用保存的数据回放提醒，`--set min_score=70` 可临时调整参数，结果会列出每个候选触发及其 30/60 分钟后的涨跌。

### 自动交易（默认模拟）

仅在 Public.com 模式下运行。每次刷新后选出 GEX 最强多头（或空头）的标的（方向一致且 Gamma 倾向至少 `strong_lean`），用 1 分钟 K 线计算 50 指标集成指数，指数的 WMA 上穿（或下穿）信号线时，买入最近到期、卖价不超过 `max_premium`（默认 1 美元）的看涨（或看跌）期权。新开仓只在 9:40–12:00（纽约时间）。买单 15 秒未成交则撤单重报，卖价超过上限时换下一个行权价，最多 3 次。成交后立即挂成本下方 15% 的止损单；盈利 10% 移到成本价，15% 移到 +5%，20% 移到 +10%，之后每 5% 跟踪上移。同一标的同时只持一笔。另有一个只记录、不下单的对比版本，交易所有达到门槛的标的。所有交易写入数据目录的 `autotrade-trades.csv`（含盈亏和 `variant` 列）与 `autotrade.log`；收盘后保存自选股和所交易合约的 1 分钟 K 线。默认 `autotrade.live` 为 `false`，只记录不下单；改为 `true` 才会用 Public.com 账户实盘下单。

### VIX 期限结构

工具栏「提醒」旁的 VIX 按钮显示当前 VIX 与 9D/3M 比值，点击打开大图，显示 9 天、30 天、3 个月、6 个月和 1 年的现货 VIX（实线为当前，虚线为前收盘）以及 9D/3M 比值：低于 0.9 向上倾斜（平静），0.9–1.0 趋于平坦，高于 1.0 倒挂（承压）。Public.com 只提供 30 天 VIX，因此整条曲线取自 Yahoo 的 Cboe 指数行情，每 `vix.refresh_seconds` 秒（默认 60）更新一次；设置 `vix.enabled` 为 `false` 可关闭。

## 数据口径

Yahoo Finance 的期权链提供隐含波动率和未平仓量。缺少 Gamma 时，程序用 Black-Scholes 模型估算。每个行权价的净敞口按看涨减看跌、合约乘数和标的价格平方计算，单位为标的变动 1% 对应的百万美元。右图加载范围受配置和服务可用性影响。

SPX 与 NDX 盘外分别参考 ES=F 与 NQ=F。以最近现货收盘为锚，乘以同一期货合约的最新价与对应收盘时参考价之比。Yahoo 期货可能延时。期货报价或收盘锚不可用时显示可核实的现货收盘价或数据状态。Yahoo 未提供可用指数期权链时，指数卡片只显示价格，GEX 留空。Yahoo 限流或单只标的无期权数据时，应用显示提示并保留已取得的行情。CNN 情绪值为独立数据。

## 空头拥挤度与市场仓位

图表下方的仓位条显示 FINRA 场外做空成交比 5 日均值、Yahoo 流通股做空比例和回补天数，以及近端与已加载到期日汇总的期权持仓 Put/Call。点击仓位条可看最近 30 个交易日趋势、最新 FINRA 做空股数、成交量 Put/Call 和分项日期。SPX / NDX 的股票做空指标分别取自 SPY / QQQ。

SPY / SPX 查看 ES，QQQ / NDX 查看 NQ。CFTC TFF 仅期货周报提供杠杆基金与资管机构的净头寸，通常周五发布，日期按报告所对应的持仓日显示。净头寸分位用当前值与前 52 次报告比较，空头分位为其反向值。FINRA 做空成交比衡量向 FINRA 报告的场外成交流量，未平仓做空股数按每月两次的结算日快照显示。期权只统计看板已加载的合约。 [FINRA 数据目录](https://developer.finra.org/catalog) · [CFTC TFF 仅期货](https://publicreporting.cftc.gov/d/gpe5-46if)

数据无需 API 密钥。FINRA 与 Yahoo 缓存 4 小时，CFTC 缓存 12 小时。接口异常时可查看带日期的缓存或 `N/A`。详情中可勾选将仓位摘要加入复制播报。

## 许可与免责声明

采用 [MIT License](LICENSE)。项目用于教育和研究，行情可能延迟、缺失或失准。GEX 是基于未平仓量的估算，无法证明交易商实际持仓或预测价格，也不构成投资建议。使用外部数据时须遵守相应服务条款。

## English

A desktop dashboard for estimated options gamma exposure, nearby strike levels, and Gamma Flip, using Yahoo Finance and a local Black–Scholes calculation. Includes six interface languages, light and dark themes, the CNN sentiment gauge, and a 2,800 px PNG export.

### Quick start in three steps

Python 3.11 or later with Tcl/Tk is required. On Windows, double-click `start.bat` after extracting the project to run all three steps automatically.

1. Create a virtual environment with `python -m venv .venv`.
2. Activate it with `.venv\Scripts\activate.bat` in Windows Command Prompt or `source .venv/bin/activate` on macOS or Linux. Run `python -m pip install -r requirements.txt`.
3. Start the dashboard with `python -m gex`. Use `python -m gex --provider demo --no-cnn` for labeled synthetic data without network access.

**Refresh selected** clears Yahoo's local 60-second rate-limit cooldown while preserving request pacing.

### Dashboard guide

| Visual | Meaning |
| --- | --- |
| Blue dashed line | Reference price, including the labeled off-hours estimate |
| Amber dotted line | Gamma Flip: the zero-gamma level, the price at which total gamma turns from negative to positive when every contract is re-priced from its IV |
| Green / red bars | Positive / negative net gamma estimate per strike |
| Left / right panel | 0DTE or nearest available expiry / aggregate of loaded expiries |

The default watchlist is SPY, QQQ, SPX, NDX, SMH, MU, and NVDA. Type a ticker and press Enter or select **+ Add**. Select **×** to remove a ticker while keeping at least one. Preferences live in `~/.gex_key_levels/config.json`. **Export PNG** saves the selected symbol, current theme, charts, and dashboard context.

### Public.com real-time chains (optional)

Generate a secret key on Public.com's API settings page (see the [quickstart](https://public.com/api/docs/quickstart)), then set the `PUBLIC_API_SECRET_KEY` environment variable or add `"public": {"secret_key": "..."}` to `~/.gex_key_levels/config.json`. The key stays on your machine; never commit it. Choose **Public.com (real-time)** in the source menu or run `python -m gex --provider public`.

In Public.com mode the dashboard refreshes every 60 seconds by default (`public.refresh_seconds`). Quotes and implied volatility are real-time. Gamma is still computed locally with Black–Scholes from IV, exactly as in Yahoo mode; set `use_public_gamma` to `true` to use Public.com's own gamma instead. Open interest comes from the OCC and updates once per trading day whatever the source. The API allows 10 requests per second per account, and the default watchlist uses roughly 20 to 30 requests per minute. With several brokerage accounts, pick one with `account_id` or `PUBLIC_API_ACCOUNT_ID`.

### Watchlist GEX alerts

After every refresh, a monitor checks every watchlist symbol without any requests of its own. First it sets a bias from net gamma across all loaded expiries: mostly positive (call) gamma near the price means an up bias, mostly negative means down. It also reads the nearest expiry's put/call open interest ratio (at or below `put_call_up` leans up, at or above `put_call_down` leans down). When the two agree, or one is neutral, that direction is the bias; when they point opposite ways the monitor stays quiet. Each refresh also reloads all expiries for up to two other symbols, so every symbol's bias is about 10 minutes fresh. Then it looks for a pullback trigger in the nearest expiry (the left chart). With an up bias, support is the biggest positive-gamma strike or the flip below price: when price dips to within `touch_pct` of it and bounces `bounce_pct` off its low, it alerts a buy-call setup. With a down bias, resistance is the biggest negative-gamma strike or the flip above price: when price rallies into it and turns down by `bounce_pct`, it alerts a buy-put setup. If price breaks through the level by `buffer_pct`, the setup is dropped. The older breakout triggers (`flip_up`, `flip_down`, `call_break`, `put_break`) can be turned back on in `triggers`. A cross counts once price is `buffer_pct` past the level and has held there for `confirm_refreshes` refreshes in a row (for breakout triggers). Flips between two tiny strikes are ignored, the first looks at a symbol only record where price is, each symbol and rule alerts at most once per cooldown, each level alerts at most once a day, and nothing new alerts in the last `quiet_last_minutes` of the session. To stay picky, every setup gets a 0–100 score from the bias strength, the put/call ratio, the level's share of nearby gamma, the SPY/QQQ move over the last half hour and how close price still is to the level. Only setups at or above `min_score` alert, at most `max_alerts_per_day` across the whole watchlist. Every scored setup, sent or not, is written to `alert-candidates.log` so the threshold can be tuned. Alerts show as a pop-up in the bottom-right corner with a sound; the **Alerts** button lists them, and they are also appended to `alerts.log` in the data folder. Tune the `alerts` group in the config: `bias_threshold`, `put_call_up`, `put_call_down`, `min_flip_share`, `min_wall_share`, `buffer_pct`, `cooldown_minutes`, `total_refresh_minutes`, `counter_bias` (also alert against the bias), `popup`, `sound` and `enabled`. Alerts are estimates from options positioning, not trading advice.

### Option chain snapshots (for replays)

With a live source such as Public.com, every refresh from 9:30 AM to 4:00 PM New York time saves each symbol's chain (price, gamma and open interest per strike) compressed to `snapshots/DATE/SYMBOL.jsonl.gz` in the data folder, kept for `snapshots.keep_days` days (14 by default). Live APIs can't return past chains, so this builds the intraday history needed to replay a day and tune the alerts. Set `snapshots.enabled` to `false` to turn it off. Run `python -m gex.replay` (or give dates, such as `python -m gex.replay 2026-12-14`) to replay the saved days through the alert monitor; `--set min_score=70` tries other settings, and every candidate setup is listed with its move 30 and 60 minutes later.

### Auto-trading (dry run by default)

Runs only in Public.com mode. After each refresh it picks the strongest GEX bull (or bear): bias agrees and the gamma lean is at least `strong_lean`. On 1-minute bars it computes the 50-indicator ensemble index; when the index WMA crosses its signal line in that direction, it buys the nearest-expiry call (or put) whose ask is at or under `max_premium` (default $1). New entries only from 9:40 to 12:00 New York time. An unfilled buy is cancelled after 15 seconds and re-quoted, moving to the next strike if the ask is over the cap, up to 3 tries. Each fill gets a stop order 15% under cost; at +10% it moves to cost, at +15% to +5%, at +20% to +10%, then it trails in 5% steps. One open position per stock. A second, log-only variant trades every stock past the bar for comparison. Every trade goes to `autotrade-trades.csv` (with P&L and a `variant` column) and `autotrade.log` in the data folder, and the day's 1-minute bars for the watchlist and traded contracts are saved after the close. `autotrade.live` is `false` by default, so nothing is sent; set it to `true` to place real orders through your Public.com account.

### VIX term structure

The VIX button next to **Alerts** shows the current VIX and 9D/3M ratio; click it for a large chart of spot VIX at 9 days, 30 days, 3, 6 and 12 months (solid now, dashed previous close) with the 9D/3M ratio: under 0.9 is an upward, calm curve, 0.9–1.0 flattening, above 1.0 inverted (stress). Public.com only quotes the 30-day VIX, so the whole curve comes from Yahoo's Cboe index feed, refreshed every `vix.refresh_seconds` seconds (60 by default). Set `vix.enabled` to `false` to hide it.

### Data and methodology

Yahoo Finance supplies implied volatility and open interest where available. Black–Scholes estimates missing gamma locally. Net exposure at each strike is signed call minus put gamma exposure, scaled by the contract multiplier and squared underlying price. The display uses millions of USD per 1% underlying move. The right panel reflects the expiries actually loaded.

Off hours, SPX and NDX can be estimated from ES=F and NQ=F. The last cash close is multiplied by the futures price relative to its reference at that cash close, using the same contract for both futures prices. Yahoo futures quotes may be delayed. Missing futures inputs fall back to a verified cash close where available. If Yahoo provides no usable index option chain, the index remains available as a price-only card and its GEX charts stay empty. Rate limits or missing symbols are reported in the interface. The CNN sentiment feed refreshes independently.

### Short crowding and positioning

Open the strip below the charts for 30-session FINRA off-exchange short-volume history, twice-monthly FINRA short interest, Yahoo short float and days to cover, and near versus all-loaded option OI and volume Put/Call. SPX and NDX display SPY and QQQ for equity short statistics.

The CFTC TFF futures-only panel maps SPY/SPX to ES and QQQ/NDX to NQ. It compares leveraged-fund and asset-manager net positions with the prior 52 reports. The short percentile is the inverse of that net rank. FINRA short volume measures reported off-exchange trading flow, while short interest is a twice-monthly position snapshot. Option ratios reflect the chains already loaded in the dashboard. [FINRA dataset catalog](https://developer.finra.org/catalog) · [CFTC TFF futures-only data](https://publicreporting.cftc.gov/d/gpe5-46if)

No API keys are needed. FINRA and Yahoo use a four-hour cache and CFTC uses a twelve-hour cache. Unavailable fields show a dated cache or `N/A`. The detail panel can add a positioning line to copied reports.

### License and disclaimer

Released under the [MIT License](LICENSE). For education and research. Quotes can be delayed, incomplete or inaccurate. Estimated gamma exposure based on open interest does not identify actual dealer positions or predict prices. Nothing here is investment advice. External data is subject to its provider’s terms.

### Tests

`python -m unittest discover -s tests -v`
