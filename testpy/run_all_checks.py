
import sys
import traceback
from pathlib import Path
import sqlite3
import tempfile
from pathlib import Path

import logging
from datetime import datetime, timedelta

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

passed = 0
failed = 0


def check(name, test):
    global passed, failed

    try:
        test()
        print(f"[PASS] {name}")
        passed += 1
    except Exception:
        print(f"[FAIL] {name}")
        traceback.print_exc()
        failed += 1


def test_angel_client():
    from providers.angel_client import AngelOneClient

    client = AngelOneClient()
    assert client.is_connected() is False


def test_market_data_provider():
    from unittest.mock import patch
    from providers.nse_quote_provider import NSEQuoteProvider

    provider = NSEQuoteProvider()

    fake_quote = {
        "equityResponse": [{
            "metaData": {
                "symbol": "RELIANCE",
                "closePrice": 1449.0,
            },
            "orderBook": {"lastPrice": 1450.50},
        }],
        "lastUpdateTime": "2026-12-23 10:30:00",
    }

    with patch.object(
        NSEQuoteProvider,
        "_fetch_quote",
        return_value=fake_quote,
    ) as fetch_quote:

        result = provider.get_ltp(
            exchange="NSE",
            trading_symbol="RELIANCE",
            symbol_token="2885",
        )

    assert result["ltp"] == 1450.50
    assert result["symbol"] == "RELIANCE"
    assert result["response_symbol"] == "RELIANCE"
    assert result["source"] == "NIFTYTERMINAL_NSE"
    assert result["retrieved_at"]
    assert result["exchange_timestamp"] == "2026-12-23 10:30:00"

    fetch_quote.assert_called_once_with("RELIANCE")

    # Unsupported exchange must be rejected.
    try:
        provider.get_ltp("BSE", "RELIANCE")
        raise AssertionError("Unsupported exchange was not rejected")
    except ValueError:
        pass

    # Empty symbol must be rejected.
    try:
        provider.get_ltp("NSE", "")
        raise AssertionError("Empty symbol was not rejected")
    except ValueError:
        pass

    print("NiftyTerminal LTP retrieval: OK")
    print("Quote source and timestamp: OK")
    print("Exchange validation: OK")
    print("Empty symbol validation: OK")


def test_nse_quote_symbol_validation():
    from unittest.mock import patch
    from providers.nse_quote_provider import NSEQuoteProvider

    provider = NSEQuoteProvider()

    # Database equity symbols normalize to the plain NSE trading symbol.
    with patch.object(
        NSEQuoteProvider,
        "_fetch_quote",
        return_value={
            "equityResponse": [{
                "metaData": {"symbol": "RELIANCE", "closePrice": 1449.0},
                "orderBook": {"lastPrice": 1450.50},
            }],
        },
    ) as fetch_quote:
        result = provider.get_ltp("NSE", "RELIANCE-EQ")

    assert result["ltp"] == 1450.50
    assert result["symbol"] == "RELIANCE-EQ"
    fetch_quote.assert_called_once_with("RELIANCE")

    invalid_quotes = (
        {"metaData": {"symbol": "TCS"}},
        {"metaData": {}},
        {"metaData": {"symbol": ""}},
        {"metaData": {"symbol": "UNKNOWN"}},
    )

    for invalid_quote in invalid_quotes:
        with patch.object(
            NSEQuoteProvider,
            "_fetch_quote",
            return_value={
                "equityResponse": [{
                    "metaData": invalid_quote["metaData"],
                    "orderBook": {"lastPrice": 1450.50},
                }],
            },
        ):
            try:
                provider.get_ltp("NSE", "RELIANCE")
                raise AssertionError(
                    "Invalid response symbol was accepted: "
                    f"{invalid_quote['metaData'].get('symbol')!r}"
                )
            except RuntimeError as exc:
                expected_error = (
                    "NSE quote response has no explicit upstream symbol."
                    if "symbol" not in invalid_quote["metaData"]
                    else "Quote symbol mismatch"
                )
                assert expected_error in str(exc)
                if invalid_quote["metaData"].get("symbol") == "TCS":
                    assert exc.requested_symbol == "RELIANCE"
                    assert exc.response_symbol == "TCS"


def test_trade_repository():
    from repositories.trade_repository import TradeRepository

    required = [
        "save_trade",
        "fetch_by_id",
        "fetch_ready_trades",
        "mark_confirmed",
        "promote_if_ready",
        "mark_partial_exit",
        "close_and_archive",
        "count_open_trades",
        "sum_open_position_value",
    ]

    for method in required:
        assert callable(getattr(TradeRepository, method, None)), (
            f"Missing method: {method}"
        )



def test_trade_repository_atr_persistence():
    from repositories.trade_repository import TradeRepository

    with tempfile.TemporaryDirectory() as temp_dir:
        db_path = Path(temp_dir) / "test_trades_atr.db"
        conn = sqlite3.connect(db_path)
        conn.execute("""
            CREATE TABLE tradefriend_trades (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                swing_plan_id INTEGER,
                symbol TEXT NOT NULL,
                side TEXT DEFAULT 'BUY',
                entry REAL,
                sl REAL NOT NULL,
                trailing_sl REAL,
                target REAL NOT NULL,
                qty INTEGER NOT NULL,
                initial_qty INTEGER NOT NULL,
                remaining_qty INTEGER NOT NULL,
                position_value REAL NOT NULL,
                risk_amount REAL,
                planned_entry REAL NOT NULL,
                first_entry_time TEXT,
                confidence REAL DEFAULT 0,
                status TEXT DEFAULT 'OPEN',
                hold_mode INTEGER DEFAULT 0,
                entry_day TEXT,
                created_on TEXT,
                updated_at TEXT
            )
        """)
        conn.execute("""
            INSERT INTO tradefriend_trades
                (symbol, sl, target, qty, initial_qty, remaining_qty,
                 position_value, planned_entry, status)
            VALUES ('OLD-EQ', 90, 120, 2, 2, 2, 200, 100, 'OPEN')
        """)
        conn.commit()
        conn.close()

        repo = TradeRepository(db_path)

        try:
            # Existing row is preserved and the migration is repeatable.
            old_trade = repo.fetch_by_id(1)
            assert old_trade["symbol"] == "OLD-EQ"
            assert old_trade["atr"] is None

            repo._ensure_atr_column()

            trade_id = repo.save_trade({
                "symbol": "NEW-EQ",
                "side": "BUY",
                "entry": 100,
                "sl": 95,
                "target": 110,
                "qty": 3,
                "initial_qty": 3,
                "remaining_qty": 3,
                "position_value": 300,
                "risk_amount": 15,
                "planned_entry": 100,
                "confidence": 8,
                "status": "READY",
                "atr": 2.75,
            })

            saved = repo.fetch_by_id(trade_id)
            assert saved["atr"] == 2.75
            assert saved["symbol"] == "NEW-EQ"

            assert repo.update_ready_trade(trade_id, {"atr": 3.25})
            assert repo.fetch_by_id(trade_id)["atr"] == 3.25
            assert repo.update_ready_trade(trade_id, {"atr": None}) is False
            assert repo.fetch_by_id(trade_id)["atr"] == 3.25

        finally:
            repo.close()


def test_morning_confirmation():
    from core.morning_confirmation import MorningConfirmation

    assert callable(MorningConfirmation.run)


def test_existing_core_imports():
    from core.risk_manager import RiskManager
    from core.decision_engine import DecisionEngine
    from core.decision_runner import DecisionRunner

    assert RiskManager
    assert DecisionEngine
    assert DecisionRunner


def test_risk_cap_100():
    from core.risk_manager import RiskManager

    class FakeSettingsRepository:
        def fetch(self):
            return {
                "available_swing_capital": 10000,
                "max_swing_capital": 10000,
                "max_per_trade_capital": 10000,
                "max_open_trades": 5,
            }

    class FakeTradeRepository:
        def count_open_trades(self, exclude_trade_id=None):
            return 0

        def sum_open_position_value(self, exclude_trade_id=None):
            return 0

    manager = RiskManager(FakeSettingsRepository())

    # ₹10 risk per share: maximum risk quantity = 10.
    # Four-way exit rule rounds quantity down to 8.
    allowed, message, quantity = manager.can_take_trade(
        trade_repo=FakeTradeRepository(),
        position_value=10000,
        entry_price=200,
        candidate_qty=50,
        stop_loss=190,
    )

    assert allowed is True, message
    assert quantity == 8, f"Expected 8 shares, received {quantity}"

    actual_risk = (200 - 190) * quantity

    assert actual_risk <= 100, (
        f"Risk exceeded ₹100: actual risk ₹{actual_risk}"
    )

    print("100 INR risk budget enforcement: OK")
    print(f"Maximum permitted quantity: {quantity}")
    print(f"Maximum calculated loss: INR {actual_risk}")

    # Tighter stop-loss: ₹5 risk per share.
    allowed, message, quantity = manager.can_take_trade(
        trade_repo=FakeTradeRepository(),
        position_value=10000,
        entry_price=200,
        candidate_qty=50,
        stop_loss=195,
    )

    assert allowed is True, message
    assert quantity == 20
    assert (200 - 195) * quantity <= 100

    print("Variable stop-loss risk calculation: OK")

def test_partial_exit_accounting():
    from repositories.trade_repository import TradeRepository

    with tempfile.TemporaryDirectory() as temp_dir:
        db_path = Path(temp_dir) / "test_partial_exit.db"

        conn = sqlite3.connect(db_path)
        conn.execute("""
            CREATE TABLE tradefriend_trades (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                swing_plan_id INTEGER,
                symbol TEXT NOT NULL,
                side TEXT DEFAULT 'BUY',
                entry REAL,
                sl REAL NOT NULL,
                trailing_sl REAL,
                target REAL NOT NULL,
                qty INTEGER NOT NULL,
                initial_qty INTEGER NOT NULL,
                remaining_qty INTEGER NOT NULL,
                position_value REAL NOT NULL,
                risk_amount REAL,
                planned_entry REAL NOT NULL,
                first_entry_time TEXT,
                confidence REAL DEFAULT 0,
                status TEXT DEFAULT 'OPEN',
                hold_mode INTEGER DEFAULT 0,
                entry_day TEXT,
                created_on TEXT,
                updated_at TEXT
            )
        """)

        conn.execute("""
            INSERT INTO tradefriend_trades (
                symbol, side, entry, sl, trailing_sl, target,
                qty, initial_qty, remaining_qty, position_value,
                planned_entry, status
            )
            VALUES (
                'TEST-EQ', 'BUY', 100, 95, 98, 110,
                5, 5, 5, 500, 100, 'OPEN'
            )
        """)
        conn.commit()
        conn.close()

        repo = TradeRepository(db_path)

        try:
            # Book 2 shares at 110.
            assert repo.mark_partial_exit(1, 3, 110)

            trade = repo.fetch_by_id(1)

            assert trade["sl"] == 95
            assert trade["trailing_sl"] == 98
            assert trade["remaining_qty"] == 3
            assert trade["partial_booked_qty"] == 2
            assert trade["realized_pnl"] == 20
            assert trade["status"] == "PARTIAL"
            assert trade["position_value"] == 300

            # Close remaining 3 shares at 105.
            assert repo.close_and_archive(1, 105)

            trade = repo.fetch_by_id(1)

            assert trade["status"] == "EXITED"
            assert trade["remaining_qty"] == 0
            assert trade["realized_pnl"] == 35

            # No second close should be accepted.
            assert repo.close_and_archive(1, 105) is False

        finally:
            repo.close()


def test_order_capital_accounting():
    import os
    import sqlite3
    import tempfile

    from repositories.settings_repository import SettingsRepository

    fd, db_path = tempfile.mkstemp(suffix=".db")
    os.close(fd)

    try:
        conn = sqlite3.connect(db_path)
        conn.execute(
            """
            CREATE TABLE tradefriend_settings (
                id INTEGER PRIMARY KEY,
                available_swing_capital REAL,
                updated_on TEXT
            )
            """
        )
        conn.execute(
            """
            INSERT INTO tradefriend_settings
                (id, available_swing_capital)
            VALUES (1, 10000)
            """
        )
        conn.commit()
        conn.close()

        repo = SettingsRepository.__new__(SettingsRepository)
        repo.db_path = db_path

        # 1. Initial partial entry: deduct 2 x 100.
        balance = repo.apply_order_capital_fill(
            101, "ENTRY", 2, 100
        )
        assert balance == 9800

        # 2. Same cumulative fill must not deduct again.
        balance = repo.apply_order_capital_fill(
            101, "ENTRY", 2, 100
        )
        assert balance == 9800

        # 3. Increased cumulative fill: deduct only the difference.
        # Total value is now 5 x 110 = 550.
        balance = repo.apply_order_capital_fill(
            101, "ENTRY", 5, 110
        )
        assert balance == 9450

        # 4. Partial exit credits 2 x 120.
        balance = repo.apply_order_capital_fill(
            102, "PARTIAL_EXIT", 2, 120
        )
        assert balance == 9690

        # 5. Repeated exit fill must not credit again.
        balance = repo.apply_order_capital_fill(
            102, "PARTIAL_EXIT", 2, 120
        )
        assert balance == 9690

        # 6. Insufficient capital must reject the debit.
        try:
            repo.apply_order_capital_fill(
                103, "ENTRY", 100, 200
            )
            raise AssertionError(
                "Insufficient capital was incorrectly accepted."
            )
        except RuntimeError:
            pass

        conn = sqlite3.connect(db_path)
        final_balance = conn.execute(
            """
            SELECT available_swing_capital
            FROM tradefriend_settings
            WHERE id = 1
            """
        ).fetchone()[0]
        conn.close()

        assert final_balance == 9690

        print("Initial entry deduction: OK")
        print("Duplicate entry fill protection: OK")
        print("Cumulative partial entry adjustment: OK")
        print("Partial exit capital credit: OK")
        print("Duplicate exit fill protection: OK")
        print("Insufficient capital rejection: OK")

    finally:
        if os.path.exists(db_path):
            os.remove(db_path)



def test_order_reconciler_capital_integration():
    import os
    import sqlite3
    import tempfile

    from unittest.mock import MagicMock
    from repositories.settings_repository import SettingsRepository
    from core.order_reconciler import OrderReconciler

    fd, db_path = tempfile.mkstemp(suffix=".db")
    os.close(fd)

    settings_repo = None

    try:
        conn = sqlite3.connect(db_path)
        conn.execute("""
            CREATE TABLE tradefriend_settings (
                id INTEGER PRIMARY KEY,
                available_swing_capital REAL,
                updated_on TEXT
            )
        """)
        conn.execute("""
            INSERT INTO tradefriend_settings
            (id, available_swing_capital)
            VALUES (1, 10000)
        """)
        conn.commit()
        conn.close()

        settings_repo = SettingsRepository(db_path=db_path)

        class FakeTradeRepository:
            def apply_entry_fill(self, **kwargs):
                return True

            def fetch_by_id(self, trade_id):
                return {
                    "id": trade_id,
                    "status": "OPEN",
                    "remaining_qty": 5,
                }

            def apply_exit_order_fill(self, **kwargs):
                return True

        class FakeOrderRepository:
            def __init__(self):
                self.fail_next_update = True

            def update_order_status(self, **kwargs):
                if self.fail_next_update:
                    self.fail_next_update = False
                    return False
                return True

            def fetch_by_id(self, trade_id):
                return None

            def update_reconciliation(self, **kwargs):
                return True

        response = {
            "status": "partially filled",
            "filled_qty": 2,
            "avg_price": 100,
        }

        def status_provider(order):
            return response.copy()

        order_repo = FakeOrderRepository()
        trade_finalizer = MagicMock()

        reconciler = OrderReconciler(
            order_repo=order_repo,
            trade_repo=FakeTradeRepository(),
            status_provider=status_provider,
            settings_repo=settings_repo,
            trade_finalizer=trade_finalizer,
        )

        entry_order = {
            "id": 101,
            "trade_id": 1,
            "leg_type": "ENTRY",
            "qty": 5,
            "filled_qty": 0,
            "recon_retry_count": 0,
        }

        # First attempt: capital is deducted, checkpoint fails.
        try:
            reconciler.reconcile_order(entry_order)
            raise AssertionError("Expected checkpoint failure.")
        except RuntimeError as exc:
            if "Could not update order" not in str(exc):
                raise

        balance = settings_repo.get_settings()[
            "available_swing_capital"
        ]
        assert round(float(balance), 2) == 9800.00

        # Retry the same cumulative fill: no duplicate deduction.
        reconciler.reconcile_order(entry_order)

        balance = settings_repo.get_settings()[
            "available_swing_capital"
        ]
        assert round(float(balance), 2) == 9800.00

        print("Entry checkpoint retry: OK")
        print("Duplicate entry fill protection: OK")

        # Cumulative entry fill increases from 2 to 5.
        response.update({
            "status": "complete",
            "filled_qty": 5,
            "avg_price": 100,
        })
        reconciler.reconcile_order(entry_order)

        balance = settings_repo.get_settings()[
            "available_swing_capital"
        ]
        assert round(float(balance), 2) == 9500.00

        print("Cumulative entry capital deduction: OK")

        exit_order = {
            "id": 102,
            "trade_id": 1,
            "leg_type": "PARTIAL_EXIT",
            "qty": 5,
            "filled_qty": 0,
            "recon_retry_count": 0,
        }

        # Partial exit: 2 shares at 120.
        response.update({
            "status": "partially filled",
            "filled_qty": 2,
            "avg_price": 120,
        })
        reconciler.reconcile_order(exit_order)

        balance = settings_repo.get_settings()[
            "available_swing_capital"
        ]
        assert round(float(balance), 2) == 9740.00

        print("Partial exit capital credit: OK")

        # Full cumulative exit: 5 shares at 120.
        response.update({
            "status": "complete",
            "filled_qty": 5,
            "avg_price": 120,
        })
        reconciler.reconcile_order(exit_order)

        balance = settings_repo.get_settings()[
            "available_swing_capital"
        ]
        assert round(float(balance), 2) == 10100.00

        # Repeated full-fill snapshot must not credit again.
        reconciler.reconcile_order(exit_order)

        balance = settings_repo.get_settings()[
            "available_swing_capital"
        ]
        assert round(float(balance), 2) == 10100.00

        print("Full exit capital credit: OK")
        print("Duplicate exit fill protection: OK")
        print("Final capital balance: 10100.00")

    finally:
        if settings_repo is not None:
            settings_repo.connection.close()

        if os.path.exists(db_path):
            os.remove(db_path)


def test_scheduler_paper_mode_reconciliation_protection():
    from datetime import datetime
    from unittest.mock import patch

    import core.trade_scheduler as scheduler_module
    from core.trade_scheduler import TradeScheduler

    scheduler = TradeScheduler()
    launched_jobs = []

    def capture_launch(name, run_date, target):
        launched_jobs.append(name)
        return True

    scheduler._launch = capture_launch

    # Simulate a trading day during market hours.
    now = datetime(2026, 12, 21, 10, 0)

    with patch.object(
        scheduler_module,
        "is_trading_day",
        return_value=True,
    ), patch.object(
        scheduler_module.trading_config,
        "PAPER_TRADE",
        True,
    ), patch.object(
        scheduler_module.trading_config,
        "LIVE_TRADING_ENABLED",
        True,
    ):
        scheduler._process(now)

    assert "order_reconciliation" not in launched_jobs, (
        "Order reconciliation must not be scheduled in PAPER mode."
    )

    print("PAPER mode reconciliation protection: OK")
    print("Angel One reconciliation scheduling blocked: OK")


def test_scheduler_reconciliation_blocked_modes():
    from unittest.mock import patch
    import core.trade_scheduler as scheduler_module

    blocked_modes = [
        (True, True),    # PAPER mode, live flag on
        (True, False),   # PAPER mode, live flag off
        (False, False),  # Live mode disabled
    ]

    for paper_mode, live_enabled in blocked_modes:
        with patch.object(
            scheduler_module.trading_config,
            "PAPER_TRADE",
            paper_mode,
        ), patch.object(
            scheduler_module.trading_config,
            "LIVE_TRADING_ENABLED",
            live_enabled,
        ), patch.object(
            scheduler_module,
            "AngelOneClient",
            side_effect=AssertionError("Broker client must not be created"),
        ), patch.object(
            scheduler_module,
            "OrderRepository",
            side_effect=AssertionError("Repository must not be created"),
        ), patch.object(
            scheduler_module,
            "TradeRepository",
            side_effect=AssertionError("Repository must not be created"),
        ), patch.object(
            scheduler_module,
            "SettingsRepository",
            side_effect=AssertionError("Repository must not be created"),
        ):
            result = scheduler_module.TradeScheduler._run_order_reconciliation()

            assert result["status"] == "DISABLED"
            assert result["reason"] == "LIVE_TRADING_NOT_ENABLED"

    print("PAPER mode broker construction blocked: OK")
    print("Live-disabled broker construction blocked: OK")


def test_scheduler_reconciliation_success():
    from unittest.mock import MagicMock, patch
    import core.trade_scheduler as scheduler_module

    settings_repo = MagicMock()
    angel_client = MagicMock()
    angel_client.is_connected.return_value = True

    expected_result = {
        "status": "COMPLETED",
        "pending_orders": 3,
        "reconciled": 3,
        "errors": 0,
    }

    pending_orders = [
        {"id": 1},
        {"id": 2},
        {"id": 3},
    ]

    reconciler = MagicMock()

    with patch.object(
        scheduler_module.trading_config, "PAPER_TRADE", False
    ), patch.object(
        scheduler_module.trading_config, "LIVE_TRADING_ENABLED", True
    ), patch.object(
        scheduler_module, "OrderRepository"
    ) as order_repo, patch.object(
        scheduler_module, "TradeRepository"
    ), patch.object(
        scheduler_module, "SettingsRepository", return_value=settings_repo
    ), patch.object(
        scheduler_module, "TradeHistoryRepository"
    ), patch.object(
        scheduler_module, "TradeFinalizer"
    ), patch.object(
        scheduler_module, "AngelOneClient", return_value=angel_client
    ), patch.object(
        scheduler_module, "AngelOrderStatusProvider"
    ) as provider, patch.object(
        scheduler_module, "OrderReconciler", return_value=reconciler
    ) as reconciler_class:

        order_repo.return_value.fetch_pending_reconciliation.return_value = (
            pending_orders
        )

        result = scheduler_module.TradeScheduler._run_order_reconciliation()

    assert result == expected_result

    angel_client.login.assert_called_once()
    angel_client.is_connected.assert_called_once()
    angel_client.logout.assert_called_once()

    settings_repo.connection.close.assert_called_once()

    provider.assert_called_once_with(angel_client)
    reconciler_class.assert_called_once()

    assert reconciler.reconcile_order.call_count == 3

    print("Mocked Angel One connection: OK")
    print("Three pending orders reconciled individually: OK")
    print("Settings connection cleanup: OK")
    print("Angel One logout: OK")

