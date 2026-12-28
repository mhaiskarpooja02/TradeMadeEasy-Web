# TradeMadeEasy_Web — Workflow State-Transition Proposal

**Status:** Proposal only; no source, schema, configuration, or data changes made.

## Design boundary

The current system correctly separates orchestration from business lifecycle:

- Scan/DecisionRunner orchestration belongs to `WebScanController` and
  `tradefriend_workflow_runs`.
- Plan and Watchlist statuses remain in their repositories.
- Entry, position, order, reconciliation, and history statuses remain in
  their existing trade/order repositories.
- Scheduler and monitor controls are independent operational processes.

Do not combine the entire trading lifecycle into one global status. Multiple
trades may progress independently, and a scan-run status cannot truthfully
represent every order or position. The proposal below normalizes only the
Initial Scan → DecisionRunner run state; keep business entities authoritative
in their existing domains.

## Proposed orchestration model

Introduce one versioned `workflow_state` for the persisted scan/decision run:

| `workflow_state` | Meaning | Allowed next state |
|---|---|---|
| `IDLE` | No active run exists. | `SCAN_RUNNING` |
| `SCAN_RUNNING` | Stage 1 is processing the selected universe. | `DECISION_PENDING`, `SCAN_PARTIAL`, `SCAN_FAILED`, `SCAN_INTERRUPTED` |
| `DECISION_PENDING` | Scan loop completed and its persisted plan scope passed validation. | `DECISION_RUNNING`, `SCAN_RUNNING` (new explicit run only) |
| `DECISION_RUNNING` | DecisionRunner is processing the stored plan IDs. | `DECISION_COMPLETED`, `DECISION_PARTIAL`, `DECISION_FAILED` |
| `DECISION_PARTIAL` | Some per-plan outcomes failed or could not be confirmed; retry is permitted after reconciliation. | `DECISION_RUNNING`, `SCAN_RUNNING` (new run only after explicit operator choice) |
| `DECISION_FAILED` | Decision processing failed; completed scan data is retained. | `DECISION_RUNNING`, `SCAN_RUNNING` (new explicit run) |
| `DECISION_COMPLETED` | Every requested plan ID has a durable, valid outcome. | `SCAN_RUNNING` (new explicit run) |
| `SCAN_PARTIAL` | Scan loop ended with scan-level errors; valid persisted plans may still be eligible. | `DECISION_PENDING` only if full loop and scope validation pass; otherwise `SCAN_FAILED` |
| `SCAN_FAILED` | Scan could not produce a complete, trustworthy scope. | `SCAN_RUNNING` |
| `SCAN_INTERRUPTED` | Process stopped before scan-loop completion. | `SCAN_RUNNING` |

Keep `scan_outcome` (`COMPLETED`, `PARTIAL`, `FAILED`, `INTERRUPTED`) as
separate scan-quality/result data, not a competing orchestration state.
Progress (`processed`, `total`), qualified counts, errors, and timestamps are
telemetry. `decision_eligible` should be derived from validated persisted
scope at the point of use, not treated as a durable authorization flag.

### Transition table and required guards

| From → To | Trigger and guards | Persisted evidence / failure behavior |
|---|---|---|
| `IDLE → SCAN_RUNNING` | Explicit Initial Scan action; no active operation. | Persist run ID and start time before starting worker. Startup never triggers this transition. |
| `SCAN_RUNNING → DECISION_PENDING` | Scanner loop completed; counts reconcile; result count matches qualified count; every symbol and positive unique plan ID is valid; stored plan/symbol and Watchlist checks pass. | Persist scan result and exact plan-ID scope atomically before decision processing. |
| `SCAN_RUNNING → SCAN_PARTIAL` | Scanner returns PARTIAL and completed the full processing loop. | Preserve scan errors and valid results. Transition to `DECISION_PENDING` only if the entire persisted scope validates. |
| `SCAN_RUNNING → SCAN_FAILED / SCAN_INTERRUPTED` | Scanner exception, incomplete progress, invalid result shape, or application restart before loop completion. | Preserve diagnostics and results for inspection; do not launch DecisionRunner. Explicit new scan is required. |
| `DECISION_PENDING → DECISION_RUNNING` | Automatic handoff after a validated new scan, or explicit Retry DecisionRunner action after revalidating the persisted IDs against current plan/Watchlist records. | Record attempt ID/start time and exact inputs. Never rescan for a decision-only retry. |
| `DECISION_RUNNING → DECISION_COMPLETED` | Runner response has a recognized status; `processed` equals requested unique ID count; each requested ID has exactly one valid outcome; durable plan/trade state is consistent. | Persist summary and completion time. Otherwise completion is not allowed. |
| `DECISION_RUNNING → DECISION_PARTIAL` | Some IDs have explicit outcomes but at least one failed, is missing, or is unconfirmed. | Preserve successful per-plan outcomes; retry only after idempotent reconciliation and revalidation. |
| `DECISION_RUNNING → DECISION_FAILED` | Runner throws, returns invalid shape/status, or systemic persistence/reconciliation failure occurs. | Keep the scan checkpoint and IDs. Surface error; allow explicit retry only after recovery checks. |
| `DECISION_PARTIAL / DECISION_FAILED → DECISION_RUNNING` | Explicit operator retry; revalidate current plan scope and reconcile existing plan/trade links. | Reuse stored IDs. Existing approved/rejected/expired/linked-trade handling must remain idempotent. |
| Any terminal scan/decision state → `SCAN_RUNNING` | Operator explicitly requests a new scan; current run is not active and no unresolved operation is being discarded. | Create a new run ID; retain earlier run rows for history. |

