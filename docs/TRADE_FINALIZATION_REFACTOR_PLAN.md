# Trade Finalization Refactor — Proposed Changes

**Project:** TradeMadeEasy_Web  
**Scope:** Trade exit finalization, accounting, reconciliation, and history  
**Status:** Proposed implementation plan

## 1. Proposed changes

### 1.1 TradeRepository

- Track cumulative exit proceeds.
- Persist the final exit reason and closure timestamp.
- Calculate the actual average exit price from executed fills.
- Preserve existing per-order fill idempotency.

### 1.2 OrderReconciler

- Reconcile broker fills.
- Apply capital adjustments exactly once through `apply_order_capital_fill()`.
- Invoke `TradeFinalizer` after a confirmed full exit.
- Update the order reconciliation checkpoint only after successful finalization.

### 1.3 TradeFinalizer

- Archive completed trades only.
- Remove duplicate capital crediting.
- Preserve idempotent history archival.

### 1.4 TradeHistoryRepository

- Add actual exit proceeds and realized P&L.
- Preserve the unique `source_trade_id` constraint.

### 1.5 TradeScheduler

- Inject the finalizer at both existing reconciler construction points.
- Preserve PAPER and LIVE separation.

## 2. Database migration and data safety

Existing database records must be preserved. Database changes must use **additive SQLite migrations only**.

- Add required columns without recreating tables.
- Do not drop, rename, or overwrite existing columns.
- Do not delete or rewrite existing trade, order, audit, or history records.
- Preserve existing idempotency constraints and fill ledgers.

**No table recreation or destructive migration is permitted.**

## 3. Scope restriction

The refactor is limited to the trade exit finalization flow.

Do not modify:

- Daily scanner
- Entry execution
- Trade monitoring
- Watchlist
- Strategy or decision logic
- Unrelated scheduler logic
- Unrelated UI or dashboard functionality

Preserve the existing PAPER and LIVE execution boundaries.

## 4. Verification requirements

After implementation:

- Run the existing central test runner.
- Verify repeated cumulative fills do not duplicate trade accounting or capital adjustments.
- Verify partial exits do not archive a trade.
- Verify a full exit creates only one history record.
- Verify finalization retries do not duplicate accounting, capital, or history.
- Verify PAPER tests do not call LIVE broker order APIs.
- Never submit a real LIVE order as part of testing.

## 5. Implementation status

This document records the proposed scope and implementation rules. It does not claim that the code changes, migrations, or tests have already been completed.
