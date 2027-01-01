# TradeMadeEasy Web

TradeMadeEasy Web is a local-first FastAPI application for researching NSE equities, recording swing-trade plans, reviewing candidates in a Watchlist, and operating a PAPER trading workflow backed by SQLite.

> **Scope and verification labels**
>
> - **IMPLEMENTED** means the behavior is present in the inspected source code.
> - **VERIFICATION PENDING** means the source exists but this document task did not run it against live services or execute the test suite.
> - **PLANNED** means it is a future idea, not current application functionality.

This README describes the repository as implemented. It is not a claim of live-market validation or production readiness. In particular, the current Dashboard entry route is PAPER-only, LIVE trading is disabled in configuration, the scheduler is not started automatically, and unresolved legacy orders may need manual review.

## Project objectives and status

The application is intended to:

1. Use the existing stock master database to select the active Nifty 500 daily scan universe.
2. Retrieve historical NSE candles and apply the existing EMA swing research rules.
3. Store scan opportunities in SQLite as Watchlist records and swing plans.
4. Let an operator manually evaluate Watchlist entries from the Dashboard.
5. Simulate eligible entries and exits in PAPER mode, reconcile persisted fills, and preserve trade history.
6. Expose read-oriented pages for trades, orders, settings, stock master, reports, and runtime status.

| Area | Status | Notes |
| --- | --- | --- |
| FastAPI pages and JSON endpoints | IMPLEMENTED | Local application routes are in `web/main.py`. |
| NSE historical scan | IMPLEMENTED / VERIFICATION PENDING | Uses the NSE MCP client; live service behavior depends on external availability. |
| Daily discovery | IMPLEMENTED / VERIFICATION PENDING | Active database-backed Nifty 500 symbols, then Watchlist and active-trade exclusions. |
| Dashboard manual entry evaluation | IMPLEMENTED | PAPER-only; inclusive range is `E <= LTP <= E + ₹2`. |
| PAPER order persistence and reconciliation | IMPLEMENTED | Includes fill ledgers and recovery paths; legacy incomplete orders can require review. |
| LIVE order path | IMPLEMENTED as guarded scaffolding; disabled | `LIVE_TRADING_ENABLED = False`; do not interpret this as enabled or validated. |
| Scheduler | IMPLEMENTED; manual start only | No application startup hook starts it. Its start API must be invoked explicitly. |
| 20-strategy research expansion | PLANNED | Not implemented; current scanner emits the existing `EMA_SWING` strategy. |

## Architecture

```mermaid
flowchart TB
    Operator[Operator / browser]
    Web[FastAPI application\nweb/main.py]
    Views[Jinja2 templates + static assets]
    ScanAPI[Manual scan controller]
    EntryAPI[Watchlist entry service]
    Scheduler[TradeScheduler\nmanual start only]
    Scanner[DailyScanner]
    Strategy[Indicators + ScanResultBuilder\nEMA_SWING]
    Hist[NSE MCP historical provider]
    Quote[NSEQuoteProvider\nNiftyTerminal raw NSE response]
    Exec[EntryExecutor / ExitExecutor\nPAPER path]
    Reconcile[OrderReconciler + TradeFinalizer]
    Repos[SQLite repositories]
    DB[(dbdata/*.db)]
    Angel[Angel One client/status provider\nLIVE guarded]

    Operator --> Web
    Web --> Views
    Web --> ScanAPI --> Scanner
    Web --> EntryAPI --> Quote
    EntryAPI --> Exec
    Scheduler --> Scanner
    Scheduler --> Strategy
    Scheduler --> Exec
    Scheduler --> Reconcile
    Scanner --> Hist
    Scanner --> Strategy
    Scanner --> Repos
    EntryAPI --> Reconcile
    Exec --> Repos
    Reconcile --> Repos
    Repos --> DB
    Scheduler -. LIVE reconciliation only when enabled .-> Angel
```

### Main components