def test_scheduler_reconciliation_connection_failure():
    from unittest.mock import MagicMock, patch
    import core.trade_scheduler as scheduler_module

    settings_repo = MagicMock()
    angel_client = MagicMock()
    angel_client.is_connected.return_value = False

    with patch.object(
        scheduler_module.trading_config,
        "PAPER_TRADE",
        False,
    ), patch.object(
        scheduler_module.trading_config,
        "LIVE_TRADING_ENABLED",
        True,
    ), patch.object(
        scheduler_module,
        "OrderRepository",
    ), patch.object(
        scheduler_module,
        "TradeRepository",
    ), patch.object(
        scheduler_module,
        "SettingsRepository",
        return_value=settings_repo,
    ), patch.object(
        scheduler_module,
        "AngelOneClient",
        return_value=angel_client,
    ), patch.object(
        scheduler_module,
        "AngelOrderStatusProvider",
    ) as provider, patch.object(
        scheduler_module,
        "OrderReconciler",
    ) as reconciler:

        try:
            scheduler_module.TradeScheduler._run_order_reconciliation()
            raise AssertionError("Disconnected broker was accepted.")
        except RuntimeError as exc:
            assert "Angel One connection failed" in str(exc)

    provider.assert_not_called()
    reconciler.assert_not_called()

    settings_repo.connection.close.assert_called_once()
    angel_client.logout.assert_called_once()

    print("Disconnected broker rejected: OK")
    print("Settings connection cleanup after failure: OK")
    print("Angel One logout after failure: OK")


def test_order_reconciler_archives_fully_closed_trade():
    from unittest.mock import MagicMock
    from core.order_reconciler import OrderReconciler

    order_repo = MagicMock()
    trade_repo = MagicMock()
    trade_finalizer = MagicMock()

    order_repo.update_order_status.return_value = True
    order_repo.update_reconciliation.return_value = True
    trade_repo.apply_exit_order_fill.return_value = True
    trade_repo.fetch_by_id.return_value = {
        "id": 101,
        "symbol": "TEST",
        "status": "EXITED",
        "remaining_qty": 0,
    }
    trade_finalizer.finalize.return_value = {
        "success": True,
        "history_id": 1,
    }

    reconciler = OrderReconciler(
        order_repo=order_repo,
        trade_repo=trade_repo,
        status_provider=lambda order: {
            "status": "complete",
            "filled_qty": 2,
            "avg_price": 150.0,
        },
        trade_finalizer=trade_finalizer,
    )

    result = reconciler.reconcile_order({
        "id": 501,
        "trade_id": 101,
        "leg_type": "EXIT",
        "qty": 2,
        "filled_qty": 0,
    })

    assert result == "reconciled"
    trade_finalizer.finalize.assert_called_once_with(101)
    order_repo.update_order_status.assert_called_once()

def test_order_reconciler_does_not_archive_partial_exit():
    from unittest.mock import MagicMock
    from core.order_reconciler import OrderReconciler

    order_repo = MagicMock()
    trade_repo = MagicMock()
    trade_finalizer = MagicMock()

    order_repo.update_order_status.return_value = True
    order_repo.update_reconciliation.return_value = True
    trade_repo.apply_exit_order_fill.return_value = True
    trade_repo.fetch_by_id.return_value = {
        "id": 102,
        "symbol": "TEST",
        "status": "OPEN",
        "remaining_qty": 1,
    }

    reconciler = OrderReconciler(
        order_repo=order_repo,
        trade_repo=trade_repo,
        status_provider=lambda order: {
            "status": "partially filled",
            "filled_qty": 1,
            "avg_price": 150.0,
        },
        trade_finalizer=trade_finalizer,
    )

    result = reconciler.reconcile_order({
        "id": 502,
        "trade_id": 102,
        "leg_type": "PARTIAL_EXIT",
        "qty": 2,
        "filled_qty": 0,
    })

    assert result == "reconciled"
    trade_finalizer.finalize.assert_not_called()
    order_repo.update_order_status.assert_called_once()

def test_trade_monitor_four_stage_booking():
    from core.trade_monitor import TradeMonitor

    class StockRepo:
        def get_active_symbol(self, symbol):
            return {
                "trading_symbol": symbol,
                "token": "123",
            }

    class MarketData:
        def __init__(self, ltp):
            self.ltp = ltp

        def get_ltp(self, *args):
            return {"ltp": self.ltp}

    class TradeRepo:
        def fetch_open_trades(self):
            return []

    def monitor(progress, booked_qty):
        remaining_qty = 8 - booked_qty
        ltp = 100 + (100 * progress)

        trade = {
            "id": 1,
            "symbol": "TEST-EQ",
            "side": "BUY",
            "entry": 100,
            "sl": 90,
            "target": 200,
            "initial_qty": 8,
            "qty": 8,
            "remaining_qty": remaining_qty,
            "partial_booked_qty": booked_qty,
        }

        service = TradeMonitor(
            TradeRepo(),
            StockRepo(),
            MarketData(ltp),
        )

        return service.monitor_trade(trade)

    # Stage 1: 25%
    result = monitor(0.25, 0)
    assert result["partial_booking"]["quantity"] == 2
    assert result["partial_booking"]["stage"] == 1

    # Stage 2: 50%
    result = monitor(0.50, 2)
    assert result["partial_booking"]["quantity"] == 2
    assert result["partial_booking"]["stage"] == 2

    # Stage 3: 75%
    result = monitor(0.75, 4)
    assert result["partial_booking"]["quantity"] == 2
    assert result["partial_booking"]["stage"] == 3

    # Stage 4: 100% - close remaining quantity
    result = monitor(1.00, 6)
    assert result["exit_signal"] == "TARGET_HIT_FULL"
    assert result["partial_booking"] is None
    assert result["remaining_qty"] == 2

    print("25% booking: OK")
    print("50% booking: OK")
    print("75% booking: OK")
    print("100% final exit: OK")



def test_nse_historical_pagination():
    import json

    from providers.nse_historical_provider import NSEHistoricalProvider

    def make_record(day, close):
        return {
            "date": f"2026-12-{day:02d}",
            "series": "EQ",
            "open": close - 1,
            "high": close + 2,
            "low": close - 2,
            "close": close,
            "volume": 100000,
        }

    responses = {
        "2026-12-18": {
            "data": [
                make_record(17, 150),
                make_record(18, 151),
            ],
            "next_end_date": "2026-12-16",
        },
        "2026-12-16": {
            "data": [
                make_record(15, 148),
                make_record(16, 149),
            ],
            "next_end_date": "2026-12-14",
        },
        "2026-12-14": {
            "data": [
                make_record(13, 146),
                make_record(14, 147),
            ],
            "next_end_date": "2026-12-12",
        },
    }

    class FakeNSEClient:

        def __init__(self):
            self.calls = []

        async def call_tool(
            self,
            server_name,
            tool_name,
            arguments,
        ):
            assert server_name == "bhavcopy"
            assert tool_name == "get_stock_history"

            self.calls.append(arguments["endDate"])

            payload = responses[arguments["endDate"]]

            return {
                "isError": False,
                "content": [{
                    "type": "text",
                    "text": json.dumps(payload),
                }],
                "structuredContent": None,
            }

    client = FakeNSEClient()
    provider = NSEHistoricalProvider(client=client)

    candles = provider.get_daily_candles(
        symbol="RELIANCE-EQ",
        from_date="2026-12-13",
        to_date="2026-12-18",
    )

    assert len(client.calls) == 3
    assert len(candles) == 6

    dates = [row[0] for row in candles]

    assert dates == [
        "2026-12-13",
        "2026-12-14",
        "2026-12-15",
        "2026-12-16",
        "2026-12-17",
        "2026-12-18",
    ]

    assert len(dates) == len(set(dates))

    print("NSE monthly pagination: OK")
    print("NSE historical date ordering: OK")
    print("NSE duplicate-date protection: OK")



def test_nse_candle_normalization():
    from providers.nse_historical_provider import NSEHistoricalProvider
    from core.market_data_processor import MarketDataProcessor

    record = {
        "date": "2026-12-18",
        "series": "EQ",
        "open": 1247.9,
        "high": 1261.0,
        "low": 1239.2,
        "close": 1246.0,
        "volume": 14151721,
    }

    row = NSEHistoricalProvider._convert_record(record)

    assert row == [
        "2026-12-18",
        1247.9,
        1261.0,
        1239.2,
        1246.0,
        14151721.0,
    ]

    candle = MarketDataProcessor._normalize_candle(row)

    assert candle is not None
    assert candle["timestamp"] == "2026-12-18"
    assert candle["open"] == 1247.9
    assert candle["high"] == 1261.0
    assert candle["low"] == 1239.2
    assert candle["close"] == 1246.0
    assert candle["volume"] == 14151721.0

    # Non-EQ series must not enter regular equity history.
    t0_record = dict(record)
    t0_record["series"] = "T0"

    assert NSEHistoricalProvider._convert_record(t0_record) is None

    # Missing series must also be rejected.
    missing_series = dict(record)
    del missing_series["series"]

    assert NSEHistoricalProvider._convert_record(missing_series) is None

    # Invalid OHLC is still rejected by the processor.
    invalid_record = dict(record)
    invalid_record["high"] = 1200

    invalid_row = NSEHistoricalProvider._convert_record(
        invalid_record
    )

    assert MarketDataProcessor._normalize_candle(invalid_row) is None

    print("NSE OHLCV mapping: OK")
    print("NSE EQ series filtering: OK")
    print("NSE non-EQ rejection: OK")
    print("MarketDataProcessor candle compatibility: OK")
    print("Invalid OHLC rejection: OK")



def test_nse_live_history():
    import os

    from providers.nse_historical_provider import NSEHistoricalProvider
    from core.market_data_processor import MarketDataProcessor
    from core.indicator_calculator import IndicatorCalculator
    from config.trading_config import MIN_DAILY_CANDLES

    if os.environ.get("RUN_NSE_LIVE_TEST") != "1":
        print("NSE live test disabled.")
        return

    symbols = [
        "RELIANCE",
        "TCS",
        "HDFCBANK",
        "INFY",
        "ICICIBANK",
    ]

    provider = NSEHistoricalProvider()
    processor = MarketDataProcessor(
        market_data_provider=provider,
        symbol_resolver=None,
    )
    calculator = IndicatorCalculator()

    required_indicators = [
        "ema20",
        "ema50",
        "ema200",
        "rsi",
        "atr",
    ]

    results = []
    failures = []

    print("\nNSE LIVE FIVE-SYMBOL TEST")
    print("=" * 65)
    print(f"Minimum candles required: {MIN_DAILY_CANDLES}")
    print("Database writes: NONE")
    print("Order execution: NONE")

    for symbol in symbols:
        print(f"\nTesting {symbol}...")

        try:
            stock = {"symbol": f"{symbol}-EQ"}

            # Use the application's actual market-data processing flow.
            candles = processor.fetch_daily_candles(stock)

            assert isinstance(candles, list), (
                "MarketDataProcessor did not return a candle list."
            )

            assert len(candles) >= MIN_DAILY_CANDLES, (
                f"Insufficient candles: {len(candles)}"
            )

            dates = [
                str(candle["timestamp"])
                for candle in candles
            ]

            assert dates == sorted(dates), (
                "Candles are not in chronological order."
            )

            assert len(dates) == len(set(dates)), (
                "Duplicate candle dates found."
            )

            for candle in candles:
                assert candle is not None
                assert candle["open"] > 0
                assert candle["high"] > 0
                assert candle["low"] > 0
                assert candle["close"] > 0
                assert candle["volume"] >= 0

                assert candle["high"] >= max(
                    candle["open"],
                    candle["close"],
                    candle["low"],
                )

                assert candle["low"] <= min(
                    candle["open"],
                    candle["close"],
                    candle["high"],
                )

            indicators = calculator.calculate(candles)

            for key in required_indicators:
                assert key in indicators, (
                    f"Missing indicator: {key}"
                )
                assert indicators[key] is not None, (
                    f"Indicator returned None: {key}"
                )

            assert indicators["ema20"] > 0
            assert indicators["ema50"] > 0
            assert indicators["ema200"] > 0
            assert 0 <= indicators["rsi"] <= 100
            assert indicators["atr"] > 0

            result = {
                "symbol": symbol,
                "candles": len(candles),
                "first_date": dates[0],
                "last_date": dates[-1],
                "ema20": indicators["ema20"],
                "ema50": indicators["ema50"],
                "ema200": indicators["ema200"],
                "rsi": indicators["rsi"],
                "atr": indicators["atr"],
            }

            results.append(result)

            print(f"[PASS] {symbol}")
            print(f"  Candles: {len(candles)}")
            print(f"  Period: {dates[0]} to {dates[-1]}")
            print(f"  EMA20: {indicators['ema20']:.2f}")
            print(f"  EMA50: {indicators['ema50']:.2f}")
            print(f"  EMA200: {indicators['ema200']:.2f}")
            print(f"  RSI: {indicators['rsi']:.2f}")
            print(f"  ATR: {indicators['atr']:.2f}")

        except Exception as exc:
            failures.append({
                "symbol": symbol,
                "error": str(exc),
            })

            print(f"[FAIL] {symbol}: {exc}")

    print("\n" + "=" * 65)
    print("NSE FIVE-SYMBOL TEST SUMMARY")
    print("=" * 65)

    for result in results:
        print(
            f"[PASS] {result['symbol']} | "
            f"Candles: {result['candles']} | "
            f"{result['first_date']} to {result['last_date']}"
        )

    for failure in failures:
        print(
            f"[FAIL] {failure['symbol']} | "
            f"{failure['error']}"
        )

    print(f"\nSuccessful symbols: {len(results)}/{len(symbols)}")
    print(f"Failed symbols: {len(failures)}")

    print("Database writes: NONE")
    print("Swing-plan persistence: NONE")
    print("Watchlist updates: NONE")
    print("Order execution: NONE")

    assert not failures, (
        f"NSE multi-symbol test failed for "
        f"{len(failures)} symbol(s)."
    )

    assert len(results) == len(symbols)

    print("\nAll five NSE symbols passed.")

def test_nse_live_stock_master():
    import os

    from providers.nse_historical_provider import NSEHistoricalProvider
    from core.market_data_processor import MarketDataProcessor
    from core.indicator_calculator import IndicatorCalculator
    from repositories.stock_repository import StockRepository
    from config.trading_config import MIN_DAILY_CANDLES

    if os.environ.get("RUN_NSE_STOCK_MASTER_TEST") != "1":
        print("NSE stock-master test disabled.")
        return

    target_symbols = [
        "RELIANCE",
        "TCS",
        "HDFCBANK",
        "INFY",
        "ICICIBANK",
        "SBIN",
        "ITC",
        "LT",
        "AXISBANK",
        "KOTAKBANK",
    ]

    stock_repo = StockRepository()

    try:
        active_stocks = stock_repo.get_active_symbols()
    finally:
        stock_repo.close()

    stock_map = {
        str(stock["symbol"]).upper().removesuffix("-EQ"): stock
        for stock in active_stocks
    }

    selected_stocks = []
    failures = []

    for symbol in target_symbols:
        stock = stock_map.get(symbol)

        if stock is None:
            failures.append({
                "symbol": symbol,
                "error": "Not found in active stock master.",
            })
        else:
            selected_stocks.append(stock)

    provider = NSEHistoricalProvider()
    processor = MarketDataProcessor(provider, None)
    calculator = IndicatorCalculator()

    required_indicators = [
        "ema20",
        "ema50",
        "ema200",
        "rsi",
        "atr",
    ]

    results = []

    print("\nNSE LIVE STOCK-MASTER TEST")
    print("=" * 65)
    print(f"Active stock-master records: {len(active_stocks)}")
    print(f"Target symbols: {len(target_symbols)}")
    print(f"Selected active symbols: {len(selected_stocks)}")
    print(f"Minimum candles required: {MIN_DAILY_CANDLES}")
    print("Database writes: NONE")
    print("Swing-plan persistence: NONE")
    print("Watchlist updates: NONE")
    print("Order execution: NONE")

    for stock in selected_stocks:
        symbol = stock["symbol"]

        print(f"\nTesting stock-master record: {symbol}")

        try:
            candles = processor.fetch_daily_candles(stock)

            assert isinstance(candles, list), (
                "MarketDataProcessor did not return a candle list."
            )

            assert len(candles) >= MIN_DAILY_CANDLES, (
                f"Insufficient candles: {len(candles)}"
            )

            dates = [
                str(candle["timestamp"])
                for candle in candles
            ]

            assert dates == sorted(dates), (
                "Candles are not in chronological order."
            )

            assert len(dates) == len(set(dates)), (
                "Duplicate candle dates found."
            )

            for candle in candles:
                assert candle["open"] > 0
                assert candle["high"] > 0
                assert candle["low"] > 0
                assert candle["close"] > 0
                assert candle["volume"] >= 0

                assert candle["high"] >= max(
                    candle["open"],
                    candle["close"],
                    candle["low"],
                )

                assert candle["low"] <= min(
                    candle["open"],
                    candle["close"],
                    candle["high"],
                )

            indicators = calculator.calculate(candles)

            for key in required_indicators:
                assert key in indicators, f"Missing indicator: {key}"
                assert indicators[key] is not None, (
                    f"Indicator returned None: {key}"
                )

            assert indicators["ema20"] > 0
            assert indicators["ema50"] > 0
            assert indicators["ema200"] > 0
            assert 0 <= indicators["rsi"] <= 100
            assert indicators["atr"] > 0

            result = {
                "symbol": symbol,
                "candles": len(candles),
                "first_date": dates[0],
                "last_date": dates[-1],
                "ema20": indicators["ema20"],
                "ema50": indicators["ema50"],
                "ema200": indicators["ema200"],
                "rsi": indicators["rsi"],
                "atr": indicators["atr"],
            }

            results.append(result)

            print(f"[PASS] {symbol}")
            print(f"  Candles: {len(candles)}")
            print(f"  Period: {dates[0]} to {dates[-1]}")
            print(f"  EMA200: {indicators['ema200']:.2f}")
            print(f"  RSI: {indicators['rsi']:.2f}")
            print(f"  ATR: {indicators['atr']:.2f}")

        except Exception as exc:
            failures.append({
                "symbol": symbol,
                "error": str(exc),
            })

            print(f"[FAIL] {symbol}: {exc}")

    print("\n" + "=" * 65)
    print("NSE STOCK-MASTER TEST SUMMARY")
    print("=" * 65)

    for result in results:
        print(
            f"[PASS] {result['symbol']} | "
            f"Candles: {result['candles']} | "
            f"{result['first_date']} to {result['last_date']}"
        )

    for failure in failures:
        print(
            f"[FAIL] {failure['symbol']} | "
            f"{failure['error']}"
        )

    print(f"\nSuccessful symbols: {len(results)}/10")
    print(f"Failed or missing symbols: {len(failures)}")

    print("Database writes: NONE")
    print("Swing-plan persistence: NONE")
    print("Watchlist updates: NONE")
    print("Order execution: NONE")

    assert not failures, (
        f"Stock-master validation failed for {len(failures)} symbols."
    )

    assert len(results) == 10, (
        f"Expected 10 successful symbols, got {len(results)}."
    )

    print("\nAll 10 stock-master symbols passed.")


def _create_paper_e2e_trade_repository(tmp_dir):
    import os
    import sqlite3

    from repositories.trade_repository import TradeRepository

    db_path = os.path.join(tmp_dir, "paper_e2e_trades.db")

    conn = sqlite3.connect(db_path)
    try:
        conn.execute("""
            CREATE TABLE tradefriend_trades (
                id INTEGER PRIMARY KEY,
                symbol TEXT,
                side TEXT,
                entry REAL,
                sl REAL,
                trailing_sl REAL,
                target REAL,
                qty INTEGER,
                initial_qty INTEGER,
                remaining_qty INTEGER,
                position_value REAL,
                partial_booked_qty INTEGER,
                realized_pnl REAL,
                status TEXT,
                hold_mode INTEGER,
                updated_at TEXT
            )
        """)

        conn.execute("""
            CREATE TABLE tradefriend_applied_order_fills (
                order_id TEXT PRIMARY KEY,
                trade_id INTEGER,
                cumulative_qty INTEGER,
                cumulative_value REAL,
                updated_at TEXT
            )
        """)

        conn.execute("""
            INSERT INTO tradefriend_trades (
                id, symbol, side, entry, sl, trailing_sl, target,
                qty, initial_qty, remaining_qty, position_value,
                partial_booked_qty, realized_pnl, status,
                hold_mode, updated_at
            )
            VALUES (
                1, 'TEST-EQ', 'BUY', 100, 95, 95, 120,
                5, 5, 5, 500, 0, 0, 'OPEN', 0, CURRENT_TIMESTAMP
            )
        """)

        conn.commit()
    finally:
        conn.close()

    trade_repo = TradeRepository(db_path)
    return trade_repo


