# TradeMadeEasy_Web — Simplified Workflow Gap Analysis

**Evaluation date:** 2026-12-25
**Mode:** Read-only. No application, scheduler, scanner, monitor, tests, broker, or order workflow was run.

## Executive summary

The project already has the main components needed for the agreed workflow:

- `DailyScanner` performs the Nifty 500 scan, computes indicators and confidence, persists qualifying swing-plan values, and upserts Watchlist records.
- `DecisionRunner` reads persisted plans, applies plan/expiry, capital, position-size, risk, and active-trade checks, and creates READY trade records through an idempotent repository path. It does **not** fetch historical data or recalculate indicators.
- The manual Entry Evaluation endpoint uses `WatchlistEntryService`, `EntryExecutor`, and `OrderReconciler`.
- READY entry monitoring and OPEN/PARTIAL exit monitoring are separate implementations, combined by a PAPER-only monitor controller.

The principal mismatches are status semantics and two missing lifecycle features:

1. Approved decisions set the Watchlist status to `TRIGGERED`, not `APPROVED`; the Watchlist schema does not persist a decision reason.
2. READY monitoring blocks expired plans but does not invalidate their READY trades, and it does not invalidate a READY trade when LTP falls below its planned stop loss.
3. There is no safe, preview-and-confirm manual cleanup flow. The existing bulk-delete method is not suitable for the requested rules.

The existing trade, order, scan, and monitoring components should be retained. The smallest correction set is described below; no implementation was started.

## Current architecture

```text
DailyScanner
  -> active Nifty 500 universe + Watchlist/active-trade exclusions
  -> NSE daily candles -> indicators -> ScanResultBuilder/confidence threshold
  -> SwingPlanRepository.save_plan
  -> WatchlistRepository.upsert (WATCH)

WebScanController / scheduled scan
  -> DecisionRunner on a completed, in-scope scan
  -> persisted plans -> DecisionEngine -> PositionSizer/RiskManager
  -> TradeRepository.create_ready_trade_for_plan
  -> plan status + Watchlist status transition

Manual Watchlist Entry Evaluation
  -> WatchlistEntryService -> existing active trade and approved-plan validation
  -> NSE LTP + inclusive entry tolerance -> EntryExecutor -> OrderReconciler

Manual Trade Monitor
  -> PaperMonitorCycle
      -> existing OPEN/PARTIAL TradeMonitor and exit/reconciliation workflow
      -> ReadyTradeMonitor for READY trade entries and recovery
```