- `web/main.py` defines FastAPI routes, reads database-backed page data, wires the manual Watchlist evaluation service, and exposes scan/scheduler status controls.
- `web/templates/` contains Jinja2 pages. The Dashboard Watchlist is rendered from repository records; its page-size controls only hide/show already-rendered rows in the browser.
- `core/daily_scanner.py` selects and filters the discovery universe, fetches candles, builds results, and persists plans and Watchlist entries.
- `core/indicator_calculator.py`, `core/swing_entry_planner.py`, `core/confidence_scorer.py`, and `core/scan_result_builder.py` implement the current scan calculations.
- `core/watchlist_entry_service.py` validates approved plans and quotes, then invokes the PAPER entry executor and reconciler.
- `core/entry_executor.py` and `core/exit_executor.py` create persisted orders. In PAPER mode they record simulated fill details; accounting is applied by reconciliation.
- `core/order_reconciler.py` applies cumulative fill accounting, updates capital, finalizes fully closed trades, then advances the order status checkpoint.
- `core/trade_scheduler.py` owns scheduled work. `web/scheduler_control.py` creates and starts it only following an explicit scheduler start request.
- `repositories/` contains SQLite access for stocks, Watchlist, plans, trades, orders, settings/capital, and archived trade history.
- `providers/` contains NSE MCP, NiftyTerminal quote, and guarded Angel One integrations.

## End-to-end workflow

```mermaid
flowchart LR
    A[Active Nifty 500 stock master rows\nordered by symbol] --> C[Exclude WATCH / TRIGGERED\nand active trade symbols]
    C --> D[Fetch daily NSE candles\nthrough NSE MCP]
    D --> E[Indicators + EMA_SWING rules]
    E --> F{Qualifies?}
    F -- no --> G[Skip / record scan result]
    F -- yes --> H[Persist swing plan + Watchlist]
    H --> H2[New plan PLANNED; Watchlist row WATCH]
    H2 --> H3[Separate scheduler DecisionRunner\napproves plan and creates/updates READY trade]
    H3 --> I[Dashboard operator clicks\nCheck Entry Conditions]
    I --> J[All non-ARCHIVED Watchlist rows\nchecked, independent of pagination]
    J --> K{Approved, unexpired plan\nand valid quote?}
    K -- no / outside range --> L[WAITING or skipped;\nWatchlist retained]
    K -- yes --> M{E <= LTP <= E + ₹2?}
    M -- no --> L
    M -- yes --> N[PAPER order with persisted\nquantity, price, timestamp]
    N --> O[Reconcile same order ID]
    O --> P[Trade and capital fill ledgers]
    P --> Q[TradeMonitor + trailing stop]
    Q --> R{Exit signal?}
    R -- partial --> S[PAPER partial exit order]
    R -- full --> T[PAPER full exit order]
    S --> O
    T --> O
    O --> U{Fully exited?}
    U -- no --> Q
    U -- yes --> V[Idempotent TradeHistory archival]
```

### Daily Scanner

**IMPLEMENTED** in `DailyScanner._read_scan_universe()`, `_read_exclusions()`, `_filter_stocks()`, and `run()`:

- `StockRepository.get_active_nifty500_symbols()` reads active rows with `is_nifty500 = 1` directly from the existing Stock Master database. There is no first-100 cap or runtime CSV/JSON dependency. The scanner applies Watchlist and active-trade exclusions to all returned rows.
- Existing Watchlist symbols in `WATCH` or `TRIGGERED` status are excluded. `ARCHIVED` records are not excluded and can be discovered again.
- Symbols with active trades are excluded by `TradeRepository.fetch_active_trades()`.
- Daily candles are requested from a start date approximately 400 calendar days before the current Asia/Kolkata date through the current date. `IndicatorCalculator.calculate()` requires at least 200 candles. Separately, `SwingEntryPlanner` uses the most recent 10 candles to derive support; this 10-candle planning lookback does not replace the 200-candle indicator minimum.
- For a qualifying result, `SwingPlanRepository.save_plan()` persists the plan and `WatchlistRepository.upsert()` inserts or refreshes the Watchlist record. The same symbol is not rediscovered while it remains `WATCH`/`TRIGGERED` or has an active trade.
- The scanner also generates PDF/CSV scan output and can email generated attachments when email configuration is enabled. Reporting/email failures are tracked separately from scan completion.

### From manual scan to a READY trade

The manual scan endpoint `POST /api/scan/start` calls `WebScanController.start()`, which starts a background thread that runs `DailyScanner.run()`. **It does not invoke `DecisionRunner`**. A successful scan saves a new swing plan as `PLANNED` and upserts a Watchlist record as `WATCH`; an existing `PLANNED`/`HOLD` plan may be refreshed, while an existing `APPROVED`/`TRIGGERED` plan is protected by `SwingPlanRepository.save_plan()`. The scan alone does not create a `READY` trade.

`READY` trade creation/update belongs to the separate scheduled decision job: `TradeScheduler._process()` launches `_run_decision()` during 09:15–10:07 only after that scheduler instance has recorded its own daily scan as completed. `_run_decision()` runs `DecisionRunner`, which approves an eligible plan and saves or refreshes the linked `READY` trade. A scan started through the manual web endpoint does not set the scheduler's internal daily-scan completion marker and does not itself cause this decision job to run.