def _run_paper_exit_e2e(tmp_dir, leg_type, exit_price):
    from unittest.mock import patch

    from core.exit_executor import ExitExecutor
    from core.order_reconciler import OrderReconciler
    from core.trade_finalizer import TradeFinalizer

    trade_repo = _create_paper_e2e_trade_repository(tmp_dir)
    order_repo = _create_paper_exit_test_repositories(tmp_dir)
    history_repo = _create_paper_history_repository(tmp_dir)

    trade_finalizer = TradeFinalizer(
        trade_repo,
        history_repo,
    )

    executor = ExitExecutor(
        trade_repo=trade_repo,
        order_repo=order_repo,
    )

    with patch("config.trading_config.PAPER_TRADE", True):
        if leg_type == "PARTIAL_EXIT":
            result = executor.execute_partial_exit(
                trade_id=1,
                qty=2,
                reason="TEST_PARTIAL",
            )
        else:
            result = executor.execute_full_exit(
                trade_id=1,
                reason="TEST_FULL",
            )

    assert result.get("success"), result

    order_id = result["order_id"]
    order = order_repo.fetch_by_id(order_id)

    assert order is not None
    assert order["order_mode"] == "PAPER"
    assert order["leg_type"] == leg_type

    reconciler = OrderReconciler(
        order_repo=order_repo,
        trade_repo=trade_repo,
        status_provider=lambda current_order: {
            "status": "complete",
            "filled_qty": int(current_order["qty"]),
            "avg_price": exit_price,
        },
        trade_finalizer=trade_finalizer,
    )

    reconciliation_result = reconciler.reconcile_order(order)

    assert reconciliation_result == "reconciled"

    updated_order = order_repo.fetch_by_id(order_id)
    updated_trade = trade_repo.fetch_by_id(1)

    assert updated_order["status"] == "FILLED"
    assert updated_order["filled_qty"] == order["qty"]

    return updated_trade

def test_paper_partial_exit_end_to_end():
    import tempfile

    with tempfile.TemporaryDirectory() as tmp_dir:
        trade = _run_paper_exit_e2e(
            tmp_dir=tmp_dir,
            leg_type="PARTIAL_EXIT",
            exit_price=110,
        )

        assert int(trade["remaining_qty"]) == 3
        assert float(trade["realized_pnl"]) == 20
        assert trade["status"] == "PARTIAL"


def test_paper_full_exit_end_to_end():
    import tempfile

    with tempfile.TemporaryDirectory() as tmp_dir:
        trade = _run_paper_exit_e2e(
            tmp_dir=tmp_dir,
            leg_type="EXIT",
            exit_price=110,
        )

        assert int(trade["remaining_qty"]) == 0
        assert float(trade["realized_pnl"]) == 50
        assert trade["status"] == "EXITED"


def _execute_paper_exit_fill(
    trade_repo,
    order_repo,
    leg_type,
    qty,
    price,
    trade_finalizer,
):
    from core.exit_executor import ExitExecutor
    from core.order_reconciler import OrderReconciler

    executor = ExitExecutor(
        trade_repo=trade_repo,
        order_repo=order_repo,
    )

    if leg_type == "PARTIAL_EXIT":
        result = executor.execute_partial_exit(
            trade_id=1,
            qty=qty,
            reason="BATCH3_TEST",
        )
    else:
        result = executor.execute_full_exit(
            trade_id=1,
            reason="BATCH3_TEST",
        )

    assert result.get("success"), result

    order = order_repo.fetch_by_id(result["order_id"])

    assert order is not None
    assert order["leg_type"] == leg_type
    assert order["order_mode"] == "PAPER"

    reconciler = OrderReconciler(
        order_repo=order_repo,
        trade_repo=trade_repo,
        status_provider=lambda current_order: {
            "status": "complete",
            "filled_qty": int(current_order["qty"]),
            "avg_price": price,
        },
        trade_finalizer=trade_finalizer,
    )

    assert reconciler.reconcile_order(order) == "reconciled"

    return trade_repo.fetch_by_id(1)

def test_paper_multiple_partial_exits_sqlite():
    import tempfile
    from unittest.mock import patch
    from core.trade_finalizer import TradeFinalizer

    with tempfile.TemporaryDirectory() as tmp_dir:
        trade_repo = _create_paper_e2e_trade_repository(tmp_dir)
        order_repo = _create_paper_exit_test_repositories(tmp_dir)

        history_repo = _create_paper_history_repository(tmp_dir)
        trade_finalizer = TradeFinalizer(
            trade_repo,
            history_repo,
        )

        with patch("config.trading_config.PAPER_TRADE", True):

            trade = _execute_paper_exit_fill(
                trade_repo,
                order_repo,
                "PARTIAL_EXIT",
                2,
                110,
                trade_finalizer,
            )

            assert int(trade["remaining_qty"]) == 3
            assert float(trade["realized_pnl"]) == 20
            assert trade["status"] == "PARTIAL"

            trade = _execute_paper_exit_fill(
                trade_repo,
                order_repo,
                "PARTIAL_EXIT",
                1,
                120,
                trade_finalizer,
            )

            assert int(trade["remaining_qty"]) == 2
            assert float(trade["realized_pnl"]) == 40
            assert trade["status"] == "PARTIAL"


def test_paper_final_exit_after_partial_bookings():
    import tempfile
    from unittest.mock import patch
    from core.trade_finalizer import TradeFinalizer

    with tempfile.TemporaryDirectory() as tmp_dir:
        trade_repo = _create_paper_e2e_trade_repository(tmp_dir)
        order_repo = _create_paper_exit_test_repositories(tmp_dir)

        history_repo = _create_paper_history_repository(tmp_dir)
        trade_finalizer = TradeFinalizer(
            trade_repo,
            history_repo,
        )

        with patch("config.trading_config.PAPER_TRADE", True):

            _execute_paper_exit_fill(
                trade_repo, order_repo,
                "PARTIAL_EXIT", 2, 110,
                trade_finalizer,
            )

            _execute_paper_exit_fill(
                trade_repo, order_repo,
                "PARTIAL_EXIT", 1, 120,
                trade_finalizer,
            )

            trade = _execute_paper_exit_fill(
                trade_repo, order_repo,
                "EXIT", 2, 130,
                trade_finalizer,
            )

            assert int(trade["remaining_qty"]) == 0
            assert float(trade["realized_pnl"]) == 100
            assert trade["status"] == "EXITED"

def _create_paper_history_repository(tmp_dir):
    import os
    import sqlite3
    from contextlib import closing

    from repositories.trade_history_repository import TradeHistoryRepository

    db_path = os.path.join(tmp_dir, "trade_history.db")

    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute("""
            CREATE TABLE tradefriend_trade_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                symbol TEXT,
                entry REAL,
                sl REAL,
                target REAL,
                qty INTEGER,
                initial_qty INTEGER,
                exit_price REAL,
                exit_reason TEXT,
                position_value REAL,
                risk_amount REAL,
                confidence REAL,
                status TEXT,
                entry_day TEXT,
                created_on TEXT,
                closed_on TEXT,
                source_trade_id INTEGER
            )
        """)
        conn.commit()

    return TradeHistoryRepository(db_path=db_path)

def _reconcile_paper_exit_with_history(
    trade_repo,
    order_repo,
    history_repo,
    leg_type,
    price,
    qty=None,
):
    from core.exit_executor import ExitExecutor
    from core.order_reconciler import OrderReconciler
    from core.trade_finalizer import TradeFinalizer

    executor = ExitExecutor(
        trade_repo=trade_repo,
        order_repo=order_repo,
    )

    if leg_type == "PARTIAL_EXIT":
        result = executor.execute_partial_exit(
            trade_id=1,
            qty=qty,
            reason="BATCH4_TEST",
        )
    else:
        result = executor.execute_full_exit(
            trade_id=1,
            reason="BATCH4_TEST",
        )

    assert result.get("success"), result

    order = order_repo.fetch_by_id(result["order_id"])
    assert order is not None

    trade_finalizer = TradeFinalizer(
        trade_repo,
        history_repo,
    )

    reconciler = OrderReconciler(
        order_repo=order_repo,
        trade_repo=trade_repo,
        trade_finalizer=trade_finalizer,
        status_provider=lambda current_order: {
            "status": "complete",
            "filled_qty": int(current_order["qty"]),
            "avg_price": price,
        },
    )

    reconciliation_result = reconciler.reconcile_order(order)

    assert reconciliation_result == "reconciled"

    return reconciler, order

def test_trade_history_full_exit_archival():
    import tempfile
    from unittest.mock import patch

    with tempfile.TemporaryDirectory() as tmp_dir:
        trade_repo = _create_paper_e2e_trade_repository(tmp_dir)
        order_repo = _create_paper_exit_test_repositories(tmp_dir)
        history_repo = _create_paper_history_repository(tmp_dir)

        with patch("config.trading_config.PAPER_TRADE", True):
            _reconcile_paper_exit_with_history(
                trade_repo,
                order_repo,
                history_repo,
                "EXIT",
                130,
            )

        trade = trade_repo.fetch_by_id(1)
        history = history_repo.fetch_recent()

        assert trade["status"] == "EXITED"
        assert int(trade["remaining_qty"]) == 0

        assert history_repo.get_trade_count() == 1
        assert history[0]["source_trade_id"] == 1
        assert history[0]["symbol"] == trade["symbol"]
        assert history[0]["status"] == "EXITED"
        assert float(history[0]["entry"]) == float(trade["entry"])

def test_trade_history_partial_exit_not_archived():
    import tempfile
    from unittest.mock import patch

    with tempfile.TemporaryDirectory() as tmp_dir:
        trade_repo = _create_paper_e2e_trade_repository(tmp_dir)
        order_repo = _create_paper_exit_test_repositories(tmp_dir)
        history_repo = _create_paper_history_repository(tmp_dir)

        with patch("config.trading_config.PAPER_TRADE", True):
            _reconcile_paper_exit_with_history(
                trade_repo,
                order_repo,
                history_repo,
                "PARTIAL_EXIT",
                110,
                qty=2,
            )

        trade = trade_repo.fetch_by_id(1)

        assert trade["status"] == "PARTIAL"
        assert int(trade["remaining_qty"]) == 3
        assert history_repo.get_trade_count() == 0

def test_trade_history_archival_retry_no_duplicates():
    import tempfile
    from unittest.mock import patch

    with tempfile.TemporaryDirectory() as tmp_dir:
        trade_repo = _create_paper_e2e_trade_repository(tmp_dir)
        order_repo = _create_paper_exit_test_repositories(tmp_dir)
        history_repo = _create_paper_history_repository(tmp_dir)

        with patch("config.trading_config.PAPER_TRADE", True):
            reconciler, order = _reconcile_paper_exit_with_history(
                trade_repo,
                order_repo,
                history_repo,
                "EXIT",
                130,
            )

        assert history_repo.get_trade_count() == 1

        # Simulate repeated archival attempts after reconciliation.
        assert reconciler._archive_if_fully_closed(1) is True
        assert reconciler._archive_if_fully_closed(1) is True

        assert history_repo.get_trade_count() == 1

def test_trade_history_requires_source_trade_id():
    import tempfile

    with tempfile.TemporaryDirectory() as tmp_dir:
        history_repo = _create_paper_history_repository(tmp_dir)

        try:
            history_repo.archive_trade({
                "symbol": "TEST",
                "status": "EXITED",
            })
        except ValueError as exc:
            assert "Source trade ID" in str(exc)
        else:
            raise AssertionError(
                "Archival should reject a missing source trade ID."
            )

def main():
    print("=" * 55)
    print("TRADEMADEEASY - CENTRAL VERIFICATION")
    print("=" * 55)

    check("Angel One client", test_angel_client)
    check("NSE historical pagination",test_nse_historical_pagination)

    check("NSE candle normalization",test_nse_candle_normalization)
    check("Market data provider", test_market_data_provider)
    check("NSE quote symbol validation", test_nse_quote_symbol_validation)
    check("Trade repository methods", test_trade_repository)
    check("Trade repository ATR persistence", test_trade_repository_atr_persistence)
    check("Morning confirmation", test_morning_confirmation)
    check("Risk and decision components", test_existing_core_imports)
    check("100 INR per-trade risk cap", test_risk_cap_100)
    check("Instrument database inspection", inspect_instrument_database)
    check("Angel One symbol resolver", test_symbol_resolver)
    check("Swing plan repository", test_swing_plan_repository)
    check("Daily scanner integration", test_daily_scanner_batch)
    check(
        "Daily scanner Watchlist status exclusions",
        test_daily_scanner_watchlist_status_exclusions,
    )
    check(
        "Manual Stage 1 scan and decisions",
        test_manual_stage_one_scan_decision_orchestration,
    )
    check(
        "Manual Stage 1 decision-only retry",
        test_manual_stage_one_decision_retry,
    )
    check(
        "Manual Stage 1 scan failure gate and duplicate clicks",
        test_manual_stage_one_failure_and_duplicate_clicks,
    )
    check(
        "Manual Stage 1 legacy scan status compatibility",
        test_manual_stage_one_legacy_status_compatibility,
    )
    check(
        "Manual Stage 1 thread launch failures",
        test_manual_stage_one_thread_launch_failures,
    )
    check(
        "Separate workflow pages and navigation",
        test_workflow_pages_navigation_and_backend_reuse,
    )
    check(
        "Dashboard repository counts",
        test_dashboard_uses_repository_counts,
    )
    check("Entry executor", test_entry_executor)
    check("Watchlist entry evaluation", test_watchlist_entry_evaluation)
    check(
        "Watchlist PAPER entry recovery",
        test_watchlist_paper_entry_recovery
    )
    check(
        "Watchlist recovery after trade accounting",
        test_watchlist_recovery_after_trade_accounting
    )
    check(
        "Watchlist recovery after capital accounting",
        test_watchlist_recovery_after_capital_accounting
    )
    check(
        "Duplicate PAPER entry fill SQLite",
        test_duplicate_paper_entry_fill_sqlite
    )
    check("Order reconciler", test_order_reconciler)
    check("Exit order reconciliation SQLite",test_exit_order_reconciliation_sqlite)
    check(
        "PAPER full exit recovery after trade accounting",
        test_paper_full_exit_recovery_after_trade_accounting,
    )
    check(
        "PAPER full exit recovery after capital accounting",
        test_paper_full_exit_recovery_after_capital_accounting,
    )
    check(
        "PAPER exit recovery manual review",
        test_paper_exit_recovery_manual_review,
    )
    check(
        "PAPER orphan exit permits valid pending reconciliation",
        test_paper_orphan_exit_allows_valid_order_reconciliation,
    )
    check(
        "PAPER orphan exit blocks creation until resolved",
        test_paper_orphan_exit_blocks_creation_until_resolved,
    )
    check("SQLite entry fill update", test_apply_entry_fill_sqlite)
    check("Angel One order status provider", test_angel_order_status_provider)
    check("Trade monitor", test_trade_monitor)
    check("Trailing stop manager", test_trailing_stop_manager)
    check("Trade monitor + trailing integration", test_trade_monitor_trailing_integration)
    check("Partial exit P&L accounting", test_partial_exit_accounting)
    check("PAPER monitoring mode gate", test_paper_monitoring_mode_gate)
    check("PAPER monitoring orchestration", test_paper_monitoring_orchestration)
    check("PAPER partial exit end-to-end", test_paper_partial_exit_end_to_end)
    check("PAPER full exit end-to-end", test_paper_full_exit_end_to_end)
    check("Trade scheduler", test_trade_scheduler)
    check("PAPER partial exit SQLite", test_paper_partial_exit_sqlite)
    check("PAPER multiple partial exits SQLite", test_paper_multiple_partial_exits_sqlite)
    check("PAPER final exit after partial bookings", test_paper_final_exit_after_partial_bookings)
    check("PAPER full exit SQLite", test_paper_full_exit_sqlite)
    check("Trade history full exit archival", test_trade_history_full_exit_archival)
    check("Trade history partial exit protection", test_trade_history_partial_exit_not_archived)
    check("Trade history archival retry idempotency", test_trade_history_archival_retry_no_duplicates)
    check("Trade history source ID validation", test_trade_history_requires_source_trade_id)
    check("Order capital accounting", test_order_capital_accounting)
    check("Order reconciler capital integration",test_order_reconciler_capital_integration)
    check("Scheduler PAPER mode protection",test_scheduler_paper_mode_reconciliation_protection)
    check(
        "Scheduler reconciliation blocked modes",
        test_scheduler_reconciliation_blocked_modes
    )
    check(
        "Scheduler reconciliation success",
        test_scheduler_reconciliation_success
    )
    check(
        "Scheduler reconciliation connection failure",
        test_scheduler_reconciliation_connection_failure
    )
    check(
    "Order reconciliation archives fully closed trade",
    test_order_reconciler_archives_fully_closed_trade
    )
    check(
        "Order reconciliation preserves partial exit",
        test_order_reconciler_does_not_archive_partial_exit
    )
    check(
        "Trade monitor four-stage booking",
        test_trade_monitor_four_stage_booking
    )

    import os

    if os.environ.get("RUN_NSE_LIVE_TEST") == "1":
        check(
            "NSE live five-symbol historical retrieval",
            test_nse_live_history
        )
    else:
        print("[SKIP] NSE live test - not enabled")

    if os.environ.get("RUN_NSE_STOCK_MASTER_TEST") == "1":
        check(
            "NSE live stock-master ten-symbol retrieval",
            test_nse_live_stock_master
        )
    else:
        print("[SKIP] NSE stock-master test - not enabled")

    print("\n" + "=" * 55)
    print(f"PASSED: {passed}")
    print(f"FAILED: {failed}")
    print("=" * 55)

    if failed:
        sys.exit(1)

def inspect_instrument_database():
    import sqlite3
    from config.paths import DHAN_INSTRUMENT_DB, STOCK_MASTER_DB

    databases = {
        "DHAN INSTRUMENT": Path(DHAN_INSTRUMENT_DB),
        "STOCK MASTER": Path(STOCK_MASTER_DB),
    }

    for name, db_path in databases.items():
        print(f"\n===== {name} =====")
        print("Database:", db_path)

        if not db_path.is_file():
            print("DATABASE NOT FOUND")
            continue

        connection = sqlite3.connect(
            db_path.as_uri() + "?mode=ro",
            uri=True,
        )

        try:
            tables = connection.execute(
                """
                SELECT name
                FROM sqlite_master
                WHERE type = 'table'
                ORDER BY name
                """
            ).fetchall()

            for (table,) in tables:
                print(f"\nTABLE: {table}")

                columns = connection.execute(
                    f'PRAGMA table_info("{table}")'
                ).fetchall()

                print("COLUMNS:", [column[1] for column in columns])

                count = connection.execute(
                    f'SELECT COUNT(*) FROM "{table}"'
                ).fetchone()[0]

                print("RECORDS:", count)

                if count:
                    rows = connection.execute(
                        f'SELECT * FROM "{table}" LIMIT 3'
                    ).fetchall()

                    for row in rows:
                        print("SAMPLE:", row)

        finally:
            connection.close()


def test_symbol_resolver():
    from providers.symbol_resolver import SymbolResolver

    class MockStockRepository:
        def get_active_symbol(self, symbol):
            if symbol == "20MICRONS-EQ":
                return {
                    "symbol": "20MICRONS-EQ",
                    "symbol_name": "20MICRONS",
                    "symbolnameltp": "20MICRONS_EQ",
                    "token": "16921",
                }
            return None

    resolver = SymbolResolver(
        stock_repo=MockStockRepository()
    )

    result = resolver.resolve("20MICRONS")

    assert result is not None
    assert result["symbol_token"] == "16921"
    assert result["trading_symbol"] == "20MICRONS-EQ"
    assert result["exchange"] == "NSE"

    assert resolver.resolve("UNKNOWN-STOCK") is None


def test_swing_plan_repository():
    from repositories.swing_plan_repository import SwingPlanRepository

    with tempfile.TemporaryDirectory() as temp_dir:
        db_path = Path(temp_dir) / "test_algo.db"

        # Create isolated test database.
        conn = sqlite3.connect(db_path)

        conn.execute("""
            CREATE TABLE swing_trade_plans (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                symbol TEXT NOT NULL,
                strategy TEXT,
                direction TEXT DEFAULT 'BUY',
                order_type TEXT DEFAULT 'MARKET',
                trade_type TEXT DEFAULT 'SWING',
                carry_forward INTEGER DEFAULT 1,
                product_type TEXT DEFAULT 'CNC',
                entry REAL,
                sl REAL,
                target1 REAL,
                rr REAL,
                status TEXT DEFAULT 'PLANNED',
                expiry_date TEXT,
                created_on TEXT DEFAULT CURRENT_TIMESTAMP,
                triggered_on TEXT
            )
        """)

        conn.execute("""
            CREATE TABLE tradefriend_watchlist (
                symbol TEXT PRIMARY KEY,
                strategy TEXT,
                bias TEXT,
                score INTEGER DEFAULT 0,
                scanned_on TEXT,
                status TEXT DEFAULT 'WATCH'
            )
        """)

        conn.execute("""
            INSERT INTO tradefriend_watchlist
                (symbol, score)
            VALUES ('TESTBUY', 8), ('TESTSELL', 7)
        """)

        conn.commit()
        conn.close()

        repo = SwingPlanRepository(db_path)

        try:
            # 1. BUY plan
            buy_id = repo.save_plan({
                "symbol": "TESTBUY",
                "direction": "BUY",
                "entry": 100,
                "sl": 95,
                "target1": 110,
                "rr": 2,
                "atr": 2.5,
            })

            assert buy_id > 0
            buy_row = repo.connection.execute(
                "SELECT atr FROM swing_trade_plans WHERE id = ?",
                (buy_id,),
            ).fetchone()
            assert buy_row["atr"] == 2.5

            # 2. SELL plan
            sell_id = repo.save_plan({
                "symbol": "TESTSELL",
                "direction": "SELL",
                "entry": 100,
                "sl": 105,
                "target1": 90,
                "rr": 2,
            })

            assert sell_id > 0

            # 3. Invalid BUY prices must be rejected.
            try:
                repo.save_plan({
                    "symbol": "INVALIDBUY",
                    "direction": "BUY",
                    "entry": 100,
                    "sl": 105,
                    "target1": 110,
                })
                raise AssertionError("Invalid BUY plan was accepted.")
            except ValueError:
                pass

            # 4. Invalid SELL prices must be rejected.
            try:
                repo.save_plan({
                    "symbol": "INVALIDSELL",
                    "direction": "SELL",
                    "entry": 100,
                    "sl": 95,
                    "target1": 90,
                })
                raise AssertionError("Invalid SELL plan was accepted.")
            except ValueError:
                pass

            # 5. APPROVED plan protection.
            assert repo.mark_decision(buy_id, "APPROVED")
            assert not repo.mark_decision(buy_id, "REJECTED")

            row = repo.connection.execute(
                "SELECT status FROM swing_trade_plans WHERE id = ?",
                (buy_id,),
            ).fetchone()

            assert row["status"] == "APPROVED"

            # 6. TRIGGERED plan protection.
            assert repo.mark_triggered(buy_id)
            assert not repo.mark_decision(buy_id, "HOLD")
            assert not repo.mark_triggered(buy_id)

            row = repo.connection.execute(
                "SELECT status FROM swing_trade_plans WHERE id = ?",
                (buy_id,),
            ).fetchone()

            assert row["status"] == "TRIGGERED"

            # 7. PLANNED/HOLD decision updates.
            assert repo.mark_decision(sell_id, "HOLD")
            assert repo.mark_decision(sell_id, "REJECTED")
            assert not repo.mark_decision(sell_id, "APPROVED")

            # 8. Only PLANNED/HOLD plans are fetched.
            rows = repo.fetch_active_plans()

            assert len(rows) == 0

            # Create another PLANNED plan and verify confidence.
            planned_id = repo.save_plan({
                "symbol": "TESTBUY2",
                "direction": "BUY",
                "entry": 200,
                "sl": 190,
                "target1": 220,
            })

            repo.connection.execute(
                """
                INSERT INTO tradefriend_watchlist (symbol, score)
                VALUES ('TESTBUY2', 9)
                """
            )
            repo.connection.commit()

            rows = repo.fetch_active_plans()

            assert len(rows) == 1
            assert rows[0]["id"] == planned_id
            assert rows[0]["confidence"] == 9

            print("Swing plan BUY validation: OK")
            print("Swing plan SELL validation: OK")
            print("Invalid price rejection: OK")
            print("APPROVED plan protection: OK")
            print("TRIGGERED plan protection: OK")
            print("PLANNED/HOLD decision updates: OK")
            print("Active plan fetching: OK")

        finally:
            repo.close()

