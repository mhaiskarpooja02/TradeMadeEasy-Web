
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
    from providers.market_data_provider import MarketDataProvider

    assert callable(MarketDataProvider.get_ltp)
    assert callable(MarketDataProvider.get_historical_data)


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
        def count_open_trades(self):
            return 0

        def sum_open_position_value(self):
            return 0

    manager = RiskManager(FakeSettingsRepository())

    allowed, message, quantity = manager.can_take_trade(
        trade_repo=FakeTradeRepository(),
        position_value=10000,
        entry_price=200,
        candidate_qty=50,
        stop_loss=190,
    )

    assert allowed is True, message
    assert quantity == 10, f"Expected 10 shares, received {quantity}"

    actual_risk = (200 - 190) * quantity

    assert actual_risk <= 100, (
        f"Risk exceeded ₹100: actual risk ₹{actual_risk}"
    )

    print("100 INR risk budget enforcement: OK")
    print(f"Maximum permitted quantity: {quantity}")
    print(f"Maximum calculated loss: INR {actual_risk}")

    # Verify that a tighter stop-loss permits more shares,
    # but still cannot exceed the ₹100 risk budget.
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

        reconciler = OrderReconciler(
            order_repo=order_repo,
            trade_repo=FakeTradeRepository(),
            status_provider=status_provider,
            settings_repo=settings_repo,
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
            assert result["reason"] == "PAPER_MODE"

    print("PAPER mode broker construction blocked: OK")
    print("Live-disabled broker construction blocked: OK")


def test_scheduler_reconciliation_success():
    from unittest.mock import MagicMock, patch
    import core.trade_scheduler as scheduler_module

    settings_repo = MagicMock()
    angel_client = MagicMock()
    angel_client.is_connected.return_value = True

    expected_result = {
        "total": 3,
        "reconciled": 3,
        "failed": 0,
    }

    reconciler = MagicMock()
    reconciler.reconcile_pending.return_value = expected_result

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
    ) as order_repo, patch.object(
        scheduler_module,
        "TradeRepository",
    ) as trade_repo, patch.object(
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
        return_value=reconciler,
    ) as reconciler_class:

        result = scheduler_module.TradeScheduler._run_order_reconciliation()

    assert result == expected_result

    angel_client.login.assert_called_once()
    angel_client.is_connected.assert_called_once()
    angel_client.logout.assert_called_once()

    settings_repo.connection.close.assert_called_once()

    order_repo.assert_called_once_with()
    trade_repo.assert_called_once_with()

    provider.assert_called_once_with(angel_client)

    reconciler_class.assert_called_once()
    reconciler.reconcile_pending.assert_called_once()

    print("Mocked Angel One connection: OK")
    print("Order reconciliation execution: OK")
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
    history_repo = MagicMock()

    order_repo.update_order_status.return_value = True
    order_repo.update_reconciliation.return_value = True
    trade_repo.apply_exit_order_fill.return_value = True
    trade_repo.fetch_by_id.return_value = {
        "id": 101,
        "symbol": "TEST",
        "status": "EXITED",
        "remaining_qty": 0,
    }

    reconciler = OrderReconciler(
        order_repo=order_repo,
        trade_repo=trade_repo,
        status_provider=lambda order: {
            "status": "complete",
            "filled_qty": 2,
            "avg_price": 150.0,
        },
        trade_history_repo=history_repo,
    )

    result = reconciler.reconcile_order({
        "id": 501,
        "trade_id": 101,
        "leg_type": "EXIT",
        "qty": 2,
        "filled_qty": 0,
    })

    assert result == "reconciled"
    history_repo.archive_trade.assert_called_once()
    assert history_repo.archive_trade.call_args.args[0]["id"] == 101
    order_repo.update_order_status.assert_called_once()


def test_order_reconciler_does_not_archive_partial_exit():
    from unittest.mock import MagicMock
    from core.order_reconciler import OrderReconciler

    order_repo = MagicMock()
    trade_repo = MagicMock()
    history_repo = MagicMock()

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
        trade_history_repo=history_repo,
    )

    result = reconciler.reconcile_order({
        "id": 502,
        "trade_id": 102,
        "leg_type": "PARTIAL_EXIT",
        "qty": 2,
        "filled_qty": 0,
    })

    assert result == "reconciled"
    history_repo.archive_trade.assert_not_called()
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


def main():
    print("=" * 55)
    print("TRADEMADEEASY - CENTRAL VERIFICATION")
    print("=" * 55)

    check("Angel One client", test_angel_client)
    check("Market data provider", test_market_data_provider)
    check("Trade repository methods", test_trade_repository)
    check("Trade repository ATR persistence", test_trade_repository_atr_persistence)
    check("Morning confirmation", test_morning_confirmation)
    check("Risk and decision components", test_existing_core_imports)
    check("100 INR per-trade risk cap", test_risk_cap_100)
    check("Instrument database inspection", inspect_instrument_database)
    check("Angel One symbol resolver", test_symbol_resolver)
    check("Swing plan repository", test_swing_plan_repository)
    check("Daily scanner integration", test_daily_scanner_batch)
    check("Entry executor", test_entry_executor)
    check("Order reconciler", test_order_reconciler)
    check("Exit order reconciliation SQLite",test_exit_order_reconciliation_sqlite)
    check("SQLite entry fill update", test_apply_entry_fill_sqlite)
    check("Angel One order status provider", test_angel_order_status_provider)
    check("Trade monitor", test_trade_monitor)
    check("Trailing stop manager", test_trailing_stop_manager)
    check("Trade monitor + trailing integration", test_trade_monitor_trailing_integration)
    check("Partial exit P&L accounting", test_partial_exit_accounting)
    check("Trade scheduler", test_trade_scheduler)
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

        def upsert(self, **kwargs):
            self.saved.append(kwargs)
            return True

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

    trade_repo = FakeTradeRepository()
    order_repo = FakeOrderRepository()

    executor = EntryExecutor(trade_repo, order_repo)

    # Successful PAPER entry
    result = executor.execute(101)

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


def test_order_reconciler():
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

    response = {
        "status": "complete",
        "filled_qty": 5,
        "avg_price": 250,
    }

    reconciler = OrderReconciler(
        order_repo,
        trade_repo,
        lambda order: response,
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

        reconciler = OrderReconciler(
            order_repo,
            trade_repo,
            lambda order: dict(response),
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

if __name__ == "__main__":
    main()