The Dashboard entry evaluator requires both a non-archived Watchlist row and an existing active trade in `READY` status linked to a currently approved, unexpired, latest approved plan. Therefore, the operator's manual Dashboard click does not turn a freshly scanned `PLANNED` plan into a READY trade. Operationally, the decision job must already have created/updated the READY trade (for example, by running the scheduler through its scan and decision windows), or an appropriate READY trade must already exist. If that prerequisite is absent, the Watchlist row remains and evaluation returns a waiting/skipped result.

`MorningConfirmation` is separate from this dependency and from the Dashboard entry route. It is another scheduler job that iterates READY trades and calls `TradeRepository.mark_confirmed()`. That method only returns whether the trade is still READY; it does not change the trade status. The Dashboard route does not call `MorningConfirmation`, and confirmation neither authorizes, blocks, nor triggers manual entry evaluation.

### Existing indicators and strategy logic

The implemented strategy is `EMA_SWING`; the proposed 20-strategy research expansion is **PLANNED** only.

`IndicatorCalculator.calculate()` computes:

- EMA 20, EMA 50, and EMA 200.
- RSI with a 14-period calculation.
- ATR with a 14-period calculation.
- Current volume relative to the average of up to 20 preceding volume values.
- Boolean confirmations: `htf_trend` (`close > EMA200` and `EMA50 > EMA200`), `location` (`close >= EMA20`), RSI confirmation (`45 <= RSI <= 65`), and volume confirmation (`volume_ratio >= 1.3`).

`SwingEntryPlanner.create_plan()` uses the latest close as entry, rejects entries below `MIN_ENTRY_PRICE`, takes support from the lowest low of the most recent 10 candles, applies `SL_BUFFER_PCT` below support, and sets target to entry plus two times the entry-to-stop risk. The current plan is long/BUY, `EMA_SWING`, market order type, and CNC product type.

`ConfidenceScorer` scores trend (2), location (2), RSI (1), volume (2), and risk/reward (1), for a raw maximum of 8 normalized to 0–10. The result builder requires `MIN_SCAN_CONFIDENCE` and the planner's reward/risk is 2.0. `DecisionEngine` then checks BUY-only direction, confidence, valid price levels, active-trade duplication, position sizing, capital limits, and per-trade risk before creating/updating a `READY` trade.

Quantity is constrained by repository settings and capital utilization. The risk manager applies `RISK_PERCENT` against `SWING_CAPITAL`; both sizing and risk validation require quantities divisible into four equal exit stages. Exact account settings are stored in SQLite, so the configured constants are not the sole source of actual size.

## Providers and external services

| Provider | Responsibility | Status and boundary |
| --- | --- | --- |
| `NSEMCPClient` / `NSEHistoricalProvider` | Calls the NSE MCP `bhavcopy` server and `get_stock_history`, paginates monthly history, and normalizes EQ candles. | IMPLEMENTED; network/server availability is external. |
| `NSEQuoteProvider` | Retrieves an NSE quote through `niftyterminal`'s raw quote URL helper, validates the upstream response symbol, and returns LTP. | Used by manual entry evaluation. Missing/mismatched quote identity fails closed. |
| `MarketDataProvider` | Legacy/current adapter using `NSEMarketProvider` for an NSE MCP LTP request. | Present in source; do not assume every screen uses it. |
| `AngelOneClient` | Loads credentials, logs in with SmartAPI/TOTP, and exposes order placement/logout. | LIVE scaffold, disabled by default. |
| `AngelOrderStatusProvider` | Finds a broker order in Angel One's order book and maps fill status/quantity/price. | Used for guarded LIVE reconciliation, not PAPER fill simulation. |
| `SymbolResolver` | Maps stock-master identity and broker token/trading-symbol fields for providers. | No independent stock-selection universe is created. |

NSE MCP uses the source-defined endpoint in `providers/nse_mcp_client.py`; no NSE API key is read there. `NSEQuoteProvider` imports `niftyterminal.api.stocks` directly. **Setup limitation:** neither `requirements.txt` nor `requirements-web.txt` declares a `niftyterminal` dependency or version. The import must be satisfied in the Python environment using the project's approved package source/version; this README cannot verify that package's distribution metadata or installation command.

## Configuration

### Trading constants

These are the source defaults in `config/trading_config.py`:

| Name | Default | Purpose |
| --- | ---: | --- |
| `PAPER_TRADE` | `True` | Selects the PAPER execution path. |
| `LIVE_TRADING_ENABLED` | `False` | LIVE order gate; disabled. |
| `DISABLE_NEW_TRADES` | `False` | Decision-engine new-trade gate. |
| `SWING_CAPITAL` | `10000` | Risk-budget basis. |
| `RISK_PERCENT` | `1.0` | Per-trade risk percentage. |
| `MAX_CAPITAL_UTILIZATION` | `0.60` | Swing capital utilization ceiling. |
| `MAX_OPEN_TRADES` | `5` | Decision risk limit. |
| `ENTRY_TOLERANCE` | `0.01` | General configured tolerance; manual Dashboard entry uses the separate service constant `2.0` (₹2). |
| `SL_BUFFER_PCT` | `0.0015` | Stop buffer beneath recent support. |
| `MIN_ENTRY_PRICE` | `120` | Scanner plan price floor. |
| `MIN_SCAN_CONFIDENCE` | `5` | Minimum normalized scan score. |
| `MIN_DAILY_CANDLES` | `200` | Minimum historical data length. |
| `EMA_FAST_PERIOD`, `EMA_MID_PERIOD`, `EMA_LONG_PERIOD` | `20`, `50`, `200` | EMA periods. |
| `SWING_PLAN_EXPIRY_DAYS` | `7` | Plan expiry period. |
| `REQUEST_DELAY_SEC`, `ERROR_COOLDOWN_SEC`, `SEARCH_DELAY`, `HISTORY_DELAY`, `RETRY_DELAY`, `MAX_RETRIES` | `1.2`, `5`, `0.35`, `0.50`, `1.5`, `3` | Request pacing/retry settings; not all are used by every provider. |
| `ALLOW_TRAILING_SL`, `TRAIL_START_R`, `TRAIL_ATR_MULTIPLE`, `SL_ON_CLOSE` | `True`, `1.0`, `1.5`, `True` | Stop management settings. |
| `PARTIAL_ENTRY_ENABLED`, `PARTIAL_ENTRY_QTY` | `True`, `1` | Declared partial-entry settings; current sizing/execution behavior should be checked before relying on them. |
| `ENABLE_PARTIAL_BOOKING`, `PARTIAL_BOOK_RR`, `PARTIAL_BOOK_PERCENT` | `True`, `1.0`, `0.5` | Declared partial-booking settings; the monitor currently applies its four-stage/legacy rules described below. |
| `HARD_EXIT_R_MULTIPLE` | `2.0` | Declared hard-exit setting. |
| `MORNING_CONFIRM_TIMES` | `09:16`, `09:21`, `09:26`, `09:31` | Confirmation schedule in Asia/Kolkata. |

The live Dashboard's manual entry service specifically uses `ENTRY_TOLERANCE = 2.0` on `WatchlistEntryService`; it is not sourced from the `ENTRY_TOLERANCE = 0.01` setting above.

### Environment variables

The following names are defined in configuration code. Defaults are shown; secret values are intentionally not included.

| Variable | Default / behavior |
| --- | --- |
| `APP_ENV` | `local` |
| `APP_HOST` | `127.0.0.1` |
| `APP_PORT` | `8000` |
| `APP_DEBUG` | `false` |
| `APP_SECRET_KEY` | Empty string |
| `APP_LOG_LEVEL` | `INFO` |
| `ANGEL_ONE_API_KEY`, `ANGEL_ONE_CLIENT_ID`, `ANGEL_ONE_PIN`, `ANGEL_ONE_TOTP_SECRET`, `ANGEL_ONE_ACCESS_TOKEN` | Empty unless set; environment values take precedence over `credentials.json`. |
| `EMAIL_ENABLED` | `false` |
| `EMAIL_HOST` | `smtp.gmail.com` |
| `EMAIL_PORT` | `587` |
| `EMAIL_USERNAME`, `EMAIL_PASSWORD` | Empty |
| `EMAIL_SENDER` | Defaults to `EMAIL_USERNAME` |
| `EMAIL_RECEIVERS` | Empty comma-separated list |
| `EMAIL_USE_TLS` | `true` |

`run_web.bat` currently starts Uvicorn with hard-coded `127.0.0.1:8000`; setting `APP_HOST` or `APP_PORT` does not change that batch command. Do not use the default local launcher as a public-facing deployment configuration. `config/settings.py` reads `APP_SECRET_KEY`, but the inspected FastAPI routes do not wire an authentication/session layer around it.