def test_daily_scanner_batch():
    from core.indicator_calculator import IndicatorCalculator
    from core.market_data_processor import MarketDataProcessor
    from core.swing_entry_planner import SwingEntryPlanner
    from core.scan_result_builder import ScanResultBuilder
    from core.daily_scanner import DailyScanner

    # Generate 220 valid daily candles.
    raw_candles = []

    for index in range(220):
        close = 150 + (index * 0.15)

        raw_candles.append([
            (datetime(2026, 1, 1) + timedelta(days=index)).isoformat(),
            close - 0.3,
            close + 1,
            close - 1,
            close,
            1000 + index,
        ])

    candles = [
        MarketDataProcessor._normalize_candle(row)
        for row in raw_candles
    ]

    candles = [candle for candle in candles if candle]

    assert len(candles) == 220

    # Indicator calculations.
    calculator = IndicatorCalculator()
    indicators = calculator.calculate(candles)

    assert indicators["ema20"] > 0
    assert indicators["ema50"] > 0
    assert indicators["ema200"] > 0
    assert 0 <= indicators["rsi"] <= 100
    assert indicators["atr"] > 0

    # Insufficient history must be rejected.
    try:
        calculator.calculate(candles[:100])
        raise AssertionError("Insufficient candle history accepted.")
    except ValueError:
        pass

    # Entry planning.
    planner = SwingEntryPlanner()
    plan = planner.create_plan(
        "TEST-EQ",
        candles,
        indicators,
    )

    assert plan is not None
    assert plan["sl"] < plan["entry"] < plan["target1"]
    assert plan["rr"] >= 1.5

    # Confidence and scan-result construction.
    builder = ScanResultBuilder(
        entry_planner=planner
    )

    result = builder.build(
        "TEST-EQ",
        candles,
        indicators,
    )

    assert result is not None
    assert result["confidence"] >= 5
    assert result["score"] == result["confidence"]

    # Historical data processor with mocked dependencies.
    class FakeResolver:
        def resolve(self, symbol):
            return {
                "symbol": symbol,
                "symbol_token": "12345",
                "exchange": "NSE",
            }

    class FakeProvider:
        def get_historical_data(self, **kwargs):
            assert kwargs["exchange"] == "NSE"
            assert kwargs["interval"] == "ONE_DAY"
            return raw_candles

    processor = MarketDataProcessor(
        FakeProvider(),
        FakeResolver(),
    )

    fetched = processor.fetch_daily_candles({
        "symbol": "TEST-EQ",
    })

    assert len(fetched) == 220

    # Complete scanner workflow with mocked repositories/provider.
    class FakeStockRepository:
        def get_active_symbols(self):
            return [{"symbol": "TEST-EQ"}]

    class FakeWatchlistRepository:
        def __init__(self):
            self.saved = []

        def fetch_all(self):
            return []


        def upsert(self, **kwargs):
            self.saved.append(kwargs)
            return True

    class FakeTradeRepository:
        def fetch_active_trades(self):
            return []

    class FakePlanRepository:
        def __init__(self):
            self.saved = []

        def save_plan(self, plan):
            self.saved.append(dict(plan))
            return 501

    watchlist = FakeWatchlistRepository()
    plans = FakePlanRepository()

    scanner = DailyScanner(
        stock_repo=FakeStockRepository(),
        watchlist_repo=watchlist,
        market_data_provider=FakeProvider(),
        symbol_resolver=FakeResolver(),
        plan_repo=plans,
    )

    try:
        summary = scanner.run()
    finally:
        scanner.close()

    assert summary["status"] == "COMPLETED"
    assert summary["total_symbols"] == 1
    assert summary["scanned"] == 1
    assert summary["failed"] == 0
    assert len(watchlist.saved) == 1
    assert len(plans.saved) == 1
    assert plans.saved[0]["atr"] == indicators["atr"]
    assert summary["results"][0]["swing_plan_id"] == 501

    print("Candle normalization: OK")
    print("EMA20/EMA50/EMA200 calculation: OK")
    print("RSI calculation: OK")
    print("Minimum 200-candle validation: OK")
    print("Swing entry planning: OK")
    print("Confidence calculation: OK")
    print("Scan result construction: OK")
    print("Historical data processing: OK")
    print("Daily scanner integration: OK")
    print("Scanner swing-plan persistence with ATR: OK")


def test_daily_scanner_watchlist_status_exclusions():
    from core.daily_scanner import DailyScanner

    stock_rows = [
        {"symbol": f"S{index:03d}-EQ"}
        for index in range(105)
    ]

    class FakeStockRepository:
        def get_active_symbols(self):
            return list(stock_rows)

    class FakeWatchlistRepository:
        def fetch_all(self):
            return [
                {"symbol": "S000-EQ", "status": "WATCH"},
                {"symbol": "S001-EQ", "status": "TRIGGERED"},
                {"symbol": "S002-EQ", "status": "ARCHIVED"},
            ]

    class FakeTradeRepository:
        def fetch_active_trades(self):
            return [{"symbol": "S003-EQ", "status": "OPEN"}]

    class FakePlanRepository:
        pass

    scanner = DailyScanner(
        stock_repo=FakeStockRepository(),
        watchlist_repo=FakeWatchlistRepository(),
        trade_repo=FakeTradeRepository(),
        plan_repo=FakePlanRepository(),
    )

    first_hundred = scanner._read_scan_universe()
    watchlist_symbols, active_trade_symbols = scanner._read_exclusions()
    eligible, _, _ = scanner._filter_stocks(
        first_hundred,
        watchlist_symbols,
        active_trade_symbols,
    )
    eligible_symbols = {item["symbol"] for item in eligible}

    assert len(first_hundred) == 100
    assert first_hundred == stock_rows[:100]
    assert "S000-EQ" not in eligible_symbols
    assert "S001-EQ" not in eligible_symbols
    assert "S003-EQ" not in eligible_symbols
    assert "S002-EQ" in eligible_symbols
    assert "S100-EQ" not in eligible_symbols


def _stage_one_test_repo(db_path):
    from repositories.workflow_run_repository import WorkflowRunRepository

    sqlite3.connect(db_path).close()
    return WorkflowRunRepository(db_path=db_path)


def test_manual_stage_one_scan_decision_orchestration():
    from unittest.mock import patch
    from web.scan_control import WebScanController

    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "algo.db"
        repo = _stage_one_test_repo(db_path)
        calls = {"scan": 0, "decision": 0}

        class ImmediateThread:
            def __init__(self, target, args, **kwargs):
                self.target = target
                self.args = args

            def start(self):
                self.target(*self.args)

        class FakeScanner:
            def run(self, progress_callback=None):
                calls["scan"] += 1
                if progress_callback:
                    progress_callback({"processed": 1, "total": 1})
                return {
                    "status": "COMPLETED",
                    "scan_status": "COMPLETED",
                    "total_symbols": 1,
                    "eligible_symbols": 1,
                    "scanned": 1,
                    "failed": 0,
                    "results": [{"symbol": "TEST-EQ", "entry": 100}],
                }

        class FakeDecisionRunner:
            def run(self):
                calls["decision"] += 1
                return {
                    "status": "COMPLETED",
                    "processed": 1,
                    "approved": 1,
                    "held": 0,
                    "rejected": 0,
                    "failed": 0,
                }

        controller = WebScanController(
            run_repo=repo,
            scanner_factory=FakeScanner,
            decision_runner_factory=FakeDecisionRunner,
            thread_factory=ImmediateThread,
        )

        with patch("core.entry_executor.EntryExecutor.execute") as execute:
            first = controller.start()
            second = controller.start()
        execute.assert_not_called()
        first_run_id = first["run_id"]
        assert first["status"] == "COMPLETED"
        assert first["scan_status"] == "COMPLETED"
        assert first["operation_status"] == "COMPLETED"
        assert first["decision_status"] == "COMPLETED"
        assert first["scan_started_at"]
        assert first["scan_completed_at"]
        assert first["decision_started_at"]
        assert first["decision_completed_at"]
        assert first["results"] == [{"symbol": "TEST-EQ", "entry": 100}]
        assert first["decision_summary"]["approved"] == 1

        assert second["status"] == "COMPLETED"
        assert second["run_id"] != first_run_id
        assert calls == {"scan": 2, "decision": 2}

        connection = sqlite3.connect(db_path)
        try:
            count = connection.execute(
                "SELECT COUNT(*) FROM tradefriend_workflow_runs"
            ).fetchone()[0]
        finally:
            connection.close()
        assert count == 2


def test_manual_stage_one_decision_retry():
    from web.scan_control import WebScanController

    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "algo.db"
        repo = _stage_one_test_repo(db_path)
        calls = {"scan": 0, "decision": 0}

        class ImmediateThread:
            def __init__(self, target, args, **kwargs):
                self.target = target
                self.args = args

            def start(self):
                self.target(*self.args)

        class FakeScanner:
            def run(self, progress_callback=None):
                calls["scan"] += 1
                return {
                    "status": "COMPLETED",
                    "scan_status": "COMPLETED",
                    "scanned": 2,
                    "failed": 0,
                    "results": [{"symbol": "TEST-EQ"}],
                }

        class FlakyDecisionRunner:
            def run(self):
                calls["decision"] += 1
                if calls["decision"] == 1:
                    raise RuntimeError("Injected decision failure")
                return {"status": "COMPLETED", "approved": 1, "failed": 0}

        controller = WebScanController(
            run_repo=repo,
            scanner_factory=FakeScanner,
            decision_runner_factory=FlakyDecisionRunner,
            thread_factory=ImmediateThread,
        )
        failed_run = controller.start()

        assert failed_run["status"] == "COMPLETED"
        assert failed_run["scan_status"] == "COMPLETED"
        assert failed_run["operation_status"] == "DECISION_FAILED"
        assert failed_run["decision_status"] == "FAILED"
        assert "Injected decision failure" in failed_run["errors"]["decision"]
        assert failed_run["results"] == [{"symbol": "TEST-EQ"}]

        restored = WebScanController(
            run_repo=repo,
            scanner_factory=FakeScanner,
            decision_runner_factory=FlakyDecisionRunner,
            thread_factory=ImmediateThread,
        )
        assert restored.status()["run_id"] == failed_run["run_id"]
        assert restored.status()["scan_status"] == "COMPLETED"

        retried = restored.retry_decisions()
        assert retried["status"] == "COMPLETED"
        assert retried["scan_status"] == "COMPLETED"
        assert retried["operation_status"] == "COMPLETED"
        assert retried["decision_status"] == "COMPLETED"
        assert retried["results"] == [{"symbol": "TEST-EQ"}]
        assert calls == {"scan": 1, "decision": 2}


def test_manual_stage_one_failure_and_duplicate_clicks():
    from web.scan_control import WebScanController

    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "algo.db"
        repo = _stage_one_test_repo(db_path)
        calls = {"scan": 0, "decision": 0}

        class DeferredThread:
            created = []

            def __init__(self, target, args, **kwargs):
                self.target = target
                self.args = args
                self.started = False
                self.created.append(self)

            def start(self):
                self.started = True

            def run_target(self):
                self.target(*self.args)

        class PartialScanner:
            def run(self, progress_callback=None):
                calls["scan"] += 1
                return {
                    "status": "PARTIAL",
                    "scan_status": "PARTIAL",
                    "scanned": 1,
                    "failed": 1,
                    "results": [{"symbol": "GOOD-EQ"}],
                    "failed_symbols": [{"symbol": "BAD-EQ", "error": "offline"}],
                }

        class MustNotRunDecisionRunner:
            def run(self):
                calls["decision"] += 1
                raise AssertionError("DecisionRunner must not run after partial scan")

        controller = WebScanController(
            run_repo=repo,
            scanner_factory=PartialScanner,
            decision_runner_factory=MustNotRunDecisionRunner,
            thread_factory=DeferredThread,
        )
        first = controller.start()
        second = controller.start()
        assert first["status"] == "RUNNING"
        assert second["status"] == "RUNNING"
        assert len(DeferredThread.created) == 1

        DeferredThread.created[0].run_target()
        final = controller.status()
        assert final["status"] == "PARTIAL"
        assert final["status"] == final["scan_status"]
        assert final["scan_status"] == "PARTIAL"
        assert final["operation_status"] == "SCAN_PARTIAL"
        assert final["decision_status"] == "NOT_STARTED"
        assert final["results"] == [{"symbol": "GOOD-EQ"}]
        assert calls == {"scan": 1, "decision": 0}


def test_manual_stage_one_legacy_status_compatibility():
    from web.scan_control import WebScanController

    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "algo.db"
        repo = _stage_one_test_repo(db_path)
        controller_ref = {}
        observed = {}

        class ImmediateThread:
            def __init__(self, target, args, **kwargs):
                self.target = target
                self.args = args

            def start(self):
                self.target(*self.args)

        class FakeScanner:
            def run(self, progress_callback=None):
                return {"status": "COMPLETED", "scan_status": "COMPLETED"}

        class InspectingDecisionRunner:
            def run(self):
                state = controller_ref["controller"].status()
                observed.update({
                    "status": state["status"],
                    "scan_status": state["scan_status"],
                    "operation_status": state["operation_status"],
                })
                return {"status": "COMPLETED"}

        controller = WebScanController(
            run_repo=repo,
            scanner_factory=FakeScanner,
            decision_runner_factory=InspectingDecisionRunner,
            thread_factory=ImmediateThread,
        )
        controller_ref["controller"] = controller

        result = controller.start()
        assert observed == {
            "status": "COMPLETED",
            "scan_status": "COMPLETED",
            "operation_status": "RUNNING",
        }
        assert result["status"] == "COMPLETED"
        assert result["scan_status"] == "COMPLETED"
        assert result["operation_status"] == "COMPLETED"


def test_manual_stage_one_thread_launch_failures():
    from web.scan_control import WebScanController

    class ConstructorFailure:
        def __init__(self, *args, **kwargs):
            raise RuntimeError("Injected thread construction failure")

    class StartFailure:
        def __init__(self, *args, **kwargs):
            pass

        def start(self):
            raise RuntimeError("Injected thread start failure")

    for factory in (ConstructorFailure, StartFailure):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "algo.db"
            repo = _stage_one_test_repo(db_path)

            class MustNotRunScanner:
                def run(self, progress_callback=None):
                    raise AssertionError("Scanner should not start")

            controller = WebScanController(
                run_repo=repo,
                scanner_factory=MustNotRunScanner,
                decision_runner_factory=lambda: None,
                thread_factory=factory,
            )
            state = controller.start()

            assert state["status"] == "FAILED"
            assert state["scan_status"] == "FAILED"
            assert state["operation_status"] == "FAILED"
            assert state["decision_status"] == "NOT_STARTED"
            assert "Injected thread" in state["errors"]["scan"]
            assert state["completed_at"]

    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "algo.db"
        repo = _stage_one_test_repo(db_path)
        scanner_calls = {"count": 0}

        class ImmediateThread:
            def __init__(self, target, args, **kwargs):
                self.target = target
                self.args = args

            def start(self):
                self.target(*self.args)

        class CompletedScanner:
            def run(self, progress_callback=None):
                scanner_calls["count"] += 1
                return {"status": "COMPLETED", "scan_status": "COMPLETED"}

        class FailedDecisionRunner:
            def run(self):
                raise RuntimeError("Injected decision failure")

        controller = WebScanController(
            run_repo=repo,
            scanner_factory=CompletedScanner,
            decision_runner_factory=FailedDecisionRunner,
            thread_factory=ImmediateThread,
        )
        controller.start()
        controller._thread_factory = ConstructorFailure
        state = controller.retry_decisions()

        assert state["status"] == "COMPLETED"
        assert state["scan_status"] == "COMPLETED"
        assert state["operation_status"] == "DECISION_FAILED"
        assert state["decision_status"] == "FAILED"
        assert "Injected thread construction failure" in state["errors"]["decision"]
        assert scanner_calls["count"] == 1


def test_workflow_pages_navigation_and_backend_reuse():
    from web.main import NAV_GROUPS, app

    primary = next(group for group in NAV_GROUPS if group.get("kind") == "primary")
    top_items = primary["items"]
    operation = next(item for item in top_items if item["key"] == "operation")
    assert [item["label"] for item in top_items] == [
        "Dashboard", "Operation", "Trade History", "Order History"
    ]
    assert [item["label"] for item in operation["items"]] == [
        "Scanner", "Watchlist & Entry Evaluation", "Trade Monitor"
    ]
    assert operation["keys"] == ["scanner", "watchlist-entry", "trade-monitor"]

    route_paths = {getattr(route, "path", None) for route in app.routes}
    assert {
        "/", "/dashboard", "/scanner", "/watchlist-entry",
        "/trade-monitor", "/trade-history", "/order-history",
        "/scheduler", "/api/scan/start", "/api/scan/status",
        "/api/scan/retry-decisions", "/api/watchlist/evaluate-entries",
    } <= route_paths

    templates = ROOT / "web" / "templates"
    dashboard = (templates / "dashboard.html").read_text(encoding="utf-8")
    scanner = (templates / "scanner.html").read_text(encoding="utf-8")
    watchlist = (templates / "watchlist_entry.html").read_text(encoding="utf-8")
    monitor = (templates / "trade_monitor.html").read_text(encoding="utf-8")

    assert "{{ watchlist_count }}" in dashboard
    assert "{{ trade_counts.READY }}" in dashboard
    assert "{{ trade_counts.OPEN }}" in dashboard
    assert "{{ trade_counts.PARTIAL }}" in dashboard
    assert "Wins / Losses" not in dashboard
    assert "Realized PnL" not in dashboard
    assert "Workflow" not in dashboard
    assert "evaluateWatchlistEntries" not in dashboard
    assert "/api/scan/start" in scanner
    assert "/api/scan/status" in scanner
    assert "/api/scan/retry-decisions" in scanner
    assert 'data.operation_status === "RUNNING"' in scanner
    assert "/api/watchlist/evaluate-entries" in watchlist
    assert "watchlistPageSize" in watchlist
    assert "item.validations" in watchlist
    assert "Start Trade Monitor" in monitor and "Stop Trade Monitor" in monitor
    assert "disabled" in monitor
    assert "not implemented yet" in monitor


def test_dashboard_uses_repository_counts():
    import asyncio
    from unittest.mock import patch
    from web import main as web_main

    class FakeWatchlistRepository:
        def fetch_all(self):
            return [
                {"symbol": "AAA", "status": "WATCH"},
                {"symbol": "BBB", "status": "ARCHIVED"},
                {"symbol": "CCC", "status": "WAITING"},
            ]

        def close(self):
            pass

    db_one_results = iter([
        {"total_capital": 1000, "max_swing_capital": 500,
         "available_swing_capital": 350},
        {"total_pnl": 12, "wins": 2, "losses": 1},
    ])

    def fake_render(request, template, key, title, description, **data):
        return {"template": template, "data": data}

    with patch.object(web_main, "db_one", side_effect=lambda *args: next(db_one_results)), \
         patch.object(web_main, "db_rows", return_value=[
             {"status": "READY", "total": 3},
             {"status": "OPEN", "total": 2},
             {"status": "PARTIAL", "total": 1},
         ]), \
         patch.object(web_main, "WatchlistRepository", return_value=FakeWatchlistRepository()), \
         patch.object(web_main, "render", side_effect=fake_render), \
         patch.object(web_main.scheduler_controller, "status", return_value={"state": "STOPPED"}):
        result = asyncio.run(web_main.dashboard(None))

    data = result["data"]
    assert data["watchlist_count"] == 2
    assert data["trade_counts"] == {"READY": 3, "OPEN": 2, "PARTIAL": 1}