Relevant entry points are [DailyScanner.run](../../core/daily_scanner.py#L471), [DecisionRunner.run](../../core/decision_runner.py#L239), [WatchlistEntryService.evaluate](../../core/watchlist_entry_service.py#L1141), [ReadyTradeMonitor.run_cycle](../../core/ready_trade_monitor.py#L551), and [PaperMonitorCycle.run](../../core/paper_monitor_cycle.py#L28).

## Current versus required workflow

### Stage 1 — Initial Scan

| Requirement | Current implementation |
|---|---|
| Read active Nifty 500 universe | Implemented by `DailyScanner._read_scan_universe`; it selects the active constituent set and does not reduce the universe to a subset. |
| Exclude Watchlist and active-trade symbols | Implemented by `_read_exclusions` and `_filter_stocks`. Watchlist exclusion currently selects `WATCH` only; active trade exclusions come from TradeRepository. |
| Fetch NSE daily history and calculate indicators | Implemented in `DailyScanner.run`; candles are passed to `IndicatorCalculator` and are not written to the Watchlist or trade tables. |
| Apply existing swing setup and confidence threshold | Implemented by `ScanResultBuilder.build`, `SwingEntryPlanner`, and `ConfidenceScorer`. The configured minimum is `MIN_SCAN_CONFIDENCE`; the daily-candle minimum and EMA periods remain configured in `trading_config`. |
| Persist complete plan values and add only qualified symbols | Implemented by `SwingPlanRepository.save_plan` followed by `WatchlistRepository.upsert`. The saved plan has entry, SL, target, direction, expiry, RR and ATR; the candle series itself is transient. |
| Stage 1 Watchlist status is WATCH | Matches the agreed Stage 1 workflow. `upsert` inserts `WATCH` and refreshes non-TRIGGERED/non-ARCHIVED rows as `WATCH`. |

**Assessment:** Stage 1 is substantially correct and should be retained. No scanner, indicator, historical-provider, or strategy rewrite is justified by this evaluation.

### Stage 2 — Decision and Entry Eligibility

| Requirement | Current implementation |
|---|---|
| Consume persisted swing plans without repeating technical analysis | Implemented. `DecisionRunner.run` fetches plans by persisted IDs (or active plans); it does not call the historical provider, indicator calculator, or confidence scorer. |
| Plan validity and expiry | Implemented. The runner expires old plans and excludes expired/non-refreshable plans. Plan lookup excludes archived Watchlist records. |
| Capital, open-trade, sizing and risk checks | Implemented across `DecisionEngine.evaluate`, `PositionSizer.calculate`, `RiskManager.can_take_trade`, `DecisionRunner._approve_trade`, and TradeRepository. Maximum open trades, available/max capital, risk budget, affordable quantity, and active trades are checked. |
| Create READY trade only after approval | Implemented through `TradeRepository.create_ready_trade_for_plan`, which uses a transaction, checks existing plan-linked trades and blocks another active trade for the symbol. `EntryExecutor` separately claims READY → ENTRY_IN_PROGRESS atomically before PAPER order creation. |
| Decision reason and Watchlist status | Partially implemented. Reasons are returned in runner results and report output, but are not stored in `tradefriend_watchlist` or `swing_trade_plans`. Approved plans transition the Watchlist to `TRIGGERED`; HOLD/REJECTED transitions map it back to `WATCH`. |
| Avoid duplicate confidence processing | No confidence score is recomputed, but `DecisionEngine.evaluate` rechecks the persisted confidence against `MIN_SCAN_CONFIDENCE` after Stage 1 already applied that threshold. This is redundant validation, not a second technical score. |
| Keep Stage 2 separate from manual Entry Evaluation | Implemented as separate flows. The scan controller and scheduler invoke DecisionRunner; the Watchlist page’s POST endpoint invokes `WatchlistEntryService`. |

**Assessment:** DecisionRunner already follows the core persisted-plan/risk-sizing design. The material mismatch is Watchlist status vocabulary and the lack of durable per-plan decision reasons. The repeated confidence comparison is redundant; whether to remove it is a small behavioral decision, since retaining it provides a defensive check against old or externally inserted plans.

DecisionRunner also contains additional behavior to review before simplifying: a three-day “protection” rule and a special `Upper Band Expansion` rejection-to-HOLD rule. It applies a per-plan request delay despite making no historical-data request. These are not technical re-analysis, but they are additional decision policies and should not be removed without confirming they are no longer intended.

### Manual Entry Evaluation

The existing route is `POST /api/watchlist/evaluate-entries` in [web/main.py](../../web/main.py#L708). It delegates to [WatchlistEntryService](../../core/watchlist_entry_service.py#L442), which:

1. Reads non-archived Watchlist records and maps active trades by symbol.
2. Stops with WAITING when a Watchlist symbol has no active linked trade; quote retrieval is not attempted in that case.
3. Validates the linked trade and its associated latest, approved, valid, unexpired plan.
4. Fetches and validates the NSE quote and symbol.
5. Applies the existing inclusive entry range `planned_entry <= LTP <= planned_entry + ₹2`.
6. Uses `EntryExecutor` and `OrderReconciler` for PAPER entry submission and fill accounting.

This preserves the existing entry rules and reconciliation path. The no-trade early exit is expected under this architecture because DecisionRunner is responsible for creating the READY trade first. It would only be a defect if the agreed design changes to evaluate Watchlist opportunities before trade creation.

### Stage 3 — Trade Monitor

| Requirement | Current implementation |
|---|---|
| READY retracement monitoring | Implemented by `ReadyTradeMonitor`; it reads READY trades, validates the associated approved/unexpired plan, checks existing entry orders, retrieves NSE LTP, and waits unless the existing entry range matches. |
| PAPER execution and ambiguity recovery | Implemented using `EntryExecutor`, persisted PAPER fill details, and `OrderReconciler`. Existing orders are recovered or held for reconciliation instead of blindly resubmitted. |
| OPEN/PARTIAL position monitoring | Implemented separately by `TradeMonitor.monitor_open_trades` and `monitor_trade`. It calculates PnL/progress, manages initial/trailing stop and staged partial booking, and generates full-exit signals. The scheduler’s PAPER exit path uses `ExitExecutor` and reconciliation. |
| One independent manual control | Implemented by `WebTradeMonitorController` and the Trade Monitor UI. It is PAPER-gated, runs both components through `PaperMonitorCycle`, and does not start DailyScanner or DecisionRunner. Stop signals prevent future cycles while an in-progress cycle is allowed to finish. |
| Invalidate a READY opportunity below planned SL | Missing. READY monitoring only compares LTP with the entry range. LTP below planned entry returns WAITING; it does not compare the quote with the plan’s stop loss or invalidate the trade. |
| Invalidate a READY opportunity when plan expires | Partial. Plan validation blocks entry after expiry, but the monitor returns a blocked result and leaves the trade READY rather than applying the existing conditional READY → INVALID transition. |

`TradeRepository.invalidate_trade(trade_id, reason)` already conditionally changes READY to INVALID, but the reason is only logged, not persisted. A narrow READY-monitor change can reuse this method; it should not alter OPEN/PARTIAL exit behavior.

### Watchlist statuses and database shape

The read-only schema inspection found:

- `tradefriend_watchlist`: `symbol` primary key, `strategy`, `bias`, `score`, `scanned_on`, `status`; no status CHECK constraint, `plan_id`, decision reason, or status-transition timestamp.
- `swing_trade_plans`: persisted plan values, `status`, `expiry_date`, `created_on`, and `triggered_on`; no decision-reason field.
- `tradefriend_trades`: `swing_plan_id` and trade lifecycle status, including READY/ENTRY_IN_PROGRESS/OPEN/PARTIAL/INVALID in repository logic.
- `tradefriend_orders`: separate order status, broker/mode, fill and reconciliation fields.

The code currently uses Watchlist statuses `WATCH`, `TRIGGERED`, and `ARCHIVED`; the shared plan/trade enums define their own lifecycle values. The agreed `APPROVED` Watchlist status is not the current approved-decision value. Also clarify whether Watchlist `READY` is intended as a distinct opportunity state: TradeRepository already owns a READY trade lifecycle. Keeping the trade state in TradeRepository and avoiding a duplicate Watchlist lifecycle is the simplest separation; if Watchlist READY is required, its meaning and transition must be defined independently.

## Existing code to retain

- [DailyScanner](../../core/daily_scanner.py): universe, exclusions, candle processing, result qualification, persistence, reports.
- [ScanResultBuilder](../../core/scan_result_builder.py), [IndicatorCalculator](../../core/indicator_calculator.py), and the existing confidence/entry planners.
- [DecisionEngine](../../core/decision_engine.py), [PositionSizer](../../core/position_sizer.py), and [RiskManager](../../core/risk_manager.py).
- [TradeRepository](../../repositories/trade_repository.py): atomic READY trade creation, active-trade checks, entry claim/restore, invalidation, and fill accounting.
- [WatchlistEntryService](../../core/watchlist_entry_service.py), [EntryExecutor](../../core/entry_executor.py), and [OrderReconciler](../../core/order_reconciler.py).
- [ReadyTradeMonitor](../../core/ready_trade_monitor.py), [TradeMonitor](../../core/trade_monitor.py), [PaperMonitorCycle](../../core/paper_monitor_cycle.py), and [WebTradeMonitorController](../../web/monitor_control.py).
- Current PAPER-only checks, order audit, finalization, and recovery logic.

## Manual Watchlist cleanup

There is no “Clean Expired Records” UI/API, preview, confirmation, or per-row eligibility service. `WatchlistRepository.delete_untriggered_older_than(cutoff)` is a broad delete based only on `scanned_on` and `status != 'TRIGGERED'`. It does not implement the 3/10-day status-specific rules, LTP-below-SL rule, active OPEN/PARTIAL protection, pending-order protection, or a preview/confirmation step. It is not safe to reuse as-is.

The existing repositories can support a narrowly scoped cleanup flow: inspect Watchlist rows, resolve the latest plan by symbol, check active trades and related orders, and use the existing NSE quote provider for the below-SL rule. Preview must be read-only; confirmation must recheck eligibility atomically and delete only Watchlist rows (not trade/history/order/audit records). The stale-age basis for APPROVED/READY needs confirmation because the schema has `scanned_on`, but no approval/status-change timestamp.

## Minimum changes genuinely required

1. **Use agreed Watchlist decision vocabulary and persist decision reason.**
   - Update `SwingPlanRepository.mark_decision_and_watchlist` so approval maps to the agreed Watchlist status rather than `TRIGGERED`; preserve `WATCH`/`ARCHIVED` behavior.
   - Decide whether decision reason belongs in a Watchlist column, plan column, or existing workflow-run result. Current schema does not persist it on the Watchlist/plan row.
   - Review `WatchlistRepository.upsert` and `get_all_symbols` so refresh and Nifty 500 exclusions preserve/include the selected statuses without reprocessing approved opportunities.
   - Files: [repositories/swing_plan_repository.py](../../repositories/swing_plan_repository.py), [repositories/watchlist_repository.py](../../repositories/watchlist_repository.py), possibly a schema-initialization/migration location.

2. **Keep DecisionRunner limited to persisted-plan decisions.**
   - It already avoids historical analysis and score recomputation. Consider removing only the redundant confidence threshold recheck in `DecisionEngine.evaluate` if Stage 1 is the authoritative gate.
   - Keep plan integrity, BUY-only validation, active-trade protection, risk sizing, and atomic trade creation. Review the additional protection/special-strategy branches separately rather than silently changing them.
   - Files if the decision policy is changed: [core/decision_engine.py](../../core/decision_engine.py), [core/decision_runner.py](../../core/decision_runner.py). No scanner changes are indicated.

3. **Complete READY invalidation.**
   - In `ReadyTradeMonitor._process_ready_trade`, after validating the plan and obtaining a valid quote, detect LTP below the plan’s SL and call the existing conditional `TradeRepository.invalidate_trade`.
   - On an expired plan, invalidate the READY trade using the same conditional transition rather than repeatedly returning BLOCKED. Confirm whether invalidation should also update the Watchlist status; do not make Watchlist the trade-lifecycle source of truth.
   - Persist an invalidation reason only if the product needs it beyond logs; current method accepts a reason but does not store it.
   - Files: [core/ready_trade_monitor.py](../../core/ready_trade_monitor.py), [repositories/trade_repository.py](../../repositories/trade_repository.py), and optionally the trade schema initializer for a durable reason.

4. **Add manual cleanup preview and confirmation.**
   - Add a small cleanup service/repository query that classifies candidates per the approved age/SL rules and protects OPEN/PARTIAL trades and pending/reconciliation orders.
   - Add preview and confirm endpoints/UI to [web/main.py](../../web/main.py) and [web/templates/watchlist_entry.html](../../web/templates/watchlist_entry.html). Confirmation must revalidate candidates; never delete trade history or order/audit data.
   - Replace or constrain `WatchlistRepository.delete_untriggered_older_than`; it does not implement the requested safety rules.
   - Do not add a cleanup scheduler.

## Test coverage and test command

`testpy/run_all_checks.py` already contains focused coverage for scanner batches and exclusions, DecisionRunner scope/idempotency and scan orchestration, READY monitor price boundaries/invalid plans/order recovery, atomic EntryExecutor claiming, monitor lifecycle isolation, Watchlist Entry Evaluation, and Watchlist archive-status preservation.

Gaps relative to this workflow:

- Approval status mapping and durable decision-reason persistence.
- Verifying that DecisionRunner uses only persisted plan values and does not recalculate technical scores.
- READY invalidation at/below planned SL and on expiry, including ensuring OPEN/PARTIAL trades remain unaffected.
- Cleanup preview/confirmation, stale preview revalidation, and protection for active trades/pending orders.
- Confirming no automatic cleanup scheduler is introduced.

The project’s central test command is `python testpy\run_all_checks.py`. **It was not run for this read-only evaluation.**

## Risks and unresolved decisions

1. Define whether Watchlist `READY` is a distinct stock-opportunity status or whether READY belongs only to TradeRepository. Avoid maintaining two independent READY sources of truth.
2. Choose where decision reasons and READY invalidation reasons must persist. Current Watchlist and plan schemas have no reason columns.
3. Define the age timestamp for the 10-day APPROVED/READY cleanup rule: `scanned_on` is not a status-transition timestamp.
4. Confirm whether the DecisionRunner’s three-day protection rule and `Upper Band Expansion` HOLD exception remain part of the strategy.
5. The manual scan controller and full scheduler can both invoke DecisionRunner. Atomic trade creation prevents duplicate active trades, but duplicate reports/status attempts are still possible; confirm whether this orchestration is intentional before removing either path.
6. Cleanup preview can become stale between preview and confirmation; confirmation must recheck trade/order state and quote-dependent SL eligibility.

## Minimal implementation sequence after review

1. Agree on Watchlist status semantics and reason persistence.
2. Correct only the approved-status mapping and relevant Watchlist refresh/exclusion behavior.
3. Add READY SL/expiry invalidation using existing repository safeguards.
4. Implement manual cleanup preview and guarded confirmation.
5. Update/add focused cases in `testpy/run_all_checks.py`, then run the central suite after implementation is authorized.