Angel One credentials may also be read from root `credentials.json` using the key names mapped in `config/broker_config.py`. Do not add credentials, tokens, PINs, TOTP secrets, or passwords to source control or documentation. `.gitignore` excludes `credentials.json` and `.env` files.

## SQLite data and repositories

Database paths are centralized in `config/paths.py` beneath `dbdata/`. The web pages assume these filenames:

| Database | Main table(s) | Repository / use |
| --- | --- | --- |
| `tradefriend_stocmaster.db` | `tradefriend_stocmaster` | `StockRepository`: active symbols, NSE/broker identity, stock master. |
| `tradefriend_algo.db` | `tradefriend_watchlist`, `swing_trade_plans` | `WatchlistRepository` and `SwingPlanRepository`: discovery records, plan state and expiry. |
| `tradefriend_trades.db` | `tradefriend_trades`, `tradefriend_applied_order_fills` | `TradeRepository`: READY/active trades, fills and trade accounting idempotency. |
| `tradefriend_orders.db` | `tradefriend_orders` | `OrderRepository`: broker/PAPER order records and persisted PAPER fill fields. |
| `tradefriend_order_audit.db` | `tradefriend_order_audit` | `OrderRepository`: submission/audit payloads and exit reason lookup. |
| `tradefriend_settings.db` | `tradefriend_settings`, `tradefriend_order_capital` | `SettingsRepository`: capital settings and order-level capital fill ledger. |
| `tradefriend_trade_history.db` | `tradefriend_trade_history` | `TradeHistoryRepository`: archived completed trades; `source_trade_id` prevents duplicate archival. |

Other paths (`tradefriend_broker_trades.db`, `tradefriend_dhan_instrument.db`, `tradefriend_order_config.db`, and `tradefriend_realized_pnl.db`) are also declared in `config/paths.py`; some are legacy or used for display/configuration. Their presence in path configuration does not mean every workflow writes to them.

Repositories validate expected tables and use SQLite connections. The Dashboard helper `db_rows()` opens page queries read-only. Order/trade repositories have write paths for execution and accounting. Keep the project directory writable for application state; do not manually edit production database rows while the application is running.

## PAPER execution, reconciliation, and accounting

### Manual entry

The Dashboard button posts to `POST /api/watchlist/evaluate-entries`. `WatchlistEntryService.evaluate()`:

1. Refuses the operation unless `PAPER_TRADE` is enabled and serializes overlapping evaluation calls with a process-local lock.
2. Reads every non-`ARCHIVED` Watchlist record. Pagination does not limit evaluation.
3. Finds an active/READY trade for each symbol and requires a current approved, unexpired plan whose ID is the latest approved plan for that symbol.
4. Validates a positive LTP from `NSEQuoteProvider`. That provider requires the upstream quote response to explicitly identify the same normalized symbol; missing, empty, `UNKNOWN`, or mismatched identities are rejected.
5. For a `READY` BUY trade, allows execution only when `planned_entry <= LTP <= planned_entry + 2.0`, inclusive.
6. Passes the retrieved LTP to `EntryExecutor.execute(..., paper_fill_price=ltp)`. The created PAPER order stores `paper_fill_qty`, `paper_fill_price`, and `paper_fill_at`, initially with pending order accounting fields.
7. Reconciles the returned order ID. If immediate reconciliation fails, the trade/order remains recoverable; later evaluation uses that existing pending PAPER ENTRY order and its persisted fill fields. It does not create a replacement order for an `ENTRY_IN_PROGRESS` trade.

Outside-range candidates return `WAITING`; missing/invalid plan or status conditions return skip/manual-review style results. These records are not removed from the Watchlist. `OPEN`/`PARTIAL` trades without pending PAPER entry orders return `ALREADY_ACTIVE`.

### Fill and capital accounting

`OrderReconciler.reconcile_order()` applies cumulative trade accounting first, cumulative capital accounting second, finalization for fully closed exits third, and the order-status checkpoint last. `tradefriend_applied_order_fills` and `tradefriend_order_capital` are order-ID keyed cumulative ledgers. A retry computes the difference from prior cumulative values instead of applying the same full fill again. This allows retries after a failure between accounting checkpoints.

PAPER entry orders and newly created PAPER exits carry the simulated fill quantity/price/time so recovery can reuse the original order ID and fill. PAPER orders are fetched independently from LIVE order reconciliation. The Dashboard workflow does not call the Angel One order API.

### Exits and finalization