def test_entry_executor():
    from copy import deepcopy
    from core.entry_executor import EntryExecutor

    class FakeTradeRepository:
        def __init__(self):
            self.trade = {
                "id": 101,
                "symbol": "TEST-EQ",
                "side": "BUY",
                "qty": 5,
                "entry": 250,
                "status": "READY",
            }

        def fetch_by_id(self, trade_id):
            return deepcopy(self.trade) if trade_id == 101 else None

        def promote_if_ready(self, trade_id):
            if self.trade["status"] != "READY":
                return False
            self.trade["status"] = "ENTRY_IN_PROGRESS"
            return True

    class FakeOrderRepository:
        def __init__(self):
            self.orders = []
            self.audits = []

        def fetch_by_trade(self, trade_id):
            return [
                order for order in self.orders
                if order["trade_id"] == trade_id
            ]

        def create_order(self, order):
            self.orders.append(dict(order))
            return len(self.orders)

        def update_order_status(self, **kwargs):
            return True

        def record_audit(self, audit):
            self.audits.append(dict(audit))
            return len(self.audits)

        def fetch_exit_reason(self, trade_id, broker_order_id):
            for audit in reversed(self.audits):
                if audit.get("trade_id") != trade_id:
                    continue

                if audit.get("resolved_id") != broker_order_id:
                    continue

                payload = audit.get("request_payload") or {}

                if isinstance(payload, str):
                    import json
                    try:
                        payload = json.loads(payload)
                    except json.JSONDecodeError:
                        return None

                return payload.get("reason")

            return None

    trade_repo = FakeTradeRepository()
    order_repo = FakeOrderRepository()

    executor = EntryExecutor(trade_repo, order_repo)

    # Successful PAPER entry
    result = executor.execute(101, paper_fill_price=250)

    assert result["success"] is True
    assert result["order_mode"] == "PAPER"
    assert result["status"] == "PENDING"
    assert trade_repo.trade["status"] == "ENTRY_IN_PROGRESS"
    assert len(order_repo.orders) == 1
    assert len(order_repo.audits) == 1

    # Duplicate submission blocked by trade status
    duplicate = executor.execute(101)
    assert duplicate["success"] is False
    assert len(order_repo.orders) == 1

    # Unknown trade rejected
    missing = executor.execute(999)
    assert missing["success"] is False

    # Existing pending entry blocks another order
    trade_repo.trade["status"] = "READY"
    blocked = executor.execute(101)
    assert blocked["success"] is False
    assert len(order_repo.orders) == 1

    print("PAPER entry execution: OK")
    print("Trade lifecycle transition: OK")
    print("Duplicate entry protection: OK")
    print("Unknown trade rejection: OK")
    print("Existing pending order protection: OK")



def test_watchlist_entry_evaluation():
    from copy import deepcopy
    from unittest.mock import patch
    from datetime import date, timedelta

    from core.watchlist_entry_service import WatchlistEntryService

    class FakeWatchlistRepository:
        def __init__(self, items):
            self.items = deepcopy(items)

        def fetch_all(self):
            return deepcopy(self.items)

    class FakeSwingPlanRepository:
        def __init__(self, status="APPROVED", expiry_date=None,
                     exists=True, latest_plan_id=501):
            self.status = status
            self.expiry_date = expiry_date
            self.exists = exists
            self.latest_plan_id = latest_plan_id

        def get_valid_approved_plan_ids(self, today):
            if (
                self.exists
                and self.status == "APPROVED"
                and (
                    self.expiry_date is None
                    or self.expiry_date >= today
                )
            ):
                return [501]
            return []

        def fetch_by_id(self, plan_id):
            if not self.exists or plan_id != 501:
                return None
            return {
                "id": 501,
                "symbol": "TEST-EQ",
                "status": self.status,
                "expiry_date": self.expiry_date,
            }

        def get_latest_approved_plan_id_by_symbol(self, symbol):
            return self.latest_plan_id

    class FakeTradeRepository:
        def __init__(self, trades):
            self.trades = deepcopy(trades)

        def fetch_active_trades(self):
            return deepcopy(self.trades)

    class FakeQuoteProvider:
        def __init__(self, ltp, returned_symbol="TEST"):
            self.ltp = ltp
            self.returned_symbol = returned_symbol

        def get_ltp(self, **kwargs):
            return {
                "ltp": self.ltp,
                "symbol": "TEST-EQ",
                "response_symbol": self.returned_symbol,
                "source": "TEST",
            }

    class FakeEntryExecutor:
        def __init__(self, order_repo):
            self.calls = []
            self.order_repo = order_repo

        def execute(self, trade_id, paper_fill_price=None):
            self.calls.append((trade_id, paper_fill_price))
            self.order_repo.orders.append({
                "id": 701,
                "trade_id": trade_id,
                "leg_type": "ENTRY",
                "broker": "PAPER",
                "order_mode": "PAPER",
                "qty": 5,
                "status": "PENDING",
                "paper_fill_qty": 5,
                "paper_fill_price": paper_fill_price,
            })
            return {"success": True, "order_id": 701}

    class FakeOrderRepository:
        def __init__(self, include_pending=False):
            self.orders = []
            if include_pending:
                self.orders.append({
                    "id": 700,
                    "trade_id": 101,
                    "leg_type": "ENTRY",
                    "broker": "PAPER",
                    "order_mode": "PAPER",
                    "qty": 5,
                    "status": "PENDING",
                    "paper_fill_qty": 5,
                    "paper_fill_price": 100,
                })

        def fetch_by_trade(self, trade_id):
            return deepcopy([
                order for order in self.orders
                if order["trade_id"] == trade_id
            ])

    class FakeReconciler:
        def reconcile_order(self, order):
            return "reconciled"

    def make_service(
        ltp,
        trade_status="READY",
        watchlist_status="ACTIVE",
        include_pending=False,
        plan_status="APPROVED",
        expiry_date=None,
        plan_exists=True,
        latest_plan_id=501,
        returned_symbol="TEST",
    ):
        watchlist_repo = FakeWatchlistRepository([{
            "id": 11, "symbol": "TEST-EQ", "status": watchlist_status,
        }])
        trade_repo = FakeTradeRepository([{
            "id": 101,
            "symbol": "TEST-EQ",
            "side": "BUY",
            "status": trade_status,
            "swing_plan_id": 501,
            "planned_entry": 100,
            "entry": 100,
        }])
        order_repo = FakeOrderRepository(include_pending)
        executor = FakeEntryExecutor(order_repo)
        service = WatchlistEntryService(
            watchlist_repo=watchlist_repo,
            swing_plan_repo=FakeSwingPlanRepository(
                status=plan_status,
                expiry_date=expiry_date,
                exists=plan_exists,
                latest_plan_id=latest_plan_id,
            ),
            trade_repo=trade_repo,
            quote_provider=FakeQuoteProvider(ltp, returned_symbol),
            entry_executor=executor,
            order_repo=order_repo,
            order_reconciler_factory=lambda status_provider: FakeReconciler(),
        )
        return service, watchlist_repo, executor, order_repo

    with patch("config.trading_config.PAPER_TRADE", True):
        for ltp in (100, 102):
            service, _, executor, _ = make_service(ltp)
            result = service.evaluate()
            item = result["results"][0]
            assert item["status"] == "EXECUTED"
            assert item["validations"]["entry_range_match"]["status"] == "PASSED"
            assert item["validations"]["quote_valid"]["status"] == "PASSED"
            assert item["returned_quote_symbol"] == "TEST"
            assert result["summary"]["fully_evaluated"] == 1
            assert executor.calls == [(101, float(ltp))]

        for ltp in (99.99, 102.01):
            service, watchlist_repo, executor, _ = make_service(ltp)
            original_items = deepcopy(watchlist_repo.items)
            result = service.evaluate()
            item = result["results"][0]
            assert item["status"] == "WAITING"
            assert item["validations"]["entry_range_match"]["status"] == "FAILED"
            assert executor.calls == []
            assert watchlist_repo.items == original_items

        service, watchlist_repo, executor, _ = make_service(
            99, watchlist_status="WAITING"
        )
        original_items = deepcopy(watchlist_repo.items)
        result = service.evaluate()
        assert result["results"][0]["status"] == "WAITING"
        assert watchlist_repo.items == original_items
        assert executor.calls == []

        service, _, executor, _ = make_service(100, watchlist_status="ARCHIVED")
        result = service.evaluate()
        assert result["results"] == []
        assert result["summary"]["total"] == 0
        assert executor.calls == []

        for status in ("OPEN", "PARTIAL"):
            service, _, executor, _ = make_service(
                100,
                trade_status=status,
                include_pending=False,
            )
            result = service.evaluate()
            assert result["results"][0]["status"] == "ALREADY_ACTIVE"
            assert executor.calls == []

        service, _, executor, _ = make_service(
            100,
            trade_status="ENTRY_IN_PROGRESS",
            include_pending=True,
        )
        result = service.evaluate()
        assert result["results"][0]["status"] == "EXECUTED"
        assert result["results"][0]["recovered"] is True
        assert executor.calls == []

        expired = (date.today() - timedelta(days=1)).isoformat()
        service, _, executor, _ = make_service(100, expiry_date=expired)
        expired_result = service.evaluate()["results"][0]
        assert expired_result["status"] == "SKIPPED"
        assert expired_result["validations"]["plan_exists"]["status"] == "PASSED"
        assert expired_result["validations"]["plan_approved"]["status"] == "PASSED"
        assert expired_result["validations"]["plan_not_expired"]["status"] == "FAILED"
        assert expired_result["validations"]["latest_approved_plan"]["status"] == "NOT_CHECKED"
        assert expired_result["validations"]["quote_valid"]["status"] == "NOT_CHECKED"
        assert executor.calls == []

        service, _, executor, _ = make_service(100, plan_status="PLANNED")
        invalid_plan = service.evaluate()["results"][0]
        assert invalid_plan["validations"]["plan_approved"]["status"] == "FAILED"
        assert invalid_plan["validations"]["quote_valid"]["status"] == "NOT_CHECKED"
        assert executor.calls == []

        service, _, executor, _ = make_service(
            100, returned_symbol="OTHER"
        )
        mismatched_quote = service.evaluate()["results"][0]
        assert mismatched_quote["status"] == "PROCESSING_ERROR"
        assert mismatched_quote["validations"]["quote_valid"]["status"] == "FAILED"
        assert mismatched_quote["validations"]["entry_range_match"]["status"] == "NOT_CHECKED"
        assert mismatched_quote["returned_quote_symbol"] == "OTHER"
        assert executor.calls == []

        service, _, executor, _ = make_service(
            100, returned_symbol=None
        )
        missing_quote_symbol = service.evaluate()["results"][0]
        assert missing_quote_symbol["status"] == "PROCESSING_ERROR"
        assert missing_quote_symbol["validations"]["quote_valid"]["status"] == "FAILED"
        assert missing_quote_symbol["returned_quote_symbol"] is None
        assert executor.calls == []

        service, _, executor, _ = make_service(
            100, trade_status="OPEN", include_pending=False
        )
        active = service.evaluate()["results"][0]
        assert active["status"] == "ALREADY_ACTIVE"
        assert active["validations"]["active_trade_detected"]["status"] == "FAILED"
        assert active["validations"]["pending_order_detected"]["status"] == "PASSED"
        assert executor.calls == []

        service, _, executor, _ = make_service(100, include_pending=True)
        pending = service.evaluate()["results"][0]
        assert pending["status"] == "PENDING_RECONCILIATION"
        assert pending["validations"]["pending_order_detected"]["status"] == "FAILED"
        assert executor.calls == []


def test_watchlist_paper_entry_recovery():
    from copy import deepcopy
    from unittest.mock import patch

    from core.watchlist_entry_service import WatchlistEntryService

    trade = {
        "id": 101,
        "symbol": "TEST-EQ",
        "side": "BUY",
        "status": "ENTRY_IN_PROGRESS",
        "swing_plan_id": 501,
        "planned_entry": 100,
        "entry": 100,
    }

    class FakeWatchlistRepository:
        def fetch_all(self):
            return [{"symbol": "TEST-EQ", "status": "WATCH"}]

    class FakeSwingPlanRepository:
        def get_valid_approved_plan_ids(self, today):
            return [501]

        def get_latest_approved_plan_id_by_symbol(self, symbol):
            return 501

    class FakeTradeRepository:
        def fetch_active_trades(self):
            return [deepcopy(trade)]

    class FakeQuoteProvider:
        def get_ltp(self, **kwargs):
            raise AssertionError("Recovery must use the stored PAPER fill.")

    class FakeEntryExecutor:
        def __init__(self):
            self.calls = []

        def execute(self, trade_id, paper_fill_price=None):
            self.calls.append((trade_id, paper_fill_price))
            raise AssertionError("Recovery must not create another order.")

    class FakeOrderRepository:
        def __init__(self):
            self.orders = [{
                "id": 901,
                "trade_id": 101,
                "leg_type": "ENTRY",
                "broker": "PAPER",
                "order_mode": "PAPER",
                "qty": 5,
                "filled_qty": 0,
                "status": "PENDING",
                "paper_fill_qty": 5,
                "paper_fill_price": 100.75,
            }]
            self.create_calls = 0

        def fetch_by_trade(self, trade_id):
            return deepcopy([
                order for order in self.orders
                if order["trade_id"] == trade_id
            ])

        def create_order(self, order):
            self.create_calls += 1
            raise AssertionError("A recovery attempt must reuse order 901.")

    class RecoveryReconciler:
        def __init__(self):
            self.calls = []

        def reconcile_order(self, order):
            self.calls.append(deepcopy(order))

            if len(self.calls) == 1:
                raise RuntimeError("Temporary reconciliation failure")

            trade["status"] = "OPEN"
            order_repo.orders[0]["status"] = "FILLED"
            return "reconciled"

    order_repo = FakeOrderRepository()
    executor = FakeEntryExecutor()
    reconciler = RecoveryReconciler()
    service = WatchlistEntryService(
        watchlist_repo=FakeWatchlistRepository(),
        swing_plan_repo=FakeSwingPlanRepository(),
        trade_repo=FakeTradeRepository(),
        quote_provider=FakeQuoteProvider(),
        entry_executor=executor,
        order_repo=order_repo,
        order_reconciler_factory=lambda status_provider: reconciler,
    )

    with patch("config.trading_config.PAPER_TRADE", True):
        first = service.evaluate()
        assert first["results"][0]["status"] == "PENDING_RECONCILIATION"

        recovered = service.evaluate()
        assert recovered["results"][0]["status"] == "EXECUTED"
        assert recovered["results"][0]["recovered"] is True
        assert recovered["results"][0]["order_id"] == 901
        assert recovered["results"][0]["filled_qty"] == 5
        assert recovered["results"][0]["average_price"] == 100.75

        repeated = service.evaluate()
        assert repeated["results"][0]["status"] == "ALREADY_ACTIVE"

    assert [order["id"] for order in reconciler.calls] == [901, 901]
    assert all(order["paper_fill_qty"] == 5 for order in reconciler.calls)
    assert all(order["paper_fill_price"] == 100.75 for order in reconciler.calls)
    assert executor.calls == []
    assert order_repo.create_calls == 0
    assert [order["id"] for order in order_repo.orders] == [901]


def test_duplicate_paper_entry_fill_sqlite():
    from core.order_reconciler import OrderReconciler
    from repositories.settings_repository import SettingsRepository
    from repositories.trade_repository import TradeRepository

    with tempfile.TemporaryDirectory() as temp_dir:
        db_path = Path(temp_dir) / "paper_entry_reconciliation.db"
        conn = sqlite3.connect(db_path)
        conn.execute("""
            CREATE TABLE tradefriend_trades (
                id INTEGER PRIMARY KEY,
                entry REAL,
                sl REAL,
                qty INTEGER,
                initial_qty INTEGER,
                remaining_qty INTEGER,
                position_value REAL,
                risk_amount REAL,
                status TEXT,
                updated_at TEXT
            )
        """)
        conn.execute("""
            CREATE TABLE tradefriend_applied_order_fills (
                order_id TEXT PRIMARY KEY,
                trade_id INTEGER NOT NULL,
                cumulative_qty INTEGER NOT NULL DEFAULT 0,
                cumulative_value REAL NOT NULL DEFAULT 0,
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """)
        conn.execute("""
            INSERT INTO tradefriend_trades
                (id, entry, sl, qty, initial_qty, remaining_qty,
                 position_value, risk_amount, status)
            VALUES (101, 100, 95, 5, 5, 5, 500, 25, 'ENTRY_IN_PROGRESS')
        """)
        conn.execute("""
            CREATE TABLE tradefriend_settings (
                id INTEGER PRIMARY KEY,
                available_swing_capital REAL,
                updated_on TEXT
            )
        """)
        conn.execute("""
            INSERT INTO tradefriend_settings
                (id, available_swing_capital) VALUES (1, 10000)
        """)
        conn.commit()
        conn.close()

        def connect_trade_db():
            connection = sqlite3.connect(str(db_path))
            connection.row_factory = sqlite3.Row
            return connection

        trade_repo = TradeRepository.__new__(TradeRepository)
        trade_repo.db_path = str(db_path)
        trade_repo._connect = connect_trade_db

        class FakeOrderRepository:
            def update_order_status(self, **kwargs):
                return True

            def update_reconciliation(self, **kwargs):
                return True

        settings_repo = SettingsRepository.__new__(SettingsRepository)
        settings_repo.db_path = str(db_path)
        reconciler = OrderReconciler(
            order_repo=FakeOrderRepository(),
            trade_repo=trade_repo,
            status_provider=lambda order: {
                "status": "complete",
                "filled_qty": 5,
                "avg_price": 100,
            },
            settings_repo=settings_repo,
            trade_finalizer=object(),
        )
        order = {
            "id": 701,
            "trade_id": 101,
            "leg_type": "ENTRY",
            "qty": 5,
            "filled_qty": 0,
            "recon_retry_count": 0,
        }

        assert reconciler.reconcile_order(order) == "reconciled"
        assert reconciler.reconcile_order(order) == "reconciled"

        conn = sqlite3.connect(db_path)
        trade = conn.execute(
            "SELECT qty, remaining_qty, position_value, status "
            "FROM tradefriend_trades WHERE id = 101"
        ).fetchone()
        capital = conn.execute(
            "SELECT available_swing_capital "
            "FROM tradefriend_settings WHERE id = 1"
        ).fetchone()[0]
        fill_count = conn.execute(
            "SELECT COUNT(*) FROM tradefriend_applied_order_fills "
            "WHERE order_id = '701'"
        ).fetchone()[0]
        conn.close()

        assert trade == (5, 5, 500, "OPEN")
        assert capital == 9500
        assert fill_count == 1


def _run_watchlist_recovery_after_accounting_failure(failure_stage):
    from core.order_reconciler import OrderReconciler
    from core.watchlist_entry_service import WatchlistEntryService
    from repositories.order_repository import OrderRepository
    from repositories.settings_repository import SettingsRepository
    from repositories.trade_repository import TradeRepository
    from unittest.mock import patch

    with tempfile.TemporaryDirectory() as temp_dir:
        db_path = Path(temp_dir) / "watchlist_recovery.db"
        conn = sqlite3.connect(db_path)
        conn.execute("""
            CREATE TABLE tradefriend_trades (
                id INTEGER PRIMARY KEY,
                symbol TEXT,
                side TEXT,
                entry REAL,
                sl REAL,
                qty INTEGER,
                initial_qty INTEGER,
                remaining_qty INTEGER,
                position_value REAL,
                risk_amount REAL,
                status TEXT,
                updated_at TEXT
            )
        """)
        conn.execute("""
            CREATE TABLE tradefriend_applied_order_fills (
                order_id TEXT PRIMARY KEY,
                trade_id INTEGER NOT NULL,
                cumulative_qty INTEGER NOT NULL DEFAULT 0,
                cumulative_value REAL NOT NULL DEFAULT 0,
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """)
        conn.execute("""
            INSERT INTO tradefriend_trades
                (id, symbol, side, entry, sl, qty, initial_qty,
                 remaining_qty, position_value, risk_amount, status)
            VALUES
                (101, 'TEST-EQ', 'BUY', 100, 95, 5, 5, 5, 500, 25,
                 'ENTRY_IN_PROGRESS')
        """)
        conn.execute("""
            CREATE TABLE tradefriend_settings (
                id INTEGER PRIMARY KEY,
                available_swing_capital REAL,
                updated_on TEXT
            )
        """)
        conn.execute("""
            INSERT INTO tradefriend_settings
                (id, available_swing_capital) VALUES (1, 10000)
        """)
        conn.execute("""
            CREATE TABLE tradefriend_orders (
                id INTEGER PRIMARY KEY,
                trade_id INTEGER NOT NULL,
                broker TEXT NOT NULL,
                broker_order_id TEXT NOT NULL,
                leg_type TEXT NOT NULL,
                order_mode TEXT NOT NULL,
                side TEXT NOT NULL,
                qty INTEGER NOT NULL,
                filled_qty INTEGER DEFAULT 0,
                avg_price REAL,
                status TEXT NOT NULL,
                rejection_reason TEXT,
                recon_retry_count INTEGER DEFAULT 0,
                recon_error TEXT,
                last_reconciled_at TEXT,
                created_on TEXT,
                updated_on TEXT,
                paper_fill_qty INTEGER,
                paper_fill_price REAL,
                paper_fill_at TEXT
            )
        """)
        conn.execute("""
            INSERT INTO tradefriend_orders
                (id, trade_id, broker, broker_order_id, leg_type,
                 order_mode, side, qty, filled_qty, status,
                 paper_fill_qty, paper_fill_price)
            VALUES
                (701, 101, 'PAPER', 'PAPER-RECOVERY-701', 'ENTRY',
                 'PAPER', 'BUY', 5, 0, 'PENDING', 5, 100)
        """)
        conn.commit()
        conn.close()

        def connect_trade_db():
            connection = sqlite3.connect(str(db_path))
            connection.row_factory = sqlite3.Row
            return connection

        trade_repo = TradeRepository.__new__(TradeRepository)
        trade_repo.db_path = str(db_path)
        trade_repo._connect = connect_trade_db

        settings_repo = SettingsRepository.__new__(SettingsRepository)
        settings_repo.db_path = str(db_path)

        order_repo = OrderRepository.__new__(OrderRepository)
        order_repo.db_path = str(db_path)

        if failure_stage == "capital":
            apply_capital = settings_repo.apply_order_capital_fill
            failure = {"pending": True}

            def fail_capital_once(*args, **kwargs):
                if failure["pending"]:
                    failure["pending"] = False
                    raise RuntimeError("Injected capital checkpoint failure")
                return apply_capital(*args, **kwargs)

            settings_repo.apply_order_capital_fill = fail_capital_once

        elif failure_stage == "order_status":
            update_order_status = order_repo.update_order_status
            failure = {"pending": True}

            def fail_status_once(**kwargs):
                if failure["pending"]:
                    failure["pending"] = False
                    return False
                return update_order_status(**kwargs)

            order_repo.update_order_status = fail_status_once

        else:
            raise ValueError(f"Unknown failure stage: {failure_stage}")

        class FakeWatchlistRepository:
            def fetch_all(self):
                return [{"symbol": "TEST-EQ", "status": "WATCH"}]

        class FakeSwingPlanRepository:
            def get_valid_approved_plan_ids(self, today):
                return [501]

            def get_latest_approved_plan_id_by_symbol(self, symbol):
                return 501

        class FakeQuoteProvider:
            def get_ltp(self, **kwargs):
                raise AssertionError("Recovery must use the persisted fill.")

        class FakeEntryExecutor:
            def __init__(self):
                self.calls = []

            def execute(self, trade_id, paper_fill_price=None):
                self.calls.append((trade_id, paper_fill_price))
                raise AssertionError("Recovery must not submit another order.")

        executor = FakeEntryExecutor()

        def reconciler_factory(status_provider):
            return OrderReconciler(
                order_repo=order_repo,
                trade_repo=trade_repo,
                status_provider=status_provider,
                settings_repo=settings_repo,
                trade_finalizer=object(),
            )

        service = WatchlistEntryService(
            watchlist_repo=FakeWatchlistRepository(),
            swing_plan_repo=FakeSwingPlanRepository(),
            trade_repo=trade_repo,
            quote_provider=FakeQuoteProvider(),
            entry_executor=executor,
            order_repo=order_repo,
            order_reconciler_factory=reconciler_factory,
        )

        with patch("config.trading_config.PAPER_TRADE", True):
            initial = service.evaluate()
            assert (
                initial["results"][0]["status"]
                == "PENDING_RECONCILIATION"
            )

            conn = sqlite3.connect(db_path)
            first_state = conn.execute("""
                SELECT t.status, o.status, s.available_swing_capital
                FROM tradefriend_trades AS t
                JOIN tradefriend_orders AS o ON o.trade_id = t.id
                JOIN tradefriend_settings AS s ON s.id = 1
                WHERE t.id = 101 AND o.id = 701
            """).fetchone()
            conn.close()

            assert first_state[0] == "OPEN"
            assert first_state[1] == "PENDING"
            expected_capital = 10000 if failure_stage == "capital" else 9500
            assert first_state[2] == expected_capital

            recovered = service.evaluate()
            assert recovered["results"][0]["status"] == "EXECUTED"
            assert recovered["results"][0]["recovered"] is True
            assert recovered["results"][0]["order_id"] == 701

            repeated = service.evaluate()
            assert repeated["results"][0]["status"] == "ALREADY_ACTIVE"

        conn = sqlite3.connect(db_path)
        trade = conn.execute("""
            SELECT status, qty, remaining_qty, position_value
            FROM tradefriend_trades WHERE id = 101
        """).fetchone()
        order = conn.execute("""
            SELECT status, filled_qty, paper_fill_qty, paper_fill_price
            FROM tradefriend_orders WHERE id = 701
        """).fetchone()
        capital = conn.execute("""
            SELECT available_swing_capital
            FROM tradefriend_settings WHERE id = 1
        """).fetchone()[0]
        trade_fill_count = conn.execute("""
            SELECT COUNT(*) FROM tradefriend_applied_order_fills
            WHERE order_id = '701'
        """).fetchone()[0]
        capital_fill_count = conn.execute("""
            SELECT COUNT(*) FROM tradefriend_order_capital
            WHERE order_id = 701 AND leg_type = 'ENTRY'
        """).fetchone()[0]
        order_count = conn.execute(
            "SELECT COUNT(*) FROM tradefriend_orders WHERE trade_id = 101"
        ).fetchone()[0]
        conn.close()

        assert trade == ("OPEN", 5, 5, 500)
        assert order == ("FILLED", 5, 5, 100)
        assert capital == 9500
        assert trade_fill_count == 1
        assert capital_fill_count == 1
        assert order_count == 1
        assert executor.calls == []