Entry and later trade transitions remain separate, per trade:

- `READY → ENTRY_IN_PROGRESS → OPEN/PARTIAL` on validated PAPER fills.
- `READY → INVALID` only through the existing conditional invalidation rules.
- `OPEN/PARTIAL → EXITED` only when fully filled exits leave zero remaining quantity.
- Order states and reconciliation errors remain per order; capital changes are
  keyed to cumulative order fills; history finalization remains idempotent.

## Diagram

```mermaid
stateDiagram-v2
    [*] --> IDLE
    IDLE --> SCAN_RUNNING: explicit Initial Scan
    SCAN_RUNNING --> DECISION_PENDING: loop complete + scope validated
    SCAN_RUNNING --> SCAN_PARTIAL: full loop, scan errors
    SCAN_PARTIAL --> DECISION_PENDING: qualified scope validates
    SCAN_RUNNING --> SCAN_FAILED: invalid result / scan error
    SCAN_RUNNING --> SCAN_INTERRUPTED: restart before full loop
    SCAN_FAILED --> SCAN_RUNNING: explicit new scan
    SCAN_INTERRUPTED --> SCAN_RUNNING: explicit new scan
    DECISION_PENDING --> DECISION_RUNNING: explicit retry or validated handoff
    DECISION_RUNNING --> DECISION_COMPLETED: all IDs accounted for
    DECISION_RUNNING --> DECISION_PARTIAL: some IDs fail / unconfirmed
    DECISION_RUNNING --> DECISION_FAILED: invalid response / systemic error
    DECISION_PARTIAL --> DECISION_RUNNING: explicit retry after reconciliation
    DECISION_FAILED --> DECISION_RUNNING: explicit retry after recovery checks
    DECISION_COMPLETED --> SCAN_RUNNING: explicit new run
```

## Backward-compatible migration recommendations

1. Add a `state_version` to the JSON payload first. Keep the existing payload
   keys and database columns readable; do not immediately drop
   `status`, `scan_status`, `operation_status`, `decision_status`, or existing
   decision-scope fields.
2. Define one deterministic, idempotent mapper from old payloads to
   `workflow_state`:
   - completed/partial scan, complete loop, valid persisted IDs, and
     `decision_status=NOT_STARTED` → `DECISION_PENDING`;
   - completed/partial scan with `decision_status=RUNNING` at restore →
     `DECISION_FAILED` pending explicit reconciliation/retry;
   - running scan with incomplete loop → `SCAN_INTERRUPTED`;
   - `decision_status=COMPLETED` → `DECISION_COMPLETED` only if its summary
     accounts for every expected plan ID; otherwise map to
     `DECISION_PARTIAL` for review, never silently assume success;
   - missing/invalid scope → `SCAN_FAILED` or `DECISION_FAILED`, with original
     errors retained.
3. If any required legacy metadata field is absent, reconstruct the entire
   decision scope from the saved result payload, then verify every plan ID,
   symbol, and current Watchlist association. Preserve the original scan
   status, scan errors, timestamps, and decision result. Never infer IDs from
   the current Watchlist alone.
4. Deploy readers that understand both versions before writing the new
   version. During a compatibility period, dual-write old fields from the
   new state in the same repository transaction. Do not let old readers
   overwrite a newer state.
5. Backfill in bounded, idempotent batches with a dry-run report and
   before/after counts. Preserve original payload JSON or a backup until
   read-only reconciliation confirms the mapping.
6. Keep the existing run ID and stage. Do not change Watchlist, plan, trade,
   order, capital, scheduler, or monitor state as part of this migration.
7. After all readers are verified, make the new state authoritative; remove
   duplicate/derived fields only in a separate, reviewed migration. The
   schema columns currently written alongside payload JSON are not consumed
   by `fetch_latest_run()`, so preserve them until all consumers are checked.

## Status fields that should remain separate

* `scan_outcome` / scan diagnostics: completeness and data-quality facts.
* `workflow_state`: orchestration control state.
* Plan status: decision outcome and expiry.
* Watchlist status: operator-facing WATCH/APPROVED/ARCHIVED state.
* Trade status: position/entry lifecycle.
* Order status and reconciliation metadata: execution/fill lifecycle.
* Scheduler/monitor state: process controls and health; never imply a trade
  status.

This proposal does not authorize implementation or change any trading rule.