`TradeMonitor` retrieves NSE LTP for `OPEN`/`PARTIAL` trades, checks stop/target levels, and uses `TrailingStopManager` to move stops only when the candidate improves protection. For a four-stage position (`initial_qty >= 4` and divisible by four), each partial order sells exactly `initial_qty / 4` shares. The stages trigger when favorable price movement reaches 25%, 50%, and 75% of the entry-to-target distance. These percentages describe **target-distance progress**, while each booking quantity is one quarter of the original shares:

| Completed stage before check | Trigger | Shares sold at that stage | Cumulative shares booked |
| --- | --- | ---: | ---: |
| 0 | 25% of entry-to-target distance | 25% of initial quantity | 25% |
| 1 | 50% of entry-to-target distance | 25% of initial quantity | 50% |
| 2 | 75% of entry-to-target distance | 25% of initial quantity | 75% |
| Remaining position | Full target reached (100% of distance) | Remaining 25% | 100% |

For the scanner's 2R target, those partial triggers correspond to favorable moves of 0.5R, 1R, and 1.5R; full target is 2R. A full target hit has priority over a partial booking if LTP has already reached the target. For BUY trades, an initial/current stop hit closes the remaining amount. After the first partial, the protective stop can move to entry; after the second, it can move to entry + 1R. Later trailing uses the existing RUNNER/ATR rules when enabled and valid ATR is present. The stop reason depends on completed stages (initial, breakeven, profit-lock, trailing). Legacy positions that are not divisible by four retain a one-time partial booking at the risk-distance/target-distance progress ratio (1R for a 2R target), with quantity approximately half the remaining shares; the rest exits on target or stop. Partial and full exits are reconciled through the same order reconciliation path.

After a trade is fully exited (`EXITED`, zero remaining quantity), `TradeFinalizer` archives it. History rows use `source_trade_id` idempotency, and capital release is handled by the order-level capital fill ledger rather than by history archival.

### Recovery limitations and manual review

- **Legacy pending exit orders:** older PAPER EXIT orders may not have complete `paper_fill_qty`/`paper_fill_price` fields. The scheduler does not guess fills; it reports manual review and does not manufacture a replacement for that trade.
- **Orphan pending PAPER EXIT:** if the trade reference is missing, invalid, or points to no matching trade, the scheduler continues safe reconciliation for other valid orders but blocks all new PAPER exit-order creation in that monitoring cycle. The orphan must be resolved by an operator; the application does not infer its trade or cancel/delete it.
- Multiple pending exit orders for one trade, invalid fills, or ledger inconsistencies are surfaced for review. The intended safeguard is to prevent duplicate orders/accounting while preserving the existing order ID on recovery.
- Database backups are not created automatically by this README or the application workflow. Back up SQLite files while the app is stopped or using a consistent SQLite backup procedure.

## LIVE execution and safeguards

`config/trading_config.py` sets `PAPER_TRADE = True` and `LIVE_TRADING_ENABLED = False`. Entry and exit executors check the PAPER path first; their LIVE path is guarded by `LIVE_TRADING_ENABLED`. The Dashboard manual Watchlist service also refuses to evaluate entries when PAPER mode is disabled. The web API reports `trading_execution_enabled: false`; configuration and broker pages are display-oriented.

LIVE support has source scaffolding for Angel One login, order placement, and broker order status. The scheduler's `_run_order_reconciliation()` returns disabled unless PAPER is off **and** `LIVE_TRADING_ENABLED` is true. This project documentation does not recommend enabling LIVE: the path is not enabled by default and was not live-verified. Do not enable LIVE by changing a flag without a separate review of credentials, order parameters, broker behavior, and operational controls.

## Dashboard pages and API

The main application is `web.main:app`.

| Page / endpoint | Method | Operation |
| --- | --- | --- |
| `/` | GET | Home overview and stock/capital summary. |
| `/dashboard` | GET | Active trades, recent history/summary, and all non-archived Watchlist records. |
| `/active-trades` | GET | Active OPEN/PARTIAL trades. |
| `/trade-history` | GET | Up to 500 archived trades. |
| `/order-history` | GET | Up to 500 orders; symbol is resolved through the trade relationship, with archived history fallback. |
| `/stock-master` | GET | Up to 1,000 stock-master rows. |
| `/settings` | GET | Saved settings display. |
| `/broker-config` | GET | Masked configuration status/display; secrets are not rendered. |
| `/system-status` | GET | Database file existence and system status. |
| `/scheduler` | GET | Scheduler controls/status and manual scan UI. |
| `/api/status` | GET | Process status and reported execution gate. |
| `/api/scheduler/status` | GET | Scheduler controller state. |
| `/api/scheduler/start` | POST | Explicitly starts the scheduler for this web process. |
| `/api/scheduler/stop` | POST | Stops the scheduler. |
| `/api/scan/start` | POST | Starts a manual initial scan in a background thread. |
| `/api/scan/status` | GET | Manual scan progress/result state. |
| `/api/watchlist/evaluate-entries` | POST | Evaluates all non-archived Watchlist records and may execute eligible PAPER entries. |