def test_watchlist_recovery_after_trade_accounting():
    _run_watchlist_recovery_after_accounting_failure("capital")


def test_watchlist_recovery_after_capital_accounting():
    _run_watchlist_recovery_after_accounting_failure("order_status")


def test_order_reconciler():
    from unittest.mock import MagicMock
    from core.order_reconciler import OrderReconciler

    class FakeOrderRepository:
        def __init__(self):
            self.updated = []
            self.reconciliation = []
            self.pending = []

        def fetch_pending_reconciliation(self, limit=100):
            return self.pending[:limit]

        def update_order_status(self, *args, **kwargs):
            self.updated.append((args, kwargs))
            return True

        def update_reconciliation(self, *args, **kwargs):
            self.reconciliation.append((args, kwargs))
            return True

    class FakeTradeRepository:
        def __init__(self):
            self.fills = []

        def apply_entry_fill(self, *args, **kwargs):
            self.fills.append((args, kwargs))
            return True

    def get_fill_values(fill):
        args, kwargs = fill

        trade_id = kwargs.get(
            "trade_id", args[0] if len(args) > 0 else None
        )
        filled_qty = kwargs.get(
            "filled_qty", args[1] if len(args) > 1 else None
        )
        avg_price = kwargs.get(
            "avg_price", args[2] if len(args) > 2 else None
        )
        complete = kwargs.get(
            "complete", args[3] if len(args) > 3 else False
        )

        return trade_id, filled_qty, avg_price, complete

    order_repo = FakeOrderRepository()
    trade_repo = FakeTradeRepository()
    trade_finalizer = MagicMock()

    response = {
        "status": "complete",
        "filled_qty": 5,
        "avg_price": 250,
    }

    reconciler = OrderReconciler(
        order_repo,
        trade_repo,
        lambda order: response,
        trade_finalizer=trade_finalizer,
    )

    order = {
        "id": 1,
        "trade_id": 101,
        "leg_type": "ENTRY",
        "qty": 5,
        "recon_retry_count": 0,
    }

    # Full fill
    result = reconciler.reconcile_order(order)

    assert result == "reconciled"
    assert len(order_repo.updated) == 1
    assert len(trade_repo.fills) == 1

    trade_id, qty, price, complete = get_fill_values(
        trade_repo.fills[0]
    )

    assert trade_id == 101
    assert qty == 5
    assert price == 250.0
    assert complete is True

    # Successful reconciliation resets retry count
    reset_args, reset_kwargs = order_repo.reconciliation[-1]
    assert reset_kwargs["retry_count"] == 0
    assert reset_kwargs["error"] is None

    # Partial fill
    response.update({
        "status": "open",
        "filled_qty": 2,
        "avg_price": 251,
    })

    result = reconciler.reconcile_order(order)

    assert result == "reconciled"
    assert len(trade_repo.fills) == 2

    trade_id, qty, price, complete = get_fill_values(
        trade_repo.fills[1]
    )

    assert trade_id == 101
    assert qty == 2
    assert price == 251.0
    assert complete is False

    # Invalid broker response
    response.update({
        "status": "unknown-status",
        "filled_qty": 0,
        "avg_price": 0,
    })

    try:
        reconciler.reconcile_order(order)
        raise AssertionError("Invalid broker status was accepted")
    except RuntimeError as exc:
        assert "Unsupported broker order status" in str(exc)

    assert len(trade_repo.fills) == 2

    # Failed reconciliation increments retry count
    failed_order = {
        "id": 2,
        "trade_id": 102,
        "leg_type": "ENTRY",
        "qty": 5,
        "recon_retry_count": 2,
    }

    order_repo.pending = [failed_order]

    def failing_status_provider(order):
        raise RuntimeError("Broker connection unavailable")

    failed_reconciler = OrderReconciler(
        order_repo,
        trade_repo,
        failing_status_provider,
        trade_finalizer=trade_finalizer,
    )

    results = failed_reconciler.reconcile_pending()

    assert results["total"] == 1
    assert results["failed"] == 1

    retry_args, retry_kwargs = order_repo.reconciliation[-1]

    assert retry_kwargs["order_id"] == 2
    assert retry_kwargs["retry_count"] == 3
    assert "Broker connection unavailable" in retry_kwargs["error"]

    assert len(trade_repo.fills) == 2

    print("Full fill reconciliation: OK")
    print("Partial fill reconciliation: OK")
    print("Invalid broker response rejection: OK")
    print("Retry count increment: OK")
    print("Retry error recording: OK")
    print("Successful retry reset: OK")




def test_exit_order_reconciliation_sqlite():
    from unittest.mock import MagicMock
    from core.order_reconciler import OrderReconciler
    from repositories.trade_repository import TradeRepository

    with tempfile.TemporaryDirectory() as temp_dir:
        db_path = Path(temp_dir) / "test_exit_reconciliation.db"

        def connect(path):
            conn = sqlite3.connect(str(path))
            conn.row_factory = sqlite3.Row
            return conn

        def read_trade(trade_id):
            read_conn = connect(db_path)
            try:
                row = read_conn.execute(
                    "SELECT * FROM tradefriend_trades WHERE id = ?",
                    (trade_id,),
                ).fetchone()

                if row is None:
                    raise AssertionError(
                        f"Trade {trade_id} not found."
                    )

                return dict(row)
            finally:
                read_conn.close()

        conn = connect(db_path)

        try:
            conn.execute("""
                CREATE TABLE tradefriend_trades (
                    id INTEGER PRIMARY KEY,
                    symbol TEXT NOT NULL,
                    side TEXT DEFAULT 'BUY',
                    entry REAL,
                    sl REAL,
                    trailing_sl REAL,
                    target REAL,
                    qty INTEGER,
                    initial_qty INTEGER,
                    remaining_qty INTEGER,
                    position_value REAL,
                    partial_booked_qty INTEGER DEFAULT 0,
                    realized_pnl REAL DEFAULT 0,
                    exit_proceeds REAL NOT NULL DEFAULT 0,
                    exit_reason TEXT,
                    closed_on TEXT,
                    status TEXT DEFAULT 'OPEN',
                    hold_mode INTEGER DEFAULT 0,
                    updated_at TEXT
                )
            """)

            conn.execute("""
                CREATE TABLE tradefriend_applied_order_fills (
                    order_id TEXT PRIMARY KEY,
                    trade_id INTEGER NOT NULL,
                    cumulative_qty INTEGER NOT NULL DEFAULT 0,
                    cumulative_value REAL NOT NULL DEFAULT 0,
                    updated_at TEXT DEFAULT CURRENT_TIMESTAMP
                )
            """)

            conn.executemany("""
                INSERT INTO tradefriend_trades (
                    id, symbol, side, entry, sl, target,
                    qty, initial_qty, remaining_qty,
                    position_value, partial_booked_qty,
                    realized_pnl, status, hold_mode
                )
                VALUES (
                    ?, ?, 'BUY', 100, 95, 120,
                    5, 5, 5, 500, 0, 0, 'OPEN', 0
                )
            """, [
                (1, "EXIT-CANCEL-EQ"),
                (2, "PARTIAL-EXIT-EQ"),
                (3, "FULL-EXIT-EQ"),
            ])

            conn.commit()
        finally:
            conn.close()

        trade_repo = TradeRepository.__new__(TradeRepository)
        trade_repo.db_path = db_path
        trade_repo._connect = lambda: connect(db_path)

        class FakeOrderRepository:
            def __init__(self):
                self.updates = []
                self.reconciliation = []
                self.fail_next_update = False

            def update_order_status(self, **kwargs):
                if self.fail_next_update:
                    self.fail_next_update = False
                    return False

                self.updates.append(dict(kwargs))
                return True

            def update_reconciliation(self, **kwargs):
                self.reconciliation.append(dict(kwargs))
                return True

        order_repo = FakeOrderRepository()
        response = {}

        trade_finalizer = MagicMock()
        trade_finalizer.finalize.return_value = {
            "success": True,
            "history_id": 1,
        }

        reconciler = OrderReconciler(
            order_repo,
            trade_repo,
            lambda order: dict(response),
            trade_finalizer=trade_finalizer,
        )

        # CASE 1: Partial fill followed by cancellation.
        cancelled_order = {
            "id": "EXIT-CANCEL-1",
            "trade_id": 1,
            "leg_type": "EXIT",
            "qty": 5,
            "filled_qty": 0,
            "recon_retry_count": 0,
        }

        response.update({
            "status": "cancelled",
            "filled_qty": 2,
            "avg_price": 110,
        })

        reconciler.reconcile_order(cancelled_order)

        trade = read_trade(1)

        assert trade["remaining_qty"] == 3
        assert trade["realized_pnl"] == 20
        assert trade["status"] == "PARTIAL"
        assert order_repo.updates[-1]["status"] == "CANCELLED"

        # Repeat same cumulative broker fill.
        reconciler.reconcile_order(cancelled_order)

        trade = read_trade(1)

        assert trade["remaining_qty"] == 3
        assert trade["realized_pnl"] == 20

        print("Cancelled partial fill preservation: OK")
        print("Repeated exit reconciliation idempotency: OK")

        # CASE 2: Accounting succeeds but order update fails.
        retry_order = {
            "id": "EXIT-RETRY-2",
            "trade_id": 1,
            "leg_type": "EXIT",
            "qty": 3,
            "filled_qty": 0,
            "recon_retry_count": 0,
        }

        response.update({
            "status": "complete",
            "filled_qty": 3,
            "avg_price": 108,
        })

        order_repo.fail_next_update = True

        try:
            reconciler.reconcile_order(retry_order)
            raise AssertionError("Expected order update failure.")
        except RuntimeError as exc:
            assert "Could not update order" in str(exc)

        # Retry the same cumulative broker fill.
        reconciler.reconcile_order(retry_order)

        trade = read_trade(1)

        assert trade["remaining_qty"] == 0
        assert trade["realized_pnl"] == 44
        assert trade["status"] == "EXITED"

        print("Order update failure retry: OK")
        print("No duplicate P&L after retry: OK")

        # CASE 3: Completed partial exit activates runner mode.
        partial_exit_order = {
            "id": "PARTIAL-EXIT-3",
            "trade_id": 2,
            "leg_type": "PARTIAL_EXIT",
            "qty": 2,
            "filled_qty": 0,
            "recon_retry_count": 0,
        }

        response.update({
            "status": "complete",
            "filled_qty": 2,
            "avg_price": 110,
        })

        reconciler.reconcile_order(partial_exit_order)

        trade = read_trade(2)

        assert trade["remaining_qty"] == 3
        assert trade["realized_pnl"] == 20
        assert trade["status"] == "PARTIAL"
        assert trade["hold_mode"] == 2

        print("Completed partial exit runner mode: OK")

        # CASE 4: Full exit closes the trade.
        full_exit_order = {
            "id": "FULL-EXIT-4",
            "trade_id": 3,
            "leg_type": "EXIT",
            "qty": 5,
            "filled_qty": 0,
            "recon_retry_count": 0,
        }

        response.update({
            "status": "complete",
            "filled_qty": 5,
            "avg_price": 105,
        })

        reconciler.reconcile_order(full_exit_order)

        trade = read_trade(3)

        assert trade["remaining_qty"] == 0
        assert trade["realized_pnl"] == 25
        assert trade["status"] == "EXITED"

        print("Full exit reconciliation: OK")