Watchlist pagination is client-side and defaults to 10 rows per page, with 10/25/50 options. It changes no database data and makes no scan request. The manual evaluation button is separate, disables itself during the request, and displays per-stock outcomes in the Dashboard.

**Dashboard presentation limitation:** the Watchlist is database-backed; the Dashboard's embedded Trade History section currently contains a static empty-state row. Use `/trade-history` for the actual persisted history table.

## Scheduler behavior

The scheduler is implemented in `core/trade_scheduler.py` and is constructed by `web/scheduler_control.py` only after a POST to `/api/scheduler/start`. There is no FastAPI startup hook that starts it. The scheduler is an in-process daemon thread; stopping or restarting the web process stops its in-memory schedule state. The scheduler controller prevents a second start after a stop in the same process and advises restarting the web server.

Times use `Asia/Kolkata` via `utils.trading_time`. The current scheduler logic is:

| Job | Window / cadence | Prerequisites |
| --- | --- | --- |
| Daily scan | 07:00–08:51, once per date | Weekday according to `is_trading_day`; scan eligible active Nifty 500 rows after exclusions. |
| Decision runner | 09:15–10:07 | Today's scan must have completed successfully. Evaluates active swing plans and creates/refreshes READY trade records, not orders. |
| Morning confirmation | Four configured slots at 09:16, 09:21, 09:26, 09:31; retries within five-minute slot if not scheduled | Weekday and READY trades. |
| PAPER trade monitoring | 09:15–15:30, every 30 seconds | `PAPER_TRADE` true and weekday. Reconciles pending PAPER exits and monitors open trades. |
| LIVE order reconciliation | Market window, 30-second slots | Only when PAPER is false and LIVE is explicitly enabled; disabled with current defaults. |
| EOD history report | 15:35–18:55, once per date | Reads archived trade history and generates a report; does not itself archive a trade. |

`is_trading_day()` currently excludes weekends but does **not** load an NSE exchange holiday calendar. While stopped, none of these jobs run; no automatic scan, decision, quote monitoring, reconciliation, or EOD report occurs. Manual HTTP actions remain available while the web server runs.

## Windows setup and operation

The repository's `requirements.txt` header identifies Python 3.14. Use a supported Python installation and Windows `py` launcher. From CMD:

```bat
cd /d C:\Project\TradeMadeEasy_Web
py -3.14 -m venv .venv
call .venv\Scripts\activate.bat
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
```

The source imports `niftyterminal`, which is not declared in the checked-in requirements files. Ensure the approved compatible package is installed before using quote-dependent operations; the repository does not provide a verified package version/pin. Do not put credentials in command history.

Launch using the checked-in CMD launcher:

```bat
cd /d C:\Project\TradeMadeEasy_Web
run_web.bat
```

`run_web.bat` starts Uvicorn on loopback `127.0.0.1:8000` and writes a timestamped log under `logs\`. Open:

```text
http://127.0.0.1:8000/
http://127.0.0.1:8000/dashboard
http://127.0.0.1:8000/scheduler
```

Use **Run Initial Scan** on the Scheduler page to start a scan manually. Use the Dashboard's **Check Entry Conditions & Execute Eligible Trades** button to evaluate the Watchlist and execute eligible PAPER entries. Scheduler start is a separate explicit control; leave it stopped unless its behavior is intended. Closing the terminal stops the local server.

The configured FastAPI/Uvicorn/Jinja dependencies are also listed in `requirements-web.txt`; `requirements.txt` includes those plus the existing core, data, broker, report, and desktop dependency set. Installing the full requirements may include packages not needed for the web-only UI.

## Consolidated verification

`testpy/run_all_checks.py` is the consolidated verification script. It contains checks for core calculations, NSE historical response handling, quote-symbol validation, repositories, scan exclusions, PAPER execution/recovery, trade monitoring, reconciliation, capital idempotency, and trade-history finalization. External NSE checks are opt-in through `RUN_NSE_LIVE_TEST=1` and `RUN_NSE_STOCK_MASTER_TEST=1`; otherwise they are reported as skipped.

The **last recorded consolidated run** reported **56 passed, 0 failed**, with two expected skips: the NSE live test and the NSE stock-master test. This is a previously recorded result, not a test run performed while updating this README. The separate `tests/` directory contains pytest-style module tests; that batch file does not run pytest.

From CMD, the checked-in batch file is:

```bat
cd /d C:\Project\TradeMadeEasy_Web
run_checks.bat
```

`run_checks.bat` invokes `python testpy\run_all_checks.py`, writes output to `testlog\run_all_checks.txt`, then opens the log in Notepad. To invoke the same script directly:

```bat
python testpy\run_all_checks.py
```

The separate `tests/` directory contains pytest-style module tests. The `run_checks.bat` file does not run pytest; use the project's installed pytest tooling separately if those tests are required. **Verification pending:** no tests were run as part of this README correction; the recorded result above may not describe the current working tree.

## Troubleshooting

| Symptom | Checks |
| --- | --- |
| `ModuleNotFoundError: niftyterminal` | Install the approved package/version in the active venv; it is imported by `providers/nse_quote_provider.py` but absent from both requirements files. |
| Quote rejected for symbol identity | Confirm the requested symbol exists in NSE's returned `equityResponse[0].metaData.symbol`. Missing/empty/UNKNOWN/mismatched identities intentionally fail closed. |
| Scan cannot connect or historical data is incomplete | Check network access to the configured NSE MCP endpoint, response status/pagination, and whether 200 valid EQ candles are available. |
| No Watchlist rows | Confirm `dbdata\tradefriend_algo.db` has `tradefriend_watchlist` records and the Stock Master has active Nifty 500 members. Dashboard excludes ARCHIVED records. Scanning excludes WATCH/TRIGGERED and active trades. |
| Entry evaluation returns WAITING | Verify that a current approved, unexpired plan and READY trade exist and that the live quote is within the inclusive planned entry to planned entry + ₹2 range. |
| Entry is pending reconciliation | Inspect the existing PAPER entry order and its persisted fill quantity/price; retry evaluation to recover the same order. Missing/ambiguous/incomplete fills require review. |
| Exit recovery reports manual review | Inspect the existing pending PAPER EXIT, its trade relationship, persisted fill details, and order-ID ledgers. Do not create a replacement order or infer an orphan relationship. |
| Scheduler says stopped | This is expected after server startup. Start it explicitly from the Scheduler page/API only when intended. Verify weekday/time window; exchange holidays are not currently modeled. |
| Startup says database table is missing | Confirm the existing expected SQLite files/tables are present under `dbdata\`; repositories validate their tables rather than silently creating a complete application database set. |
| Email report fails | Check `EMAIL_ENABLED` and the required SMTP variables. Email is disabled by default. |

## Development roadmap

### PLANNED

- Expand the existing research engine to a 20-strategy research suite. This is **not implemented** and is not used by the current `EMA_SWING` scanner.
- Improve historical and exchange-calendar validation, especially NSE holiday handling.
- Add operator tooling for reviewing and resolving incomplete or orphan legacy PAPER orders with explicit audit history.
- Declare and pin the NiftyTerminal quote dependency through an approved dependency source.
- Expand end-to-end operational verification for the manual and scheduler workflows without enabling LIVE execution.

### IMPLEMENTED foundation

- Local FastAPI pages, SQLite repositories, scan progress, manual Watchlist evaluation, PAPER order creation/reconciliation, order/history views, and guarded scheduler/LIVE code paths.

### VERIFICATION PENDING

- Live NSE MCP and NiftyTerminal availability, provider compatibility with current upstream responses, all external email/broker integrations, and full consolidated test status must be verified in the intended Windows environment. LIVE behavior remains disabled and should remain so until separately reviewed.

## Repository map

```text
config/          Configuration constants, environment readers, and DB paths
core/            Scanner, strategy, decision, execution, monitoring, scheduler
providers/       NSE MCP, NSE quote, symbol resolution, Angel One adapters
repositories/    SQLite persistence and accounting
services/        Historical data and email services
web/             FastAPI app, controllers, templates, static assets
reports/         PDF/CSV report generation
dbdata/          Runtime SQLite data; Stock Master is the scanner source of truth
testpy/          Consolidated check runner and its existing test fixtures
tests/           Separate pytest-style unit test modules
run_web.bat      Windows local web launcher
run_checks.bat   Consolidated check launcher
```