def _run_paper_full_exit_recovery(failure_stage):
    from core.order_reconciler import OrderReconciler
    from core.trade_finalizer import TradeFinalizer
    from core.trade_scheduler import TradeScheduler
    from repositories.order_repository import OrderRepository
    from repositories.settings_repository import SettingsRepository
    from repositories.trade_history_repository import TradeHistoryRepository
    from repositories.trade_repository import TradeRepository

    with tempfile.TemporaryDirectory() as temp_dir:
        trade_db = Path(temp_dir) / "trades.db"
        order_db = Path(temp_dir) / "orders.db"
        history_db = Path(temp_dir) / "history.db"

        conn = sqlite3.connect(trade_db)
        conn.execute("""
            CREATE TABLE tradefriend_trades (
                id INTEGER PRIMARY KEY,
                swing_plan_id INTEGER,
                symbol TEXT,
                side TEXT,
                entry REAL,
                sl REAL,
                trailing_sl REAL,
                target REAL,
                qty INTEGER,
                initial_qty INTEGER,
                remaining_qty INTEGER,
                position_value REAL,
                partial_booked_qty INTEGER DEFAULT 0,
                realized_pnl REAL DEFAULT 0,
                exit_proceeds REAL NOT NULL DEFAULT 0,
                exit_reason TEXT,
                closed_on TEXT,
                risk_amount REAL,
                confidence REAL,
                status TEXT,
                hold_mode INTEGER DEFAULT 0,
                entry_day TEXT,
                created_on TEXT,
                updated_at TEXT
            )
        """)
        conn.execute("""
            CREATE TABLE tradefriend_applied_order_fills (
                order_id TEXT PRIMARY KEY,
                trade_id INTEGER NOT NULL,
                cumulative_qty INTEGER NOT NULL DEFAULT 0,
                cumulative_value REAL NOT NULL DEFAULT 0,
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """)
        conn.execute("""
            INSERT INTO tradefriend_trades (
                id, symbol, side, entry, sl, target, qty, initial_qty,
                remaining_qty, position_value, status
            ) VALUES (101, 'TEST-EQ', 'BUY', 100, 90, 120,
                      5, 5, 5, 500, 'OPEN')
        """)
        conn.execute("""
            CREATE TABLE tradefriend_settings (
                id INTEGER PRIMARY KEY,
                available_swing_capital REAL,
                updated_on TEXT
            )
        """)
        conn.execute("""
            INSERT INTO tradefriend_settings
                (id, available_swing_capital) VALUES (1, 9000)
        """)
        conn.commit()
        conn.close()

        conn = sqlite3.connect(order_db)
        conn.execute("""
            CREATE TABLE tradefriend_orders (
                id INTEGER PRIMARY KEY,
                trade_id INTEGER,
                broker TEXT,
                broker_order_id TEXT,
                leg_type TEXT,
                order_mode TEXT,
                side TEXT,
                qty INTEGER,
                filled_qty INTEGER DEFAULT 0,
                avg_price REAL DEFAULT 0,
                status TEXT,
                rejection_reason TEXT,
                recon_retry_count INTEGER DEFAULT 0,
                recon_error TEXT,
                last_reconciled_at TEXT,
                created_on TEXT,
                updated_on TEXT,
                paper_fill_qty INTEGER,
                paper_fill_price REAL,
                paper_fill_at TEXT
            )
        """)
        conn.execute("""
            INSERT INTO tradefriend_orders (
                id, trade_id, broker, broker_order_id, leg_type,
                order_mode, side, qty, status, created_on, updated_on,
                paper_fill_qty, paper_fill_price, paper_fill_at
            ) VALUES (
                811, 101, 'PAPER', 'PAPER-EXIT-811', 'EXIT',
                'PAPER', 'SELL', 5, 'PENDING', CURRENT_TIMESTAMP,
                CURRENT_TIMESTAMP, 5, 120, CURRENT_TIMESTAMP
            )
        """)
        conn.commit()
        conn.close()

        conn = sqlite3.connect(history_db)
        conn.execute("""
            CREATE TABLE tradefriend_trade_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                symbol TEXT,
                entry REAL,
                sl REAL,
                target REAL,
                qty INTEGER,
                initial_qty INTEGER,
                exit_price REAL,
                exit_reason TEXT,
                position_value REAL,
                risk_amount REAL,
                confidence REAL,
                status TEXT,
                entry_day TEXT,
                created_on TEXT,
                closed_on TEXT,
                source_trade_id INTEGER UNIQUE,
                exit_proceeds REAL,
                realized_pnl REAL
            )
        """)
        conn.commit()
        conn.close()

        trade_repo = TradeRepository.__new__(TradeRepository)
        trade_repo.db_path = str(trade_db)
        audit_db = Path(temp_dir) / "audit.db"
        conn = sqlite3.connect(audit_db)
        conn.execute("""
            CREATE TABLE tradefriend_order_audit (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                trade_id INTEGER,
                symbol TEXT NOT NULL,
                broker TEXT NOT NULL,
                order_mode TEXT NOT NULL,
                side TEXT NOT NULL,
                qty INTEGER NOT NULL,
                resolved_id TEXT,
                exchange TEXT,
                product TEXT,
                order_type TEXT,
                request_payload TEXT,
                response_payload TEXT,
                status TEXT NOT NULL,
                error_message TEXT,
                created_on TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        conn.commit()
        conn.close()
        order_repo = OrderRepository(
            db_path=order_db,
            audit_db_path=audit_db,
        )
        settings_repo = SettingsRepository.__new__(SettingsRepository)
        settings_repo.db_path = str(trade_db)
        history_repo = TradeHistoryRepository.__new__(TradeHistoryRepository)
        history_repo.db_path = str(history_db)

        create_calls = []

        def forbidden_create(_order):
            create_calls.append(_order)
            raise AssertionError("Recovery must not create another order.")

        order_repo.create_order = forbidden_create

        if failure_stage == "trade_accounting":
            apply_capital = settings_repo.apply_order_capital_fill
            pending_failure = {"value": True}

            def fail_capital_once(*args, **kwargs):
                if pending_failure["value"]:
                    pending_failure["value"] = False
                    raise RuntimeError("Injected failure after trade accounting")
                return apply_capital(*args, **kwargs)

            settings_repo.apply_order_capital_fill = fail_capital_once

        base_finalizer = TradeFinalizer(trade_repo, history_repo)

        class FailOnceFinalizer:
            def __init__(self):
                self.failed = False

            def finalize(self, trade_id):
                if failure_stage == "capital_accounting" and not self.failed:
                    self.failed = True
                    raise RuntimeError(
                        "Injected failure after capital accounting"
                    )
                return base_finalizer.finalize(trade_id)

        finalizer = FailOnceFinalizer()
        seen_order_ids = []

        def persisted_status(order):
            seen_order_ids.append(order["id"])
            return TradeScheduler._paper_exit_fill_status(order)

        reconciler = OrderReconciler(
            order_repo=order_repo,
            trade_repo=trade_repo,
            status_provider=persisted_status,
            settings_repo=settings_repo,
            trade_finalizer=finalizer,
        )

        first = TradeScheduler._reconcile_pending_paper_exit_orders(
            order_repo, trade_repo, reconciler
        )
        assert len(first["failed"]) == 1
        assert first["failed"][0]["order_id"] == 811
        assert first["reconciled"] == 0

        conn = sqlite3.connect(trade_db)
        after_failure = conn.execute("""
            SELECT t.status, t.remaining_qty, s.available_swing_capital
            FROM tradefriend_trades AS t
            JOIN tradefriend_settings AS s ON s.id = 1
            WHERE t.id = 101
        """).fetchone()
        conn.close()
        assert after_failure[0] == "EXITED"
        assert after_failure[1] == 0
        if failure_stage == "trade_accounting":
            assert after_failure[2] == 9000
        else:
            assert after_failure[2] == 9600

        conn = sqlite3.connect(history_db)
        history_before_retry = conn.execute(
            "SELECT COUNT(*) FROM tradefriend_trade_history"
        ).fetchone()[0]
        conn.close()
        assert history_before_retry == 0

        recovered = TradeScheduler._reconcile_pending_paper_exit_orders(
            order_repo, trade_repo, reconciler
        )
        assert recovered["reconciled"] == 1
        assert recovered["manual_review"] == []
        assert recovered["failed"] == []

        repeated = TradeScheduler._reconcile_pending_paper_exit_orders(
            order_repo, trade_repo, reconciler
        )
        assert repeated["orders"] == []

        conn = sqlite3.connect(trade_db)
        trade = conn.execute("""
            SELECT status, remaining_qty, partial_booked_qty,
                   realized_pnl, exit_proceeds
            FROM tradefriend_trades WHERE id = 101
        """).fetchone()
        capital = conn.execute(
            "SELECT available_swing_capital FROM tradefriend_settings WHERE id = 1"
        ).fetchone()[0]
        trade_fill_count = conn.execute("""
            SELECT COUNT(*) FROM tradefriend_applied_order_fills
            WHERE order_id = '811'
        """).fetchone()[0]
        capital_fill_count = conn.execute("""
            SELECT COUNT(*) FROM tradefriend_order_capital
            WHERE order_id = 811 AND leg_type = 'EXIT'
        """).fetchone()[0]
        conn.close()

        conn = sqlite3.connect(order_db)
        order = conn.execute("""
            SELECT id, status, filled_qty, avg_price
            FROM tradefriend_orders WHERE id = 811
        """).fetchone()
        order_count = conn.execute(
            "SELECT COUNT(*) FROM tradefriend_orders WHERE trade_id = 101"
        ).fetchone()[0]
        conn.close()

        conn = sqlite3.connect(history_db)
        history_count = conn.execute("""
            SELECT COUNT(*) FROM tradefriend_trade_history
            WHERE source_trade_id = 101
        """).fetchone()[0]
        conn.close()

        assert trade == ("EXITED", 0, 5, 100, 600)
        assert capital == 9600
        assert order == (811, "FILLED", 5, 120)
        assert trade_fill_count == 1
        assert capital_fill_count == 1
        assert order_count == 1
        assert history_count == 1
        assert create_calls == []
        assert seen_order_ids == [811, 811]


def test_paper_full_exit_recovery_after_trade_accounting():
    _run_paper_full_exit_recovery("trade_accounting")


def test_paper_full_exit_recovery_after_capital_accounting():
    _run_paper_full_exit_recovery("capital_accounting")


def test_paper_exit_recovery_manual_review():
    from core.trade_scheduler import TradeScheduler

    orders = [
        {"id": 1, "trade_id": None, "leg_type": "EXIT"},
        {"id": 2, "trade_id": 7, "leg_type": "EXIT", "qty": 2},
        {"id": 3, "trade_id": 8, "leg_type": "EXIT", "qty": 2},
        {"id": 4, "trade_id": 8, "leg_type": "EXIT", "qty": 2},
        {
            "id": 5,
            "trade_id": 9,
            "leg_type": "EXIT",
            "qty": 2,
            "paper_fill_qty": 2,
            "paper_fill_price": 101,
        },
    ]

    class FakeOrderRepository:
        def fetch_pending_paper_reconciliation(self, limit=100):
            return orders

    class FakeTradeRepository:
        def fetch_by_id(self, trade_id):
            if trade_id == 9:
                return None
            return {"id": trade_id, "status": "OPEN"}

        def fetch_applied_order_fill(self, order_id):
            return None

    class FakeReconciler:
        def __init__(self):
            self.calls = []

        def reconcile_order(self, order):
            self.calls.append(order["id"])

    reconciler = FakeReconciler()
    result = TradeScheduler._reconcile_pending_paper_exit_orders(
        FakeOrderRepository(),
        FakeTradeRepository(),
        reconciler,
    )

    assert result["reconciled"] == 0
    assert len(result["manual_review"]) == 5
    assert reconciler.calls == []


def test_paper_orphan_exit_allows_valid_order_reconciliation():
    from core.trade_scheduler import TradeScheduler

    orders = [
        {
            "id": 1000 + index,
            "trade_id": 10000 + index,
            "leg_type": "ENTRY",
        }
        for index in range(100)
    ] + [
        {"id": 1, "trade_id": None, "leg_type": "EXIT"},
        {
            "id": 2,
            "trade_id": 101,
            "leg_type": "EXIT",
            "qty": 3,
            "paper_fill_qty": 3,
            "paper_fill_price": 120,
        },
    ]
    requested_limits = []

    class FakeOrderRepository:
        def fetch_pending_paper_reconciliation(self, limit=100):
            requested_limits.append(limit)
            return orders[:limit]

    class FakeTradeRepository:
        def fetch_by_id(self, trade_id):
            return {"id": trade_id, "status": "OPEN"}

    class FakeReconciler:
        def __init__(self):
            self.order_ids = []

        def reconcile_order(self, order):
            self.order_ids.append(order["id"])
            return "reconciled"

    reconciler = FakeReconciler()
    result = TradeScheduler._reconcile_pending_paper_exit_orders(
        FakeOrderRepository(),
        FakeTradeRepository(),
        reconciler,
    )

    assert result["block_new_exit_orders"] is True
    assert result["reconciled"] == 1
    assert [item["order_id"] for item in result["manual_review"]] == [1]
    assert reconciler.order_ids == [2]
    assert requested_limits == [100, 200]


def test_paper_orphan_exit_blocks_creation_until_resolved():
    from unittest.mock import MagicMock, patch

    import core.trade_scheduler as scheduler_module

    class FakeRepository:
        def close(self):
            pass

    class FakeOrderRepository(FakeRepository):
        def __init__(self):
            self.pending = [{
                "id": 44,
                "trade_id": None,
                "leg_type": "EXIT",
                "broker": "PAPER",
                "order_mode": "PAPER",
                "qty": 5,
                "paper_fill_qty": 5,
                "paper_fill_price": 120,
            }]
            self.created = []

        def fetch_pending_paper_reconciliation(self, limit=100):
            return list(self.pending)

    class FakeExitExecutor:
        def __init__(self, order_repo):
            self.order_repo = order_repo
            self.calls = []

        def execute_full_exit(
            self,
            trade_id,
            reason,
            paper_fill_price=None,
        ):
            self.calls.append((trade_id, reason, paper_fill_price))
            order = {
                "id": 45,
                "trade_id": trade_id,
                "leg_type": "EXIT",
                "broker": "PAPER",
                "order_mode": "PAPER",
                "qty": 5,
                "paper_fill_qty": 5,
                "paper_fill_price": paper_fill_price,
            }
            self.order_repo.created.append(order)
            self.order_repo.pending.append(order)
            return {"success": True, "order_id": 45}

    class FakeReconciler:
        def __init__(self, status_provider):
            self.status_provider = status_provider
            self.order_ids = []

        def reconcile_order(self, order):
            self.order_ids.append(order["id"])
            self.status_provider(order)
            return "reconciled"

    order_repo = FakeOrderRepository()
    trade_repo = FakeRepository()
    trade_repo.fetch_open_trades = MagicMock(return_value=[{"id": 101}])
    settings_repo = FakeRepository()
    settings_repo.connection = MagicMock()
    history_repo = FakeRepository()
    stock_repo = FakeRepository()
    monitor = MagicMock()
    monitor.monitor_open_trades.return_value = [{
        "trade_id": 101,
        "ltp": 120,
        "partial_booking": None,
        "exit_signal": "TARGET_HIT_FULL",
    }]
    executor = FakeExitExecutor(order_repo)
    reconciler_instances = []

    def reconciler_factory(
        order_repo,
        trade_repo,
        status_provider,
        settings_repo=None,
        trade_finalizer=None,
    ):
        reconciler = FakeReconciler(status_provider)
        reconciler_instances.append(reconciler)
        return reconciler

    with (
        patch.object(scheduler_module.trading_config, "PAPER_TRADE", True),
        patch.object(scheduler_module, "StockRepository", return_value=stock_repo),
        patch.object(scheduler_module, "TradeRepository", return_value=trade_repo),
        patch.object(scheduler_module, "OrderRepository", return_value=order_repo),
        patch.object(scheduler_module, "SettingsRepository", return_value=settings_repo),
        patch.object(scheduler_module, "TradeHistoryRepository", return_value=history_repo),
        patch.object(scheduler_module, "TradeFinalizer", return_value=FakeRepository()),
        patch.object(scheduler_module, "OrderReconciler", side_effect=reconciler_factory),
        patch.object(scheduler_module, "NSEQuoteProvider"),
        patch.object(scheduler_module, "TrailingStopManager"),
        patch.object(scheduler_module, "TradeMonitor", return_value=monitor),
        patch.object(scheduler_module, "ExitExecutor", return_value=executor),
    ):
        blocked = scheduler_module.TradeScheduler._run_paper_trade_monitoring()
        assert blocked["new_exit_orders_blocked"] is True
        assert blocked["exit_orders_created"] == 0
        assert executor.calls == []

        # Resolving the orphan allows the next monitoring cycle to proceed.
        order_repo.pending.clear()
        resumed = scheduler_module.TradeScheduler._run_paper_trade_monitoring()

    assert resumed["new_exit_orders_blocked"] is False
    assert resumed["exit_orders_created"] == 1
    assert executor.calls == [(101, "TARGET_HIT_FULL", 120.0)]
    assert order_repo.created[0]["id"] == 45
    assert reconciler_instances[-1].order_ids == [45]


def test_apply_entry_fill_sqlite():
    import sqlite3
    import tempfile
    from pathlib import Path

    from repositories.trade_repository import TradeRepository

    with tempfile.TemporaryDirectory() as temp_dir:
        db_path = Path(temp_dir) / "test_trades.db"

        def connect():
            conn = sqlite3.connect(str(db_path))
            conn.row_factory = sqlite3.Row
            return conn

        # Create an isolated test database
        conn = connect()
        conn.execute("""
            CREATE TABLE tradefriend_trades (
                id INTEGER PRIMARY KEY,
                entry REAL,
                sl REAL,
                qty INTEGER,
                initial_qty INTEGER,
                remaining_qty INTEGER,
                position_value REAL,
                risk_amount REAL,
                status TEXT,
                updated_at TEXT
            )
        """)

        conn.execute("""
            INSERT INTO tradefriend_trades (
                id, entry, sl, qty, initial_qty,
                remaining_qty, position_value,
                risk_amount, status
            )
            VALUES (101, 250, 240, 5, 5, 5, 1250, 50,
                    'ENTRY_IN_PROGRESS')
        """)
        conn.commit()
        conn.close()

        repo = TradeRepository.__new__(TradeRepository)
        repo._connect = connect

        # Test partial fill
        result = repo.apply_entry_fill(
            101, 2, 251, complete=False
        )
        assert result is True

        conn = connect()
        row = dict(conn.execute(
            "SELECT * FROM tradefriend_trades WHERE id=101"
        ).fetchone())
        conn.close()

        assert row["status"] == "PARTIAL"
        assert row["qty"] == 2
        assert row["remaining_qty"] == 2
        assert row["entry"] == 251
        assert row["position_value"] == 502
        assert row["risk_amount"] == 22

        # Test full fill
        result = repo.apply_entry_fill(
            101, 5, 252, complete=True
        )
        assert result is True

        conn = connect()
        row = dict(conn.execute(
            "SELECT * FROM tradefriend_trades WHERE id=101"
        ).fetchone())
        conn.close()

        assert row["status"] == "OPEN"
        assert row["qty"] == 5
        assert row["remaining_qty"] == 5
        assert row["entry"] == 252

        # Test unknown trade
        assert repo.apply_entry_fill(
            999, 2, 250
        ) is False

        # Test invalid quantity
        try:
            repo.apply_entry_fill(101, 10, 250)
            raise AssertionError("Invalid quantity accepted")
        except ValueError:
            pass

        print("SQLite partial fill update: OK")
        print("SQLite full fill update: OK")
        print("Unknown trade rejection: OK")
        print("Invalid quantity rejection: OK")



def test_angel_order_status_provider():
    from providers.angel_order_status_provider import (
        AngelOrderStatusProvider
    )

    class FakeBroker:
        def __init__(self, response):
            self.response = response

        def orderBook(self):
            return self.response

    class FakeAngelClient:
        def __init__(self, response):
            self.broker = FakeBroker(response)

        def get_client(self):
            return self.broker

    def make_provider(response):
        return AngelOrderStatusProvider(
            FakeAngelClient(response)
        )

    def order_response(status, filled, average):
        return {
            "status": True,
            "data": [{
                "orderid": "ANGEL123",
                "orderstatus": status,
                "filledshares": str(filled),
                "averageprice": str(average),
            }]
        }

    # Complete order
    result = make_provider(
        order_response("complete", 5, 250)
    )({"broker_order_id": "ANGEL123"})

    assert result["status"] == "complete"
    assert result["filled_qty"] == 5
    assert result["avg_price"] == 250

    # Partial order
    result = make_provider(
        order_response("open", 2, 251)
    )({"broker_order_id": "ANGEL123"})

    assert result["status"] == "open"
    assert result["filled_qty"] == 2

    # Rejected order
    result = make_provider(
        order_response("rejected", 0, 0)
    )({"broker_order_id": "ANGEL123"})

    assert result["status"] == "rejected"
    assert result["filled_qty"] == 0

    # Missing broker order
    try:
        make_provider({
            "status": True,
            "data": []
        })({"broker_order_id": "ANGEL123"})
        raise AssertionError("Missing order was not rejected.")
    except RuntimeError:
        pass

    # Invalid broker response
    try:
        make_provider({
            "status": False,
            "message": "Broker unavailable",
            "data": None
        })({"broker_order_id": "ANGEL123"})
        raise AssertionError("Invalid response was not rejected.")
    except RuntimeError:
        pass

    return True


def test_trade_monitor():
    from core.trade_monitor import TradeMonitor

    class FakeTradeRepository:
        def __init__(self, trades):
            self.trades = trades

        def fetch_open_trades(self):
            return self.trades

    class FakeStockRepository:
        def get_active_symbol(self, symbol):
            return {
                "symbol": symbol,
                "trading_symbol": symbol.replace("-EQ", ""),
                "token": "12345",
            }

    class FakeMarketDataProvider:
        def __init__(self, ltp):
            self.ltp = ltp

        def get_ltp(self, exchange, trading_symbol, token):
            return {"ltp": self.ltp}

    def make_trade(side="BUY"):
        if side == "SELL":
            return {
                "id": 1,
                "symbol": "TEST-EQ",
                "side": "SELL",
                "entry": 250,
                "sl": 260,
                "trailing_sl": 255,
                "target": 230,
                "qty": 5,
                "remaining_qty": 5,
            }

        return {
            "id": 1,
            "symbol": "TEST-EQ",
            "side": "BUY",
            "entry": 250,
            "sl": 240,
            "trailing_sl": 245,
            "target": 270,
            "qty": 5,
            "remaining_qty": 5,
        }

    def monitor(trade, ltp):
        return TradeMonitor(
            FakeTradeRepository([trade]),
            FakeStockRepository(),
            FakeMarketDataProvider(ltp),
        )

    result = monitor(make_trade("BUY"), 260).monitor_trade(make_trade("BUY"))
    assert result["unrealized_pnl"] == 50
    assert result["status"] == "ACTION_REQUIRED"
    assert result["exit_signal"] == "PARTIAL_BOOK"

    result = monitor(make_trade("BUY"), 244).monitor_trade(make_trade("BUY"))
    assert result["exit_signal"] == "STOP_LOSS"

    result = monitor(make_trade("BUY"), 270).monitor_trade(make_trade("BUY"))
    assert result["exit_signal"] == "HARD_EXIT_2R"

    result = monitor(make_trade("SELL"), 240).monitor_trade(make_trade("SELL"))
    assert result["unrealized_pnl"] == 50
    assert result["status"] == "ACTION_REQUIRED"
    assert result["exit_signal"] == "PARTIAL_BOOK"

    result = monitor(make_trade("SELL"), 256).monitor_trade(make_trade("SELL"))
    assert result["exit_signal"] == "STOP_LOSS"

    result = monitor(make_trade("SELL"), 230).monitor_trade(make_trade("SELL"))
    assert result["exit_signal"] == "HARD_EXIT_2R"

    try:
        monitor(make_trade(), 0).monitor_trade(make_trade())
        raise AssertionError("Invalid LTP was accepted.")
    except ValueError:
        pass

    return True


def test_trade_monitor_trailing_integration():
    from core.trade_monitor import TradeMonitor
    from core.trailing_stop_manager import TrailingStopManager
    from config import trading_config

    class FakeTradeRepository:
        def __init__(self):
            self.updates = []

        def fetch_open_trades(self):
            return []

        def update_sl(self, trade_id, stop_loss, trailing_sl):
            self.updates.append({
                "trade_id": trade_id,
                "stop_loss": stop_loss,
                "trailing_sl": trailing_sl,
            })
            return True

    class FakeStockRepository:
        def get_active_symbol(self, symbol):
            return {
                "symbol": symbol,
                "trading_symbol": symbol.replace("-EQ", ""),
                "token": "12345",
            }

    class FakeMarketDataProvider:
        def __init__(self, ltp):
            self.ltp = ltp
            self.calls = 0

        def get_ltp(self, exchange, trading_symbol, token):
            self.calls += 1
            return {"ltp": self.ltp}

    original_setting = trading_config.ALLOW_TRAILING_SL
    trading_config.ALLOW_TRAILING_SL = True

    try:
        trade_repo = FakeTradeRepository()
        stock_repo = FakeStockRepository()

        # BUY RUNNER: trailing SL moves upward.
        buy_trade = {
            "id": 101,
            "symbol": "TEST-EQ",
            "side": "BUY",
            "entry": 250,
            "sl": 240,
            "trailing_sl": 245,
            "target": 280,
            "qty": 5,
            "remaining_qty": 5,
            "hold_mode": "RUNNER",
            "atr": 2,
        }

        buy_market = FakeMarketDataProvider(260)
        trailing_manager = TrailingStopManager(trade_repo)

        monitor = TradeMonitor(
            trade_repo,
            stock_repo,
            buy_market,
            trailing_manager,
        )

        result = monitor.monitor_trade(buy_trade)

        assert result["stop_loss"] == 257.00
        assert result["trailing_stop"]["status"] == "UPDATED"
        assert result["status"] == "ACTION_REQUIRED"
        assert buy_market.calls == 1

        # SELL RUNNER: trailing SL moves downward.
        sell_trade = {
            "id": 102,
            "symbol": "TEST-EQ",
            "side": "SELL",
            "entry": 250,
            "sl": 260,
            "trailing_sl": 255,
            "target": 220,
            "qty": 5,
            "remaining_qty": 5,
            "hold_mode": "RUNNER",
            "atr": 2,
        }

        sell_market = FakeMarketDataProvider(240)

        monitor = TradeMonitor(
            trade_repo,
            stock_repo,
            sell_market,
            trailing_manager,
        )

        result = monitor.monitor_trade(sell_trade)

        assert result["stop_loss"] ==  243.00
        assert result["trailing_stop"]["status"] == "UPDATED"
        assert result["status"] == "ACTION_REQUIRED"
        assert sell_market.calls == 1

        # NORMAL trade: trailing must be skipped.
        normal_trade = dict(buy_trade)
        normal_trade["id"] = 103
        normal_trade["hold_mode"] = "NORMAL"
        normal_market = FakeMarketDataProvider(260)

        monitor = TradeMonitor(
            trade_repo,
            stock_repo,
            normal_market,
            trailing_manager,
        )

        result = monitor.monitor_trade(normal_trade)

        assert result["stop_loss"] == 245
        assert result["trailing_stop"]["status"] == "SKIPPED"
        assert normal_market.calls == 1

        # Only the two RUNNER trades should update the repository.
        assert len(trade_repo.updates) == 2

        return True

    finally:
        trading_config.ALLOW_TRAILING_SL = original_setting


def test_trailing_stop_manager():
    from unittest.mock import patch
    from core.trailing_stop_manager import TrailingStopManager

    class FakeTradeRepository:
        def __init__(self):
            self.updates = []

        def update_sl(self, trade_id, stop_loss, trailing_sl=None):
            self.updates.append({
                "trade_id": trade_id,
                "stop_loss": stop_loss,
                "trailing_sl": trailing_sl,
            })
            return True

    repo = FakeTradeRepository()
    manager = TrailingStopManager(repo)

    buy_trade = {
        "id": 1,
        "side": "BUY",
        "entry": 250,
        "sl": 240,
        "trailing_sl": 245,
        "atr": 2,
        "hold_mode": 2,
    }

    sell_trade = {
        "id": 2,
        "side": "SELL",
        "entry": 250,
        "sl": 260,
        "trailing_sl": 255,
        "atr": 2,
        "hold_mode": 2,
    }

    with patch(
        "core.trailing_stop_manager.trading_config.ALLOW_TRAILING_SL",
        True,
    ):
        # BUY: before 1R activation.
        result = manager.update_trailing_stop(buy_trade, 259)
        assert result["status"] == "WAITING"
        assert result["activation_price"] == 260

        # BUY: activate at 1R.
        # 260 - (2 * 1.5) = 257.
        result = manager.update_trailing_stop(buy_trade, 260)

        assert result["status"] == "UPDATED"
        assert result["old_sl"] == 245
        assert result["new_sl"] == 257
        assert result["atr"] == 2

        # Simulate persisted repository value.
        buy_trade["trailing_sl"] = 257

        # Same stop must not generate another update.
        result = manager.update_trailing_stop(buy_trade, 260)
        assert result["status"] == "UNCHANGED"
        assert result["stop_loss"] == 257

        # BUY: stop must never move downward.
        result = manager.update_trailing_stop(buy_trade, 255)
        assert result["status"] == "WAITING"

        # SELL: activate at 1R.
        # 240 + (2 * 1.5) = 243.
        result = manager.update_trailing_stop(sell_trade, 240)

        assert result["status"] == "UPDATED"
        assert result["old_sl"] == 255
        assert result["new_sl"] == 243
        assert result["atr"] == 2

        # Simulate persisted SELL trailing stop.
        sell_trade["trailing_sl"] = 243

        # SELL stop must not move upward.
        result = manager.update_trailing_stop(sell_trade, 240)
        assert result["status"] == "UNCHANGED"
        assert result["stop_loss"] == 243

        # NORMAL integer hold mode must be skipped.
        normal_trade = dict(buy_trade, hold_mode=0)
        result = manager.update_trailing_stop(normal_trade, 280)
        assert result["status"] == "SKIPPED"

        # Invalid LTP must be rejected.
        try:
            manager.update_trailing_stop(buy_trade, 0)
            raise AssertionError("Invalid LTP was accepted.")
        except ValueError:
            pass

        # Missing ATR must skip trailing.
        no_atr_trade = dict(buy_trade, atr=None)
        result = manager.update_trailing_stop(no_atr_trade, 280)
        assert result["status"] == "SKIPPED"

        # Invalid side must be rejected.
        invalid_trade = dict(buy_trade, side="INVALID")
        try:
            manager.update_trailing_stop(invalid_trade, 280)
            raise AssertionError("Invalid side was accepted.")
        except ValueError:
            pass

    # Trailing disabled.
    with patch(
        "core.trailing_stop_manager.trading_config.ALLOW_TRAILING_SL",
        False,
    ):
        result = manager.update_trailing_stop(buy_trade, 280)
        assert result["status"] == "DISABLED"

    # Exactly two repository updates: BUY and SELL.
    assert len(repo.updates) == 2

    assert repo.updates[0]["trade_id"] == 1
    assert repo.updates[0]["trailing_sl"] == 257

    assert repo.updates[1]["trade_id"] == 2
    assert repo.updates[1]["trailing_sl"] == 243

    # Original stop-loss values must remain unchanged.
    assert buy_trade["sl"] == 240
    assert sell_trade["sl"] == 260

    return True

def test_paper_monitoring_mode_gate():
    import core.trade_scheduler as scheduler_module
    from unittest.mock import patch

    original_paper_mode = scheduler_module.trading_config.PAPER_TRADE

    try:
        scheduler_module.trading_config.PAPER_TRADE = False

        scheduler = scheduler_module.TradeScheduler.__new__(
            scheduler_module.TradeScheduler
        )

        # Repositories must not be initialized when PAPER mode is disabled.
        with patch.object(
            scheduler_module,
            "StockRepository",
            side_effect=AssertionError(
                "Repository initialized while PAPER mode is disabled"
            ),
        ):
            result = scheduler._run_paper_trade_monitoring()

        assert result["status"] == "DISABLED"
        assert result["reason"] == "PAPER_MODE_NOT_ENABLED"

    finally:
        scheduler_module.trading_config.PAPER_TRADE = original_paper_mode


def test_paper_monitoring_orchestration():
    from unittest.mock import MagicMock, patch
    import core.trade_scheduler as scheduler_module

    original_paper = scheduler_module.trading_config.PAPER_TRADE

    class FakeRepository:
        def close(self):
            pass

    class FakeAngelClient:
        def login(self):
            return True

        def is_connected(self):
            return True

        def logout(self):
            pass

    class FakeOrderRepository(FakeRepository):
        def __init__(self):
            self.orders = [
                {
                    "id": 101,
                    "trade_id": 1,
                    "qty": 2,
                    "paper_fill_qty": 2,
                    "paper_fill_price": 125.0,
                    "leg_type": "PARTIAL_EXIT",
                    "broker": "PAPER",
                    "order_mode": "PAPER",
                    "status": "PENDING",
                },
                {
                    "id": 102,
                    "trade_id": 2,
                    "qty": 5,
                    "paper_fill_qty": 5,
                    "paper_fill_price": 200.0,
                    "leg_type": "EXIT",
                    "broker": "PAPER",
                    "order_mode": "PAPER",
                    "status": "PENDING",
                },
            ]
            self.fetch_count = 0

        def fetch_pending_paper_reconciliation(self, limit=100):
            self.fetch_count += 1
            if self.fetch_count == 1:
                return []
            return self.orders

    class FakeExitExecutor:
        def __init__(self, *args, **kwargs):
            self.partial_calls = []
            self.full_calls = []

        def execute_partial_exit(
            self,
            trade_id,
            qty,
            reason,
            paper_fill_price=None,
        ):
            self.partial_calls.append((trade_id, qty, reason))
            return {
                "success": True,
                "order_id": 101,
                "trade_id": trade_id,
                "leg_type": "PARTIAL_EXIT",
                "qty": qty,
                "status": "PENDING",
                "order_mode": "PAPER",
                "reason": reason,
            }

        def execute_full_exit(
            self,
            trade_id,
            reason,
            paper_fill_price=None,
        ):
            self.full_calls.append((trade_id, reason))
            return {
                "success": True,
                "order_id": 102,
                "trade_id": trade_id,
                "leg_type": "EXIT",
                "qty": 5,
                "status": "PENDING",
                "order_mode": "PAPER",
                "reason": reason,
            }

    class FakeReconciler:
        instances = []

        def __init__(
            self,
            order_repo,
            trade_repo,
            status_provider,
            settings_repo=None,
            trade_history_repo=None,
            trade_finalizer=None,
        ):
            self.status_provider = status_provider
            self.reconciled = []
            FakeReconciler.instances.append(self)

        def reconcile_order(self, order):
            result = self.status_provider(order)
            self.reconciled.append((order, result))
            return result

    try:
        scheduler_module.trading_config.PAPER_TRADE = True

        stock_repo = FakeRepository()
        trade_repo = FakeRepository()
        trade_repo.fetch_open_trades = MagicMock(
            return_value=[{"id": 1}, {"id": 2}]
        )

        order_repo = FakeOrderRepository()
        settings_repo = FakeRepository()
        settings_repo.connection = MagicMock()
        history_repo = FakeRepository()

        monitor = MagicMock()
        monitor.monitor_open_trades.return_value = [
            {
                "trade_id": 1,
                "ltp": 125.0,
                "partial_booking": {
                    "quantity": 2,
                    "reason": "PARTIAL_EXIT_25",
                },
                "exit_signal": "PARTIAL_EXIT_25",
            },
            {
                "trade_id": 2,
                "ltp": 200.0,
                "partial_booking": None,
                "exit_signal": "TARGET_HIT_FULL",
            },
        ]

        exit_executor = FakeExitExecutor()

        FakeReconciler.instances.clear()

        with (
            patch.object(scheduler_module, "StockRepository",
                         return_value=stock_repo),
            patch.object(scheduler_module, "TradeRepository",
                         return_value=trade_repo),
            patch.object(scheduler_module, "OrderRepository",
                         return_value=order_repo),
            patch.object(scheduler_module, "SettingsRepository",
                         return_value=settings_repo),
            patch.object(scheduler_module, "TradeHistoryRepository",
                         return_value=history_repo),
            patch.object(scheduler_module, "AngelOneClient",
                         return_value=FakeAngelClient()),
            patch.object(scheduler_module, "NSEQuoteProvider"),
            patch.object(scheduler_module, "TrailingStopManager"),
            patch.object(scheduler_module, "TradeMonitor",
                         return_value=monitor),
            patch.object(scheduler_module, "ExitExecutor",
                         return_value=exit_executor),
            patch.object(scheduler_module, "OrderReconciler",
                         FakeReconciler),
        ):
            result = (
                scheduler_module.TradeScheduler
                ._run_paper_trade_monitoring()
            )

        assert result["status"] == "COMPLETED"
        assert result["monitored"] == 2
        assert result["exit_orders_created"] == 2
        assert result["new_paper_fills"] == 2

        assert exit_executor.partial_calls == [
            (1, 2, "PARTIAL_EXIT_25")
        ]
        assert exit_executor.full_calls == [
            (2, "TARGET_HIT_FULL")
        ]

        assert len(FakeReconciler.instances) == 1
        reconciled = FakeReconciler.instances[0].reconciled
        assert len(reconciled) == 2

        assert reconciled[0][1]["avg_price"] == 125.0
        assert reconciled[1][1]["avg_price"] == 200.0

        print("PAPER partial exit orchestration: OK")
        print("PAPER full exit orchestration: OK")
        print("PAPER simulated fill reconciliation: OK")
        print("PAPER LTP-based fill prices: OK")

    finally:
        scheduler_module.trading_config.PAPER_TRADE = original_paper


def test_trade_scheduler():
    from datetime import datetime, timedelta
    from unittest.mock import patch

    import core.trade_scheduler as scheduler_module
    from core.trade_scheduler import TradeScheduler
    from config.trading_config import MORNING_CONFIRM_TIMES

    today = "2026-12-21"

    # 1. Non-trading days must not launch jobs.
    scheduler = TradeScheduler()

    with patch(
        "core.trade_scheduler.is_trading_day",
        return_value=False,
    ), patch.object(scheduler, "_launch") as launch:
        scheduler._process(datetime(2026, 12, 21, 7, 30))
        assert launch.call_count == 0

    # 2. Daily scan launches during its configured window.
    scheduler = TradeScheduler()

    with patch(
        "core.trade_scheduler.is_trading_day",
        return_value=True,
    ), patch.object(
        scheduler,
        "_launch",
        return_value=True,
    ) as launch:
        scheduler._process(datetime(2026, 12, 21, 7, 30))

        assert launch.call_count == 1
        assert launch.call_args[0][0] == "daily_scan"

    # 3. Decision must wait for successful daily scan.
    scheduler = TradeScheduler()

    with patch(
        "core.trade_scheduler.is_trading_day",
        return_value=True,
    ), patch.object(scheduler, "_launch", return_value=True) as launch:
        scheduler._process(datetime(2026, 12, 21, 9, 20))
        assert not any(
            call.args[0] == "decision"
            for call in launch.call_args_list
        )

        scheduler._completed["daily_scan"] = today
        scheduler._process(datetime(2026, 12, 21, 9, 20))

        assert any(
            call.args[0] == "decision"
            for call in launch.call_args_list
        )

    # 4. Confirmation can be retried inside its five-minute window.
    scheduler = TradeScheduler()
    launched = []

    first_hour, first_minute = MORNING_CONFIRM_TIMES[0]
    slot_start = datetime(
        2026, 12, 21, first_hour, first_minute
    )

    with patch(
        "core.trade_scheduler.is_trading_day",
        return_value=True,
    ), patch.object(
        scheduler,
        "_launch",
        side_effect=lambda name, run_date, target: (
            launched.append((name, run_date, target)) or True
        ),
    ):
        scheduler._process(slot_start)
        scheduler._process(slot_start + timedelta(minutes=4))

    assert len(launched) == 2
    assert launched[0][0] == launched[1][0]
    assert launched[0][0].startswith("morning_confirmation_")

    # 5. Confirmation slots remain independent.
    scheduler = TradeScheduler()
    launched = []

    with patch(
        "core.trade_scheduler.is_trading_day",
        return_value=True,
    ), patch.object(
        scheduler,
        "_launch",
        side_effect=lambda name, run_date, target: (
            launched.append(name) or True
        ),
    ):
        for hour, minute in MORNING_CONFIRM_TIMES:
            scheduler._process(
                datetime(2026, 12, 21, hour, minute)
            )

    assert len(launched) == len(MORNING_CONFIRM_TIMES)
    assert len(set(launched)) == len(MORNING_CONFIRM_TIMES)

    # 6. Successful jobs cannot be launched twice for the same date.
    class ImmediateThread:
        def __init__(self, target, args=(), name=None, daemon=None):
            self.target = target
            self.args = args
            self.alive = False

        def start(self):
            self.alive = True
            try:
                self.target(*self.args)
            finally:
                self.alive = False

        def is_alive(self):
            return self.alive

        def join(self, timeout=None):
            self.alive = False

    scheduler = TradeScheduler()
    clock = [100.0]

    with patch.object(
        scheduler_module.threading,
        "Thread",
        ImmediateThread,
    ), patch.object(
        scheduler_module.time,
        "monotonic",
        side_effect=lambda: clock[0],
    ):
        assert scheduler._launch(
            "test_success",
            today,
            lambda: {"status": "COMPLETED"},
        )

        assert scheduler._completed["test_success"] == today

        assert not scheduler._launch(
            "test_success",
            today,
            lambda: {"status": "COMPLETED"},
        )

        # 7. Failed jobs respect retry delay and can retry afterwards.
        def failing_job():
            raise RuntimeError("Expected test failure")

        assert scheduler._launch(
            "test_retry",
            today,
            failing_job,
        )

        assert "test_retry" in scheduler._last_errors

        # Retry must be blocked before the retry deadline.
        assert not scheduler._launch(
            "test_retry",
            today,
            lambda: {"status": "COMPLETED"},
        )

        # Retry becomes available after the configured delay.
        clock[0] += TradeScheduler.RETRY_DELAY_SECONDS + 1

        assert scheduler._launch(
            "test_retry",
            today,
            lambda: {"status": "COMPLETED"},
        )

        assert scheduler._completed["test_retry"] == today
        assert "test_retry" not in scheduler._last_errors

    # 8. Scheduler Start/Stop controls work.
    class IdleThread:
        def __init__(self, target, name=None, daemon=None):
            self.alive = False

        def start(self):
            self.alive = True

        def is_alive(self):
            return self.alive

        def join(self, timeout=None):
            self.alive = False

    scheduler = TradeScheduler()

    with patch.object(
        scheduler_module.threading,
        "Thread",
        IdleThread,
    ):
        scheduler.start()
        assert scheduler._thread.is_alive()

        scheduler.stop()
        assert not scheduler._thread.is_alive()

        # 9. Morning confirmation retry must retain the original slot time.
    scheduler = TradeScheduler()
    captured = []
    confirmation_times = []

    with patch(
        "core.trade_scheduler.is_trading_day",
        return_value=True,
    ), patch.object(
        scheduler,
        "_launch",
        side_effect=lambda name, run_date, target: (
            captured.append((name, run_date, target)) or True
        ),
    ), patch.object(
        scheduler,
        "_run_morning_confirmation",
        side_effect=lambda scheduled_time: (
            confirmation_times.append(scheduled_time)
            or {"status": "COMPLETED"}
        ),
    ):
        retry_time = slot_start + timedelta(minutes=4)
        scheduler._process(retry_time)

        assert len(captured) == 1
        assert captured[0][0].startswith("morning_confirmation_")

        captured[0][2]()

    assert confirmation_times == [slot_start]
    print("Original confirmation slot retained on retry: OK")

    # 10. NOT_SCHEDULED must not mark confirmation completed.
    scheduler = TradeScheduler()
    clock = [100.0]
    job_name = (
        f"morning_confirmation_{first_hour:02d}_{first_minute:02d}"
    )

    with patch.object(
        scheduler_module.threading,
        "Thread",
        ImmediateThread,
    ), patch.object(
        scheduler_module.time,
        "monotonic",
        side_effect=lambda: clock[0],
    ):
        scheduler._execute(
            job_name,
            today,
            lambda: {"status": "NOT_SCHEDULED"},
        )

        assert scheduler._completed.get(job_name) != today
        assert job_name in scheduler._last_errors
        assert job_name in scheduler._next_retry

        # Retry becomes available after the retry delay.
        clock[0] += TradeScheduler.RETRY_DELAY_SECONDS + 1

        assert scheduler._launch(
            job_name,
            today,
            lambda: {"status": "COMPLETED"},
        )

        assert scheduler._completed[job_name] == today
        assert job_name not in scheduler._last_errors

        # A completed confirmation cannot launch again.
        assert not scheduler._launch(
            job_name,
            today,
            lambda: {"status": "COMPLETED"},
        )

    print("NOT_SCHEDULED retry and completion handling: OK")

    print("[PASS] Trade scheduler")

def _create_paper_exit_test_repositories(tmp):
    import sqlite3
    from pathlib import Path

    from repositories.order_repository import OrderRepository

    order_db = str(Path(tmp) / "orders.db")
    audit_db = str(Path(tmp) / "audit.db")

    conn = sqlite3.connect(order_db)
    try:
        conn.execute("""
            CREATE TABLE tradefriend_orders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                trade_id INTEGER NOT NULL,
                broker TEXT NOT NULL,
                broker_order_id TEXT NOT NULL,
                broker_unique_id TEXT,
                leg_type TEXT NOT NULL,
                order_mode TEXT NOT NULL,
                side TEXT NOT NULL,
                qty INTEGER NOT NULL,
                filled_qty INTEGER DEFAULT 0,
                avg_price REAL DEFAULT 0,
                status TEXT NOT NULL,
                rejection_reason TEXT,
                recon_retry_count INTEGER DEFAULT 0,
                recon_error TEXT,
                last_reconciled_at TEXT,
                created_on TEXT NOT NULL,
                updated_on TEXT NOT NULL
            )
        """)
        conn.commit()
    finally:
        conn.close()

    conn = sqlite3.connect(audit_db)
    try:
        conn.execute("""
            CREATE TABLE tradefriend_order_audit (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                trade_id INTEGER,
                symbol TEXT NOT NULL,
                broker TEXT NOT NULL,
                order_mode TEXT NOT NULL,
                side TEXT NOT NULL,
                qty INTEGER NOT NULL,
                resolved_id TEXT,
                exchange TEXT,
                product TEXT,
                order_type TEXT,
                request_payload TEXT,
                response_payload TEXT,
                status TEXT NOT NULL,
                error_message TEXT,
                created_on TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        conn.commit()
    finally:
        conn.close()

    return OrderRepository(
        db_path=order_db,
        audit_db_path=audit_db,
    )

def test_paper_partial_exit_sqlite():
    import json
    import tempfile
    from unittest.mock import patch

    import config.trading_config as trading_config
    from core.exit_executor import ExitExecutor

    class FakeTradeRepository:
        def fetch_by_id(self, trade_id):
            return {
                "id": trade_id,
                "symbol": "TEST-EQ",
                "side": "BUY",
                "status": "OPEN",
                "remaining_qty": 5,
            }

    with tempfile.TemporaryDirectory() as tmp:
        order_repo = _create_paper_exit_test_repositories(tmp)

        try:
            executor = ExitExecutor(
                FakeTradeRepository(),
                order_repo,
            )

            with patch.object(
                trading_config, "PAPER_TRADE", True
            ):
                result = executor.execute_partial_exit(
                    1,
                    2,
                    reason="TEST_PARTIAL",
                    paper_fill_price=125,
                )

            assert result["success"] is True
            assert result["leg_type"] == "PARTIAL_EXIT"
            assert result["side"] == "SELL"
            assert result["qty"] == 2
            assert result["status"] == "PENDING"
            assert result["order_mode"] == "PAPER"

            order = order_repo.fetch_by_id(result["order_id"])

            assert order is not None
            assert order["broker"] == "PAPER"
            assert order["broker_order_id"] == result["broker_order_id"]
            assert order["leg_type"] == "PARTIAL_EXIT"
            assert order["side"] == "SELL"
            assert order["qty"] == 2
            assert order["filled_qty"] == 0
            assert order["status"] == "PENDING"
            assert order["paper_fill_qty"] == 2
            assert order["paper_fill_price"] == 125
            assert order["paper_fill_at"]

            audits = order_repo.fetch_audit_by_trade(1)

            assert len(audits) == 1
            assert audits[0]["broker"] == "PAPER"
            assert audits[0]["status"] == "PENDING"
            assert audits[0]["qty"] == 2

            payload = json.loads(audits[0]["request_payload"])
            assert payload["leg_type"] == "PARTIAL_EXIT"
            assert payload["reason"] == "TEST_PARTIAL"

        finally:
            order_repo.close()


def test_paper_full_exit_sqlite():
    import json
    import tempfile
    from unittest.mock import patch

    import config.trading_config as trading_config
    from core.exit_executor import ExitExecutor

    class FakeTradeRepository:
        def fetch_by_id(self, trade_id):
            return {
                "id": trade_id,
                "symbol": "TEST-EQ",
                "side": "BUY",
                "status": "PARTIAL",
                "remaining_qty": 3,
            }

    with tempfile.TemporaryDirectory() as tmp:
        order_repo = _create_paper_exit_test_repositories(tmp)

        try:
            executor = ExitExecutor(
                FakeTradeRepository(),
                order_repo,
            )

            with patch.object(
                trading_config, "PAPER_TRADE", True
            ):
                result = executor.execute_full_exit(
                    1,
                    reason="TEST_FULL",
                    paper_fill_price=200,
                )

            assert result["success"] is True
            assert result["leg_type"] == "EXIT"
            assert result["side"] == "SELL"
            assert result["qty"] == 3
            assert result["status"] == "PENDING"
            assert result["order_mode"] == "PAPER"

            order = order_repo.fetch_by_id(result["order_id"])

            assert order is not None
            assert order["broker"] == "PAPER"
            assert order["broker_order_id"] == result["broker_order_id"]
            assert order["leg_type"] == "EXIT"
            assert order["side"] == "SELL"
            assert order["qty"] == 3
            assert order["filled_qty"] == 0
            assert order["status"] == "PENDING"
            assert order["paper_fill_qty"] == 3
            assert order["paper_fill_price"] == 200
            assert order["paper_fill_at"]

            audits = order_repo.fetch_audit_by_trade(1)

            assert len(audits) == 1
            assert audits[0]["broker"] == "PAPER"
            assert audits[0]["status"] == "PENDING"
            assert audits[0]["qty"] == 3

            payload = json.loads(audits[0]["request_payload"])
            assert payload["leg_type"] == "EXIT"
            assert payload["reason"] == "TEST_FULL"

        finally:
            order_repo.close()

if __name__ == "__main__":
    main()
