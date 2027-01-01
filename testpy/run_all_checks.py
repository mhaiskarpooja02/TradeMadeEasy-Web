
import sys
import traceback
import importlib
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
discovered = 0
executed = 0
skipped = 0
failure_details = []


def check(name, test):
    global passed, failed, discovered, executed

    discovered += 1
    executed += 1
    try:
        test()
        print(f"[PASS] {name}")
        passed += 1
    except Exception:
        test_name = f"{test.__module__}.{test.__name__}"
        print(f"[FAIL] {name} ({test_name})")
        failure_details.append(test_name)
        traceback.print_exc()
        failed += 1


def record_skip(name, reason):
    global discovered, skipped

    discovered += 1
    skipped += 1
    print(f"[SKIP] {name} - {reason}")


def run_required_regression_modules():
    global discovered, executed, passed, failed, skipped

    import unittest

    loader = unittest.TestLoader()
    for module_name in (
        "tests.test_advanced_position_management_regression",
        "tests.test_initial_scanner_visibility",
        "tests.test_angel_historical_data_provider",
    ):
        print(f"\nRunning required regression module: {module_name}")
        suite = loader.loadTestsFromName(module_name)
        case_count = suite.countTestCases()
        discovered += case_count
        if case_count == 0:
            failed += 1
            failure_details.append(f"{module_name} (no tests discovered)")
            print(f"[FAIL] {module_name}: no tests discovered")
            continue

        result = unittest.TextTestRunner(verbosity=2).run(suite)
        case_skips = len(result.skipped)
        case_failures = len(result.failures) + len(result.errors)
        executed += result.testsRun - case_skips
        skipped += case_skips
        failed += case_failures
        passed += result.testsRun - case_skips - case_failures
        failure_details.extend(
            test.id() for test, _ in result.failures + result.errors
        )


def isolate_default_watchlist_repository():
    import atexit
    from unittest.mock import patch

    import core.trade_finalizer as finalizer_module
    from repositories.watchlist_repository import WatchlistRepository

    temp_dir = tempfile.TemporaryDirectory()
    test_db_path = Path(temp_dir.name) / "isolated_watchlist.db"
    connection = sqlite3.connect(test_db_path)
    connection.execute(
        """
        CREATE TABLE tradefriend_watchlist (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            symbol TEXT NOT NULL,
            strategy TEXT,
            bias TEXT,
            score INTEGER DEFAULT 0,
            scanned_on TEXT,
            status TEXT DEFAULT 'WATCH',
            swing_plan_id INTEGER,
            decision_reason TEXT,
            decision_at TEXT
        )
        """
    )
    connection.commit()
    connection.close()

    class IsolatedWatchlistRepository(WatchlistRepository):
        def __init__(self, db_path=None):
            super().__init__(db_path or test_db_path)

    patcher = patch.object(
        finalizer_module,
        "WatchlistRepository",
        IsolatedWatchlistRepository,
    )
    patcher.start()
    atexit.register(patcher.stop)
    atexit.register(temp_dir.cleanup)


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

            plan_trade = {
                "swing_plan_id": 501,
                "symbol": "PLAN-EQ",
                "side": "BUY",
                "entry": 100,
                "sl": 95,
                "target": 110,
                "qty": 4,
                "initial_qty": 4,
                "remaining_qty": 4,
                "position_value": 400,
                "risk_amount": 20,
                "planned_entry": 100,
                "confidence": 8,
                "status": "READY",
            }
            created = repo.create_ready_trade_for_plan(plan_trade)
            assert created["created"] is True
            assert created["status"] == "READY"
            assert len(repo.fetch_by_swing_plan_id(501)) == 1

            repeated = repo.create_ready_trade_for_plan(plan_trade)
            assert repeated["created"] is False
            assert repeated["trade_id"] == created["trade_id"]

            conflicting_trade = dict(plan_trade)
            conflicting_trade.update({
                "swing_plan_id": 502,
                "symbol": "PLAN-EQ",
            })
            assert (
                repo.create_ready_trade_for_plan(conflicting_trade) is None
            )
            assert len(repo.fetch_by_swing_plan_id(501)) == 1
            assert repo.fetch_by_swing_plan_id(502) == []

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

        def __init__(self):
            self.claimed_milestones = set()

        def claim_profit_milestone(self, trade_id, milestone):
            key = (trade_id, milestone)
            if key in self.claimed_milestones:
                return False
            self.claimed_milestones.add(key)
            return True

    trade_repo = TradeRepo()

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

        service = TradeMonitor(trade_repo, StockRepo(), MarketData(ltp))

        return service.monitor_trade(trade)

    # 25% target progress does not book profit.
    result = monitor(0.25, 0)
    assert result["target_progress"] == 25
    assert result["partial_booking"] is None
    assert result["partial_booked_qty"] == 0
    assert result["completed_profit_stages"] == 0

    # 50% is the profit-booking milestone; its pending fill is not booked.
    result = monitor(0.50, 0)
    assert result["partial_booking"]["action"] == "PROFIT_BOOKING"
    assert result["partial_booking"]["quantity"] == 4
    assert result["partial_booking"]["stage"] == 2
    assert result["partial_booked_qty"] == 0
    assert result["remaining_qty"] == 8

    # 75% progress does not repeat the confirmed 50% booking.
    result = monitor(0.75, 4)
    assert result["target_progress"] == 75
    assert result["partial_booking"] is None
    assert result["partial_booked_qty"] == 4
    assert result["completed_profit_stages"] == 2

    # 100% target progress closes the remaining position.
    result = monitor(1.00, 4)
    assert result["exit_signal"] == "TARGET_HIT_FULL"
    assert result["partial_booking"] is None
    assert result["remaining_qty"] == 4

    print("25% profit progress: OK")
    print("50% profit booking: OK")
    print("75% duplicate-booking prevention: OK")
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


def test_nse_historical_connection_retries():
    import socket
    import json
    from providers.nse_historical_provider import NSEHistoricalProvider

    def make_record(trading_date):
        return {
            "series": "EQ",
            "date": trading_date,
            "open": 100,
            "high": 102,
            "low": 99,
            "close": 101,
            "volume": 1000,
        }

    class TransientThenSuccessClient:
        def __init__(self):
            self.calls = []

        async def call_tool(self, server_name, tool_name, arguments):
            self.calls.append(arguments["endDate"])
            if len(self.calls) == 1:
                raise socket.gaierror(
                    11001,
                    "getaddrinfo failed",
                )
            return {
                "isError": False,
                "content": [{
                    "type": "text",
                    "text": json.dumps({
                        "data": [make_record("2026-12-18")],
                        "next_end_date": "2026-12-16",
                    }),
                }],
                "structuredContent": None,
            }

    transient_client = TransientThenSuccessClient()
    provider = NSEHistoricalProvider(
        client=transient_client,
        request_delay_seconds=0,
    )
    provider.MAX_RETRIES = 3
    provider.RETRY_BACKOFF_SECONDS = 0
    provider.MAX_RETRY_DELAY_SECONDS = 0

    candles = provider.get_daily_candles(
        "RELIANCE",
        "2026-12-18",
        "2026-12-18",
    )
    assert len(candles) == 1
    assert transient_client.calls == [
        "2026-12-18",
        "2026-12-18",
    ]

    class ExhaustedClient:
        def __init__(self):
            self.calls = 0

        async def call_tool(self, server_name, tool_name, arguments):
            self.calls += 1
            raise socket.gaierror(
                11001,
                "getaddrinfo failed",
            )

    exhausted_client = ExhaustedClient()
    exhausted_provider = NSEHistoricalProvider(
        client=exhausted_client,
        request_delay_seconds=0,
    )
    exhausted_provider.RETRY_BACKOFF_SECONDS = 0
    exhausted_provider.MAX_RETRY_DELAY_SECONDS = 0

    try:
        exhausted_provider.get_daily_candles(
            "RELIANCE",
            "2026-12-01",
            "2026-12-18",
        )
        raise AssertionError("Retry exhaustion was not reported.")
    except RuntimeError as exc:
        assert "after 4 attempts" in str(exc)

    assert exhausted_client.calls == 4

    class PermanentErrorClient:
        async def call_tool(self, server_name, tool_name, arguments):
            return {
                "isError": True,
                "content": [{
                    "type": "text",
                    "text": "Invalid symbol: UNKNOWN",
                }],
                "structuredContent": None,
            }

    permanent_provider = NSEHistoricalProvider(
        client=PermanentErrorClient(),
        request_delay_seconds=0,
    )
    try:
        permanent_provider.get_daily_candles(
            "UNKNOWN",
            "2026-12-01",
            "2026-12-18",
        )
        raise AssertionError("Permanent invalid-symbol response was accepted.")
    except RuntimeError as exc:
        assert "Permanent NSE historical request error" in str(exc)

    class DuplicateRetryClient:
        def __init__(self):
            self.calls = 0

        async def call_tool(self, server_name, tool_name, arguments):
            self.calls += 1
            if self.calls == 1:
                raise TimeoutError("temporary timeout")
            return {
                "isError": False,
                "content": [{
                    "type": "text",
                    "text": json.dumps({
                        "data": [make_record("2026-12-18")],
                        "next_end_date": "2026-12-16",
                    }),
                }],
                "structuredContent": None,
            }

    duplicate_client = DuplicateRetryClient()
    duplicate_provider = NSEHistoricalProvider(
        client=duplicate_client,
        request_delay_seconds=0,
    )
    duplicate_provider.RETRY_BACKOFF_SECONDS = 0
    duplicate_provider.MAX_RETRY_DELAY_SECONDS = 0

    duplicate_candles = duplicate_provider.get_daily_candles(
        "RELIANCE",
        "2026-12-18",
        "2026-12-18",
    )
    assert len(duplicate_candles) == 1
    assert duplicate_client.calls == 2

    print("Transient DNS retry: OK")
    print("Retry exhaustion: OK")
    print("Permanent invalid-symbol response: OK")
    print("Duplicate candle protection after retry: OK")


def test_nse_incomplete_history_not_accepted():
    import json
    from providers.nse_historical_provider import NSEHistoricalProvider

    class PartialThenFailureClient:
        def __init__(self):
            self.calls = 0

        async def call_tool(self, server_name, tool_name, arguments):
            self.calls += 1
            if self.calls == 1:
                return {
                    "isError": False,
                    "content": [{
                        "type": "text",
                        "text": json.dumps({
                            "data": [{
                                "series": "EQ",
                                "date": "2026-12-18",
                                "open": 100,
                                "high": 102,
                                "low": 99,
                                "close": 101,
                                "volume": 1000,
                            }],
                            "next_end_date": "2026-12-16",
                        }),
                    }],
                    "structuredContent": None,
                }
            raise TimeoutError("temporary timeout")

    client = PartialThenFailureClient()
    provider = NSEHistoricalProvider(
        client=client,
        request_delay_seconds=0,
    )
    provider.RETRY_BACKOFF_SECONDS = 0
    provider.MAX_RETRY_DELAY_SECONDS = 0

    try:
        provider.get_daily_candles(
            "RELIANCE",
            "2026-12-01",
            "2026-12-18",
        )
        raise AssertionError("Incomplete history was accepted.")
    except RuntimeError as exc:
        assert "after 4 attempts" in str(exc)

    print("Incomplete history rejection: OK")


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
    isolate_default_watchlist_repository()
    print("=" * 55)
    print("TRADEMADEEASY - CENTRAL VERIFICATION")
    print("=" * 55)

    check("Angel One client", test_angel_client)
    check("NSE historical pagination",test_nse_historical_pagination)

    check("NSE candle normalization",test_nse_candle_normalization)
    check(
        "NSE historical connection retries",
        test_nse_historical_connection_retries,
    )
    check(
        "NSE incomplete history rejection",
        test_nse_incomplete_history_not_accepted,
    )
    check("Market data provider", test_market_data_provider)
    check("NSE quote symbol validation", test_nse_quote_symbol_validation)
    check("Trade repository methods", test_trade_repository)
    check("Trade repository ATR persistence", test_trade_repository_atr_persistence)
    check("Morning confirmation", test_morning_confirmation)
    check("Risk and decision components", test_existing_core_imports)
    check("100 INR per-trade risk cap", test_risk_cap_100)
    record_skip(
        "Production instrument database inspection",
        "disabled to keep the consolidated run isolated from repository databases",
    )
    check("Angel One symbol resolver", test_symbol_resolver)
    check("Swing plan repository", test_swing_plan_repository)
    check(
        "Expired plan Watchlist synchronization",
        test_expired_plan_watchlist_synchronization,
    )
    check(
        "Watchlist archive status preservation",
        test_watchlist_archive_status_preservation,
    )
    check(
        "READY-only trade invalidation persistence",
        test_trade_repository_ready_only_invalidation,
    )
    check(
        "DecisionEngine uses persisted confidence without rescoring",
        test_decision_engine_does_not_repeat_confidence_gate,
    )
    check(
        "Guarded Watchlist cleanup preview and confirmation",
        test_watchlist_cleanup_preview_and_confirmation,
    )
    check(
        "Cleanup protects unreconciled entry fills",
        test_watchlist_cleanup_protects_unreconciled_entry_fill,
    )
    check("Daily scanner integration", test_daily_scanner_batch)
    check(
        "Daily scanner continues after stock failure",
        test_daily_scanner_continues_after_stock_failure,
    )
    check(
        "Nifty 500 database membership",
        test_nifty500_membership_import,
    )
    check(
        "Nifty 500 database instrument integrity",
        test_nifty500_instrument_import,
    )
    check(
        "Daily scanner Watchlist status exclusions",
        test_daily_scanner_watchlist_status_exclusions,
    )
    check(
        "Manual Stage 1 scan and decisions",
        test_manual_stage_one_scan_decision_orchestration,
    )
    check(
        "DecisionRunner persisted-plan scope and idempotency",
        test_decision_runner_scope_and_idempotency,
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
        "Manual Stage 1 valid PARTIAL decision retry",
        test_manual_stage_one_valid_partial_retry_and_crash_gate,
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
    check(
        "Entry executor atomic claim concurrency",
        test_entry_executor_atomic_claim_concurrency,
    )
    check(
        "Trade repository conditional entry restore",
        test_trade_repository_atomic_entry_restore,
    )
    check("Watchlist entry evaluation", test_watchlist_entry_evaluation)
    check(
        "READY trade retracement boundaries",
        test_ready_trade_monitor_price_boundaries,
    )
    check(
        "READY quote and plan safety",
        test_ready_trade_monitor_invalid_quote_and_plan,
    )
    check(
        "READY entry reconciliation recovery",
        test_ready_trade_monitor_order_recovery,
    )
    check(
        "READY duplicate-cycle and active-trade protection",
        test_ready_trade_monitor_repeated_cycle_and_active_exclusion,
    )
    check(
        "Monitor-only lifecycle and workflow isolation",
        test_monitor_cycle_lifecycle_and_isolation,
    )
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
        "Historical plan revalidation V01-V10",
        test_historical_plan_revalidation_outcomes,
    )
    
    check(
        "Order reconciliation preserves partial exit",
        test_order_reconciler_does_not_archive_partial_exit
    )
    check(
        "Trade monitor four-stage booking",
        test_trade_monitor_four_stage_booking
    )

    run_required_regression_modules()
    record_skip(
        "NSE live five-symbol historical retrieval",
        "external network access is disabled for this validation",
    )
    record_skip(
        "NSE live stock-master ten-symbol retrieval",
        "external network access is disabled for this validation",
    )

    print("\n" + "=" * 55)
    print(f"PASSED: {passed}")
    print(f"FAILED: {failed}")
    print(
        "DISCOVERED: {0} | EXECUTED: {1} | PASSED: {2} | "
        "FAILED: {3} | SKIPPED: {4}".format(
            discovered, executed, passed, failed, skipped
        )
    )
    if failure_details:
        print("FAILING TESTS:")
        for test_name in failure_details:
            print(f" - {test_name}")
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
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                symbol TEXT NOT NULL UNIQUE,
                strategy TEXT,
                bias TEXT,
                score INTEGER DEFAULT 0,
                scanned_on TEXT,
                status TEXT DEFAULT 'WATCH',
                swing_plan_id INTEGER,
                decision_reason TEXT,
                decision_at TEXT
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

            repo.connection.execute(
                """
                INSERT INTO tradefriend_watchlist (symbol, status)
                VALUES ('TRANSITION-EQ', 'WATCH')
                """
            )
            transition_id = repo.save_plan({
                "symbol": "TRANSITION-EQ",
                "direction": "BUY",
                "entry": 100,
                "sl": 95,
                "target1": 110,
            })
            repo.connection.execute(
                """
                UPDATE tradefriend_watchlist
                SET swing_plan_id = ?
                WHERE symbol = 'TRANSITION-EQ'
                """,
                (transition_id,),
            )
            repo.connection.commit()
            assert repo.mark_decision_and_watchlist(
                transition_id,
                "TRANSITION-EQ",
                "APPROVED",
                "Qualified and READY trade created.",
            )
            first_decision_at = repo.connection.execute(
                """
                SELECT decision_at FROM tradefriend_watchlist
                WHERE symbol = 'TRANSITION-EQ'
                """
            ).fetchone()["decision_at"]
            assert repo.mark_decision_and_watchlist(
                transition_id,
                "TRANSITION-EQ",
                "APPROVED",
                "Qualified and READY trade created.",
            )
            transition = repo.connection.execute(
                """
                SELECT p.status AS plan_status,
                       w.status AS watchlist_status,
                       w.decision_reason,
                       w.decision_at
                FROM swing_trade_plans p
                JOIN tradefriend_watchlist w ON w.symbol = p.symbol
                WHERE p.id = ?
                """,
                (transition_id,),
            ).fetchone()
            assert transition["plan_status"] == "APPROVED"
            assert transition["watchlist_status"] == "APPROVED"
            assert transition["decision_reason"] == (
                "Qualified and READY trade created."
            )
            assert transition["decision_at"]
            assert transition["decision_at"] == first_decision_at
            assert repo.fetch_by_ids([transition_id])[0][
                "watchlist_status"
            ] == "APPROVED"
            assert repo.fetch_latest_entry_plan_by_symbol(
                "TRANSITION-EQ"
            )["entry"] == 100

            for symbol, decision in (
                ("HELD-EQ", "HOLD"),
                ("REJECTED-EQ", "REJECTED"),
            ):
                repo.connection.execute(
                    """
                    INSERT INTO tradefriend_watchlist (symbol, status)
                    VALUES (?, 'WATCH')
                    """,
                    (symbol,),
                )
                plan_id = repo.save_plan({
                    "symbol": symbol,
                    "direction": "BUY",
                    "entry": 100,
                    "sl": 95,
                    "target1": 110,
                })
                repo.connection.execute(
                    """
                    UPDATE tradefriend_watchlist
                    SET swing_plan_id = ?
                    WHERE symbol = ?
                    """,
                    (plan_id, symbol),
                )
                repo.connection.commit()
                assert repo.mark_decision_and_watchlist(
                    plan_id,
                    symbol,
                    decision,
                    f"{decision} test reason",
                )
                status_row = repo.connection.execute(
                    """
                    SELECT status, decision_reason, decision_at
                    FROM tradefriend_watchlist WHERE symbol = ?
                    """,
                    (symbol,),
                ).fetchone()
                assert status_row["status"] == (
                    "REJECTED" if decision == "REJECTED" else "WATCH"
                )
                assert status_row["decision_reason"] == (
                    f"{decision} test reason"
                )
                assert status_row["decision_at"]

            repo.connection.execute(
                """
                INSERT INTO tradefriend_watchlist (symbol, status)
                VALUES ('ARCHIVED-EQ', 'ARCHIVED')
                """
            )
            archived_plan_id = repo.save_plan({
                "symbol": "ARCHIVED-EQ",
                "direction": "BUY",
                "entry": 100,
                "sl": 95,
                "target1": 110,
            })
            repo.connection.execute(
                """
                UPDATE tradefriend_watchlist
                SET swing_plan_id = ?
                WHERE symbol = 'ARCHIVED-EQ'
                """,
                (archived_plan_id,),
            )
            repo.connection.commit()
            try:
                repo.mark_decision_and_watchlist(
                    archived_plan_id,
                    "ARCHIVED-EQ",
                    "APPROVED",
                )
                raise AssertionError(
                    "Archived Watchlist record was transitioned."
                )
            except RuntimeError:
                pass
            archived_plan = repo.fetch_by_id(archived_plan_id)
            archived_watchlist = repo.connection.execute(
                """
                SELECT status FROM tradefriend_watchlist
                WHERE symbol = 'ARCHIVED-EQ'
                """
            ).fetchone()
            assert archived_plan["status"] == "PLANNED"
            assert archived_watchlist["status"] == "ARCHIVED"

            print("Swing plan BUY validation: OK")
            print("Swing plan SELL validation: OK")
            print("Invalid price rejection: OK")
            print("APPROVED plan protection: OK")
            print("TRIGGERED plan protection: OK")
            print("PLANNED/HOLD decision updates: OK")
            print("Active plan fetching: OK")
            print("Atomic decision and Watchlist transition: OK")

        finally:
            repo.close()


def test_expired_plan_watchlist_synchronization():
    import sqlite3
    import tempfile
    from datetime import date, timedelta
    from pathlib import Path

    from repositories.swing_plan_repository import SwingPlanRepository

    with tempfile.TemporaryDirectory() as temp_dir:
        db_path = Path(temp_dir) / "expiry_sync.db"
        connection = sqlite3.connect(db_path)
        connection.execute("""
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
        connection.execute("""
            CREATE TABLE tradefriend_watchlist (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                symbol TEXT NOT NULL UNIQUE,
                strategy TEXT,
                bias TEXT,
                score INTEGER DEFAULT 0,
                scanned_on TEXT,
                status TEXT DEFAULT 'WATCH',
                swing_plan_id INTEGER,
                decision_reason TEXT,
                decision_at TEXT
            )
        """)
        connection.execute("""
            CREATE TABLE tradefriend_trades (
                id INTEGER PRIMARY KEY,
                status TEXT NOT NULL
            )
        """)
        connection.executemany(
            "INSERT INTO tradefriend_trades (id, status) VALUES (?, ?)",
            [(1, "READY"), (2, "OPEN"), (3, "PARTIAL")],
        )
        connection.commit()
        connection.close()

        repo = SwingPlanRepository(db_path)
        try:
            today = date.today().isoformat()
            yesterday = (date.today() - timedelta(days=1)).isoformat()
            tomorrow = (date.today() + timedelta(days=1)).isoformat()
            old_decision_at = "2000-01-01 00:00:00"

            def add_watchlist(symbol, status, reason):
                repo.connection.execute(
                    """
                    INSERT INTO tradefriend_watchlist (
                        symbol, status, decision_reason, decision_at
                    )
                    VALUES (?, ?, ?, ?)
                    """,
                    (symbol, status, reason, old_decision_at),
                )

            def add_plan(symbol, status, expiry_date):
                cursor = repo.connection.execute(
                    """
                    INSERT INTO swing_trade_plans (
                        symbol, status, expiry_date
                    )
                    VALUES (?, ?, ?)
                    """,
                    (symbol, status, expiry_date),
                )
                repo.connection.execute(
                    """
                    UPDATE tradefriend_watchlist
                    SET swing_plan_id = ?
                    WHERE symbol = ?
                    """,
                    (cursor.lastrowid, symbol),
                )
                return cursor.lastrowid

            add_watchlist("NEW-EXPIRED", "APPROVED", "Prior approval")
            newly_expired_id = add_plan(
                "NEW-EXPIRED", "APPROVED", yesterday
            )

            add_watchlist("REPAIR-EXPIRED", "APPROVED", "Stale approval")
            already_expired_id = add_plan(
                "REPAIR-EXPIRED", "EXPIRED", yesterday
            )

            add_watchlist("ARCHIVED-EQ", "ARCHIVED", "Archive reason")
            archived_plan_id = add_plan(
                "ARCHIVED-EQ", "APPROVED", yesterday
            )

            add_watchlist("NEWER-APPROVAL", "APPROVED", "Current approval")
            older_expired_id = add_plan(
                "NEWER-APPROVAL", "EXPIRED", yesterday
            )
            add_plan("NEWER-APPROVAL", "APPROVED", tomorrow)

            add_watchlist("NEWER-DECISION", "WATCH", "Newer HOLD decision")
            newer_decision_plan_id = add_plan(
                "NEWER-DECISION", "EXPIRED", yesterday
            )

            add_watchlist("BOUNDARY-EQ", "APPROVED", "Boundary approval")
            boundary_plan_id = add_plan(
                "BOUNDARY-EQ", "APPROVED", today
            )

            add_watchlist("OUT-OF-SCOPE", "APPROVED", "Unrelated approval")
            out_of_scope_plan_id = add_plan(
                "OUT-OF-SCOPE", "APPROVED", yesterday
            )
            repo.connection.commit()

            scoped_plan_ids = [
                newly_expired_id,
                already_expired_id,
                archived_plan_id,
                older_expired_id,
                newer_decision_plan_id,
                boundary_plan_id,
            ]
            assert repo.expire_old_plans(
                today,
                plan_ids=scoped_plan_ids,
            ) == 2

            def fetch_plan_status(plan_id):
                row = repo.connection.execute(
                    "SELECT status FROM swing_trade_plans WHERE id = ?",
                    (plan_id,),
                ).fetchone()
                return row["status"]

            def fetch_watchlist(symbol):
                row = repo.connection.execute(
                    """
                    SELECT status, decision_reason, decision_at
                    FROM tradefriend_watchlist
                    WHERE symbol = ?
                    """,
                    (symbol,),
                ).fetchone()
                return dict(row)

            assert fetch_plan_status(newly_expired_id) == "EXPIRED"
            newly_expired = fetch_watchlist("NEW-EXPIRED")
            assert newly_expired["status"] == "EXPIRED"
            assert newly_expired["decision_reason"] == (
                f"Swing plan expired on {yesterday}."
            )
            assert newly_expired["decision_at"]
            assert newly_expired["decision_at"] != old_decision_at

            assert fetch_plan_status(already_expired_id) == "EXPIRED"
            repaired = fetch_watchlist("REPAIR-EXPIRED")
            assert repaired["status"] == "EXPIRED"
            assert repaired["decision_reason"] == (
                f"Swing plan expired on {yesterday}."
            )
            assert repaired["decision_at"]
            assert repaired["decision_at"] != old_decision_at

            archived = fetch_watchlist("ARCHIVED-EQ")
            assert fetch_plan_status(archived_plan_id) == "EXPIRED"
            assert archived == {
                "status": "ARCHIVED",
                "decision_reason": "Archive reason",
                "decision_at": old_decision_at,
            }

            current_approval = fetch_watchlist("NEWER-APPROVAL")
            assert fetch_plan_status(older_expired_id) == "EXPIRED"
            assert current_approval == {
                "status": "APPROVED",
                "decision_reason": "Current approval",
                "decision_at": old_decision_at,
            }

            newer_decision = fetch_watchlist("NEWER-DECISION")
            assert newer_decision == {
                "status": "WATCH",
                "decision_reason": "Newer HOLD decision",
                "decision_at": old_decision_at,
            }

            assert fetch_plan_status(boundary_plan_id) == "APPROVED"
            assert fetch_watchlist("BOUNDARY-EQ")["status"] == "APPROVED"
            assert fetch_plan_status(out_of_scope_plan_id) == "APPROVED"
            assert fetch_watchlist("OUT-OF-SCOPE")["status"] == "APPROVED"

            trade_statuses = repo.connection.execute(
                "SELECT id, status FROM tradefriend_trades ORDER BY id"
            ).fetchall()
            assert [(row["id"], row["status"]) for row in trade_statuses] == [
                (1, "READY"),
                (2, "OPEN"),
                (3, "PARTIAL"),
            ]

            first_new_decision_at = newly_expired["decision_at"]
            first_repair_decision_at = repaired["decision_at"]
            assert repo.expire_old_plans(
                today,
                plan_ids=scoped_plan_ids,
            ) == 0
            assert fetch_watchlist("NEW-EXPIRED")["decision_at"] == (
                first_new_decision_at
            )
            assert fetch_watchlist("REPAIR-EXPIRED")["decision_at"] == (
                first_repair_decision_at
            )
            assert fetch_watchlist("ARCHIVED-EQ") == archived

            print("Expired plan Watchlist synchronization: OK")
            print("Expired plan repair and idempotency: OK")
            print("Archived/newer decision protection: OK")
            print("Expiry boundary/scope and trade non-interference: OK")
        finally:
            repo.close()


def test_watchlist_archive_status_preservation():
    from repositories.watchlist_repository import WatchlistRepository

    with tempfile.TemporaryDirectory() as temp_dir:
        db_path = Path(temp_dir) / "watchlist_status.db"
        connection = sqlite3.connect(db_path)
        try:
            connection.execute("""
                CREATE TABLE tradefriend_watchlist (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    symbol TEXT NOT NULL UNIQUE,
                    strategy TEXT,
                    bias TEXT,
                    score INTEGER DEFAULT 0,
                    scanned_on TEXT,
                    status TEXT DEFAULT 'WATCH',
                    swing_plan_id INTEGER,
                    decision_reason TEXT,
                    decision_at TEXT
                )
            """)
            connection.executemany(
                """
                INSERT INTO tradefriend_watchlist (symbol, status)
                VALUES (?, ?)
                """,
                [
                    ("ARCHIVED-EQ", "ARCHIVED"),
                    ("TRIGGERED-EQ", "TRIGGERED"),
                    ("APPROVED-EQ", "APPROVED"),
                ],
            )
            connection.commit()
        finally:
            connection.close()

        repository = WatchlistRepository(db_path)
        try:
            assert repository.upsert(
                "ARCHIVED-EQ", "Strategy", "BUY", 8
            )
            assert repository.upsert(
                "TRIGGERED-EQ", "Strategy", "BUY", 8
            )
            statuses = {
                item["symbol"]: item["status"]
                for item in repository.fetch_all()
            }
            assert statuses == {
                "ARCHIVED-EQ": "ARCHIVED",
                "TRIGGERED-EQ": "APPROVED",
                "APPROVED-EQ": "APPROVED",
            }
            assert repository.upsert(
                "APPROVED-EQ", "Strategy", "BUY", 9
            )
            assert repository.fetch_by_symbol(
                "APPROVED-EQ"
            )["status"] == "APPROVED"
            assert repository.mark_triggered("ARCHIVED-EQ") is False
        finally:
            repository.close()


def test_daily_scanner_batch():
    from unittest.mock import patch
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
        def get_active_nifty500_symbols(self):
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

    report_stub = {
        "report_generation_status": "SKIPPED_TEST",
        "pdf_status": "SKIPPED_TEST",
        "csv_status": "SKIPPED_TEST",
        "pdf_path": None,
        "csv_path": None,
        "email_status": "DISABLED",
        "report_error": None,
    }
    try:
        with patch.object(
            DailyScanner,
            "_generate_reports",
            return_value=report_stub,
        ) as generate_reports:
            summary = scanner.run()
            generate_reports.assert_called_once()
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


def test_daily_scanner_continues_after_stock_failure():
    from unittest.mock import patch
    from core.daily_scanner import DailyScanner
    from core.market_data_processor import MarketDataProcessor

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

    class FakeStockRepository:
        def get_active_nifty500_symbols(self):
            return [{"symbol": "BAD-EQ"}, {"symbol": "GOOD-EQ"}]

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
        def save_plan(self, plan):
            return 601

    class FakeResolver:
        def resolve(self, symbol):
            return {
                "symbol": symbol,
                "symbol_token": "12345",
                "exchange": "NSE",
            }

    class FakeProvider:
        def get_daily_candles(self, symbol, from_date, to_date):
            if str(symbol).startswith("BAD"):
                raise RuntimeError(
                    "NSE MCP connection failed for BAD "
                    "(gaierror: getaddrinfo failed)"
                )
            return raw_candles

    scanner = DailyScanner(
        stock_repo=FakeStockRepository(),
        watchlist_repo=FakeWatchlistRepository(),
        market_data_provider=FakeProvider(),
        symbol_resolver=FakeResolver(),
        plan_repo=FakePlanRepository(),
        trade_repo=FakeTradeRepository(),
    )

    report_stub = {
        "report_generation_status": "SKIPPED_TEST",
        "pdf_status": "SKIPPED_TEST",
        "csv_status": "SKIPPED_TEST",
        "pdf_path": None,
        "csv_path": None,
        "email_status": "DISABLED",
        "report_error": None,
    }
    try:
        with patch.object(
            DailyScanner,
            "_generate_reports",
            return_value=report_stub,
        ) as generate_reports:
            summary = scanner.run()
            generate_reports.assert_called_once()
    finally:
        scanner.close()

    assert summary["status"] == "PARTIAL"
    assert summary["failed"] == 1
    assert summary["failed_symbols"][0]["symbol"] == "BAD-EQ"
    assert summary["total_symbols"] == 2
    assert summary["scanned"] == 1

    print("Scanner continues after stock failure: OK")


def test_nifty500_membership_import():
    from repositories.stock_repository import StockRepository

    with tempfile.TemporaryDirectory() as temp_dir:
        db_path = Path(temp_dir) / "stock_master.db"
        _create_nifty500_stock_fixture(db_path)
        repo = StockRepository(db_path)
        try:
            first = repo.get_active_nifty500_symbols()
            second = repo.get_active_nifty500_symbols()
            symbols = [row["symbol"] for row in first]

            assert len(first) == 500
            assert len(set(symbols)) == 500
            assert second == first
            assert {row["symbol"] for row in second} == set(symbols)

            counts = repo.connection.execute(
                """
                SELECT
                    COUNT(*) AS total,
                    SUM(CASE WHEN is_nifty500 = 1 THEN 1 ELSE 0 END) AS members,
                    SUM(CASE WHEN is_nifty500 = 0 THEN 1 ELSE 0 END) AS nonmembers
                FROM tradefriend_stocmaster
                """
            ).fetchone()
            assert counts["total"] == 1723
            assert counts["members"] == 500
            assert counts["nonmembers"] == 1223

            nsl = repo.get_active_symbol("NSLNISP-EQ")
            assert nsl["symbol"] == "NSLNISP-EQ"
            assert nsl["symbol_name"] == "NSL"
            assert nsl["token"] == "14180"

            stl = repo.get_active_symbol("STLTECH-BE")
            assert stl["symbol"] == "STLTECH-BE"
            assert stl["token"] == "9313"
            assert stl["trading_symbol"] == "STLTECH_BE"

            outside = repo.connection.execute(
                """
                SELECT symbol, token, is_active, is_nifty500
                FROM tradefriend_stocmaster
                WHERE symbol = '20MICRONS-EQ'
                """
            ).fetchone()
            assert tuple(outside) == ("20MICRONS-EQ", "16921", 1, 0)
        finally:
            repo.close()


def _create_nifty500_stock_fixture(db_path):
    connection = sqlite3.connect(db_path)
    connection.execute(
        """
        CREATE TABLE tradefriend_stocmaster (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            symbol TEXT NOT NULL UNIQUE,
            symbol_name TEXT NOT NULL,
            token TEXT NOT NULL,
            symbolnameltp TEXT NOT NULL,
            is_active INTEGER NOT NULL DEFAULT 1,
            is_nifty500 INTEGER NOT NULL DEFAULT 0,
            created_on TEXT,
            updated_on TEXT,
            deactivated_on TEXT
        )
        """
    )
    rows = [
        ("NSLNISP-EQ", "NSL", "14180", "NSL_EQ", 1),
        ("STLTECH-BE", "STLTECH", "9313", "STLTECH_BE", 1),
    ]
    rows.extend(
        (
            f"TEST{index:03d}-EQ",
            f"TEST{index:03d}",
            str(20000 + index),
            f"TEST{index:03d}_EQ",
            1,
        )
        for index in range(498)
    )
    rows.append(("20MICRONS-EQ", "20MICRONS", "16921", "20MICRONS_EQ", 0))
    rows.extend(
        (
            f"OUT{index:04d}-EQ",
            f"OUT{index:04d}",
            str(30000 + index),
            f"OUT{index:04d}_EQ",
            0,
        )
        for index in range(1222)
    )
    with connection:
        connection.executemany(
            """
            INSERT INTO tradefriend_stocmaster (
                symbol, symbol_name, token, symbolnameltp,
                is_active, is_nifty500
            ) VALUES (?, ?, ?, ?, 1, ?)
            """,
            rows[:500],
        )
        connection.executemany(
            """
            INSERT INTO tradefriend_stocmaster (
                symbol, symbol_name, token, symbolnameltp,
                is_active, is_nifty500
            ) VALUES (?, ?, ?, ?, 1, ?)
            """,
            rows[500:],
        )
    connection.close()


def test_nifty500_instrument_import():
    import re
    from repositories.stock_repository import StockRepository

    with tempfile.TemporaryDirectory() as temp_dir:
        db_path = Path(temp_dir) / "stock_master.db"
        _create_nifty500_stock_fixture(db_path)
        repo = StockRepository(db_path)
        try:
            members = repo.get_active_nifty500_symbols()
            assert len(members) == 500
            assert len({row["symbol"] for row in members}) == 500
            assert len({str(row["token"]) for row in members}) == 500
            assert all(
                re.fullmatch(r"[0-9]+", str(row["token"]))
                for row in members
            )

            rows = repo.connection.execute(
                """
                SELECT symbol, symbol_name, token, symbolnameltp,
                       is_active, is_nifty500
                FROM tradefriend_stocmaster
                WHERE is_nifty500 = 1
                ORDER BY symbol
                """
            ).fetchall()
            assert len(rows) == 500
            assert all(row["is_active"] == 1 for row in rows)
            assert all(
                row["symbol"].endswith(("-EQ", "-BE", "-RR"))
                for row in rows
            )
            assert all(
                row["symbolnameltp"]
                and row["token"] is not None
                and str(row["token"]).isdigit()
                for row in rows
            )

            nsl = next(row for row in rows if row["symbol_name"] == "NSL")
            assert tuple(nsl) == (
                "NSLNISP-EQ", "NSL", "14180", "NSL_EQ", 1, 1
            )

            stl = next(
                row for row in rows if row["symbol_name"] == "STLTECH"
            )
            assert tuple(stl) == (
                "STLTECH-BE", "STLTECH", "9313", "STLTECH_BE", 1, 1
            )
        finally:
            repo.close()


def test_daily_scanner_watchlist_status_exclusions():
    from core.daily_scanner import DailyScanner

    stock_rows = [
        {"symbol": f"S{index:03d}-EQ"}
        for index in range(105)
    ]

    class FakeStockRepository:
        def get_active_nifty500_symbols(self):
            return list(stock_rows)

    class FakeWatchlistRepository:
        def fetch_all(self):
            return [
                {"symbol": "S000-EQ", "status": "WATCH"},
                {"symbol": "S001-EQ", "status": "APPROVED"},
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

    selected_nifty500 = scanner._read_scan_universe()
    watchlist_symbols, active_trade_symbols = scanner._read_exclusions()
    eligible, _, _ = scanner._filter_stocks(
        selected_nifty500,
        watchlist_symbols,
        active_trade_symbols,
    )
    eligible_symbols = {item["symbol"] for item in eligible}

    assert len(selected_nifty500) == 105
    assert selected_nifty500 == stock_rows
    assert "S000-EQ" not in eligible_symbols
    assert "S001-EQ" not in eligible_symbols
    assert "S003-EQ" not in eligible_symbols
    assert "S002-EQ" in eligible_symbols
    assert "S100-EQ" in eligible_symbols
    assert "S104-EQ" in eligible_symbols


def _stage_one_test_repo(db_path):
    from repositories.workflow_run_repository import WorkflowRunRepository

    sqlite3.connect(db_path).close()
    return WorkflowRunRepository(db_path=db_path)


def test_decision_runner_scope_and_idempotency():
    from copy import deepcopy
    from unittest.mock import patch

    from core.decision_runner import DecisionRunner
    from core.trade_status import PlanStatus

    plans = {
        1: {
            "id": 1,
            "symbol": "APPROVE-EQ",
            "status": "PLANNED",
            "watchlist_status": "WATCH",
            "direction": "BUY",
            "confidence": 8,
            "entry": 100,
            "sl": 95,
            "target1": 110,
        },
        2: {
            "id": 2,
            "symbol": "REJECT-EQ",
            "status": "PLANNED",
            "watchlist_status": "WATCH",
            "direction": "BUY",
            "confidence": 8,
            "entry": 100,
            "sl": 95,
            "target1": 110,
        },
        3: {
            "id": 3,
            "symbol": "HOLD-EQ",
            "status": "PLANNED",
            "watchlist_status": "WATCH",
            "direction": "BUY",
            "confidence": 8,
            "entry": 100,
            "sl": 95,
            "target1": 110,
        },
        4: {
            "id": 4,
            "symbol": "ARCHIVED-EQ",
            "status": "PLANNED",
            "watchlist_status": "ARCHIVED",
            "direction": "BUY",
            "confidence": 8,
            "entry": 100,
            "sl": 95,
            "target1": 110,
        },
    }

    class FakeSwingPlanRepository:
        def __init__(self):
            self.expiry_scopes = []

        def fetch_decision_plans(self, plan_ids=None):
            selected = set(plans) if plan_ids is None else set(plan_ids)
            candidates = []
            for plan_id, plan in plans.items():
                if plan_id not in selected:
                    continue
                candidate = deepcopy(plan)
                candidate["watchlist_match_count"] = (
                    1 if candidate["watchlist_status"] else 0
                )
                candidate["watchlist_protected"] = (
                    candidate["watchlist_status"] in {
                        "APPROVED", "ARCHIVED"
                    }
                )
                candidates.append(candidate)
            return candidates

        def fetch_by_ids(self, plan_ids):
            return [
                deepcopy(plans[plan_id])
                for plan_id in plan_ids
                if plan_id in plans
            ]

        def expire_old_plans(self, today, plan_ids=None):
            self.expiry_scopes.append(
                None if plan_ids is None else list(plan_ids)
            )

        def mark_decision_and_watchlist(
            self,
            plan_id,
            symbol,
            status,
            reason=None,
        ):
            status = str(getattr(status, "value", status)).upper()
            plan = plans[plan_id]
            if plan["symbol"] != symbol:
                return False
            plan["status"] = status
            plan["watchlist_status"] = (
                "APPROVED" if status == "APPROVED" else "WATCH"
            )
            plan["watchlist_decision_reason"] = reason
            return True

        def close(self):
            pass

    class FakeTradeRepository:
        def __init__(self):
            self.trades = []

        def has_open_trade(self, symbol, include_ready=True):
            statuses = {"READY", "ENTRY_IN_PROGRESS", "OPEN", "PARTIAL"}
            if not include_ready:
                statuses.remove("READY")
            return any(
                row["symbol"] == symbol and row["status"] in statuses
                for row in self.trades
            )

        def fetch_by_swing_plan_id(self, plan_id):
            return deepcopy([
                row for row in self.trades
                if row["swing_plan_id"] == plan_id
            ])

        def fetch_ready_by_symbol(self, symbol):
            return next((
                deepcopy(row) for row in self.trades
                if row["symbol"] == symbol and row["status"] == "READY"
            ), None)

        def create_ready_trade_for_plan(self, trade):
            if self.has_open_trade(trade["symbol"], include_ready=True):
                return None
            saved = dict(trade, id=len(self.trades) + 101)
            self.trades.append(saved)
            return {
                "trade_id": saved["id"],
                "created": True,
                "status": "READY",
            }

        def close(self):
            pass

    class FakeReport:
        def add(self, **kwargs):
            pass

    class FakeHistoricalRevalidator:
        def revalidate(self, plan):
            return {"status": "UNCHANGED", "plan": plan}

    decision_calls = []

    class FakeEngine:
        def evaluate(self, plan):
            decision_calls.append(plan["id"])
            if plan["id"] == 1:
                return {
                    "decision": PlanStatus.APPROVED,
                    "reason": "OK",
                    "trade": {
                        "entry": 100,
                        "sl": 95,
                        "target": 110,
                        "qty": 4,
                        "initial_qty": 4,
                        "remaining_qty": 4,
                        "position_value": 400,
                        "risk_amount": 20,
                    },
                }
            if plan["id"] == 2:
                return {
                    "decision": PlanStatus.REJECTED,
                    "reason": "Rejected by existing rules",
                }
            return {
                "decision": PlanStatus.HOLD,
                "reason": "Held by existing rules",
            }

    swing_repo = FakeSwingPlanRepository()
    trade_repo = FakeTradeRepository()

    def make_runner():
        runner = DecisionRunner.__new__(DecisionRunner)
        runner.swing_plan_repo = swing_repo
        runner.trade_repo = trade_repo
        runner.settings_repo = object()
        runner.engine = FakeEngine()
        runner.historical_revalidator = FakeHistoricalRevalidator()
        runner.report = FakeReport()
        runner._closed = False
        runner._generate_reports = lambda _today: None
        runner.close = lambda: None
        return runner

    with patch("core.decision_runner.REQUEST_DELAY_SEC", 0):
        first = make_runner().run(plan_ids=[1, 2, 3, 4])
        assert first["status"] == "COMPLETED"
        assert first["approved"] == 1
        assert first["rejected"] == 1
        assert first["held"] == 1
        assert first["skipped"] == 1
        assert first["ready_trades_created"] == 1
        assert len(first["results"]) == 4
        assert plans[1]["status"] == "APPROVED"
        assert plans[1]["watchlist_status"] == "APPROVED"
        assert plans[1]["watchlist_decision_reason"] == "READY trade created"
        assert plans[2]["status"] == "REJECTED"
        assert plans[2]["watchlist_status"] == "WATCH"
        assert plans[2]["watchlist_decision_reason"] == (
            "Rejected by existing rules"
        )
        assert plans[3]["status"] == "HOLD"
        assert plans[3]["watchlist_status"] == "WATCH"
        assert plans[4]["status"] == "PLANNED"
        assert swing_repo.expiry_scopes == [[1, 2, 3]]

        repeated = make_runner().run(plan_ids=[1, 2, 3, 4])
        assert repeated["status"] == "COMPLETED"
        assert repeated["ready_trades_created"] == 0
        assert len(trade_repo.trades) == 1
        assert decision_calls == [1, 2, 3, 3]

    missing_repo = FakeSwingPlanRepository()
    missing_runner = make_runner()
    missing_runner.swing_plan_repo = missing_repo
    before_calls = list(decision_calls)
    with patch("core.decision_runner.REQUEST_DELAY_SEC", 0):
        try:
            missing_runner.run(plan_ids=[1, 999])
            raise AssertionError(
                "DecisionRunner accepted a missing persisted plan."
            )
        except RuntimeError as exc:
            assert "could not be retrieved" in str(exc).lower()
    assert decision_calls == before_calls
    assert missing_repo.expiry_scopes == []


def _load_web_scan_controller_for_tests():
    if "web.scan_control" in sys.modules:
        return importlib.import_module(
            "web.scan_control"
        ).WebScanController

    from unittest.mock import patch

    workflow_repository = importlib.import_module(
        "repositories.workflow_run_repository"
    )

    class MemoryWorkflowRunRepository:
        def __init__(self):
            self.scan_days = set()

        def fetch_latest_run(self):
            return None

        def save_run(self, _run):
            return None

        def claim_scan_day(self, trading_date, _run_id):
            if trading_date in self.scan_days:
                return False
            self.scan_days.add(trading_date)
            return True

        def has_scan_for_trading_date(self, trading_date):
            return trading_date in self.scan_days

        def close(self):
            return None

    with patch.object(
        workflow_repository,
        "WorkflowRunRepository",
        MemoryWorkflowRunRepository,
    ):
        scan_control = importlib.import_module("web.scan_control")
    return scan_control.WebScanController


def test_manual_stage_one_scan_decision_orchestration():
    from unittest.mock import patch
    WebScanController = _load_web_scan_controller_for_tests()

    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "algo.db"
        repo = _stage_one_test_repo(db_path)
        calls = {"scan": 0, "decision": 0, "plan_ids": []}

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
                    "results": [{
                        "symbol": "TEST-EQ",
                        "entry": 100,
                        "swing_plan_id": 501,
                    }],
                }

        class FakeDecisionRunner:
            def run(self, plan_ids=None):
                calls["decision"] += 1
                calls["plan_ids"].append(plan_ids)
                return {
                    "status": "COMPLETED",
                    "processed": 1,
                    "approved": 1,
                    "held": 0,
                    "rejected": 0,
                    "failed": 0,
                    "ready_trades_created": 1,
                    "results": [{
                        "plan_id": 501,
                        "status": "APPROVED",
                    }],
                }

        scan_time = {
            "now": datetime.fromisoformat("2027-01-01T10:00:00+05:30")
        }
        controller = WebScanController(
            run_repo=repo,
            scanner_factory=FakeScanner,
            decision_runner_factory=FakeDecisionRunner,
            thread_factory=ImmediateThread,
            clock=lambda: scan_time["now"],
        )

        with patch("core.entry_executor.EntryExecutor.execute") as execute:
            first = controller.start()
            scan_time["now"] += timedelta(days=1)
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
        assert first["results"] == [{
            "symbol": "TEST-EQ",
            "entry": 100,
            "swing_plan_id": 501,
        }]
        assert first["decision_summary"]["approved"] == 1

        assert second["status"] == "COMPLETED"
        assert second["run_id"] != first_run_id
        assert calls == {
            "scan": 2,
            "decision": 2,
            "plan_ids": [[501], [501]],
        }

        connection = sqlite3.connect(db_path)
        try:
            count = connection.execute(
                "SELECT COUNT(*) FROM tradefriend_workflow_runs"
            ).fetchone()[0]
        finally:
            connection.close()
        assert count == 2


def test_manual_stage_one_decision_retry():
    WebScanController = _load_web_scan_controller_for_tests()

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
                    progress_callback({"processed": 2, "total": 2})
                return {
                    "status": "COMPLETED",
                    "scan_status": "COMPLETED",
                    "scanned": 2,
                    "failed": 0,
                    "results": [
                        {"symbol": "TEST-EQ", "swing_plan_id": 501},
                        {"symbol": "TEST2-EQ", "swing_plan_id": 502},
                    ],
                }

        class FlakyDecisionRunner:
            def run(self, plan_ids=None):
                calls["decision"] += 1
                assert plan_ids == [501, 502]
                if calls["decision"] == 1:
                    raise RuntimeError("Injected decision failure")
                return {
                    "status": "COMPLETED",
                    "processed": 2,
                    "approved": 1,
                    "failed": 0,
                    "results": [
                        {"plan_id": 501, "status": "APPROVED"},
                        {"plan_id": 502, "status": "HOLD"},
                    ],
                }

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
        assert failed_run["results"] == [
            {"symbol": "TEST-EQ", "swing_plan_id": 501},
            {"symbol": "TEST2-EQ", "swing_plan_id": 502},
        ]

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
        assert retried["results"] == [
            {"symbol": "TEST-EQ", "swing_plan_id": 501},
            {"symbol": "TEST2-EQ", "swing_plan_id": 502},
        ]
        assert calls == {"scan": 1, "decision": 2}


def test_manual_stage_one_failure_and_duplicate_clicks():
    WebScanController = _load_web_scan_controller_for_tests()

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
                if progress_callback:
                    progress_callback({"processed": 1, "total": 2})
                return {
                    "status": "PARTIAL",
                    "scan_status": "PARTIAL",
                    "eligible_symbols": 2,
                    "scanned": 1,
                    "failed": 1,
                    "results": [{
                        "symbol": "GOOD-EQ",
                        "swing_plan_id": 701,
                    }],
                    "failed_symbols": [{"symbol": "BAD-EQ", "error": "offline"}],
                }

        class MustNotRunDecisionRunner:
            def run(self, plan_ids=None):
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
        assert final["scan_loop_completed"] is False
        assert final["decision_eligible"] is False
        assert final["results"] == [{
            "symbol": "GOOD-EQ",
            "swing_plan_id": 701,
        }]
        assert calls == {"scan": 1, "decision": 0}


def test_manual_stage_one_valid_partial_retry_and_crash_gate():
    WebScanController = _load_web_scan_controller_for_tests()

    class ImmediateThread:
        def __init__(self, target, args, **kwargs):
            self.target = target
            self.args = args

        def start(self):
            self.target(*self.args)

    with tempfile.TemporaryDirectory() as tmp:
        repo = _stage_one_test_repo(Path(tmp) / "algo.db")
        calls = {"scan": 0, "decision": 0, "plan_ids": []}

        class PartialScanner:
            def run(self, progress_callback=None):
                calls["scan"] += 1
                progress_callback({"processed": 3, "total": 3})
                return {
                    "status": "PARTIAL",
                    "scan_status": "PARTIAL",
                    "eligible_symbols": 3,
                    "scanned": 2,
                    "failed": 1,
                    "results": [
                        {"symbol": "GOOD1-EQ", "swing_plan_id": 801},
                        {"symbol": "GOOD2-EQ", "swing_plan_id": 802},
                    ],
                    "failed_symbols": [
                        {"symbol": "BAD-EQ", "error": "temporary failure"}
                    ],
                }

        class RetryDecisionRunner:
            def run(self, plan_ids=None):
                calls["decision"] += 1
                calls["plan_ids"].append(list(plan_ids))
                if calls["decision"] == 1:
                    return {
                        "status": "PARTIAL",
                        "processed": 2,
                        "approved": 1,
                        "failed": 1,
                        "ready_trades_created": 1,
                        "results": [
                            {"plan_id": 801, "status": "APPROVED"},
                            {"plan_id": 802, "status": "FAILED"},
                        ],
                    }
                return {
                    "status": "COMPLETED",
                    "processed": 2,
                    "approved": 2,
                    "failed": 0,
                    "ready_trades_created": 1,
                    "results": [
                        {"plan_id": 801, "status": "APPROVED"},
                        {"plan_id": 802, "status": "APPROVED"},
                    ],
                }

        controller = WebScanController(
            run_repo=repo,
            scanner_factory=PartialScanner,
            decision_runner_factory=RetryDecisionRunner,
            thread_factory=ImmediateThread,
        )
        partial = controller.start()
        assert partial["scan_status"] == "PARTIAL"
        assert partial["scan_loop_completed"] is True
        assert partial["decision_eligible"] is True
        assert partial["decision_status"] == "PARTIAL"
        assert partial["operation_status"] == "DECISION_FAILED"
        assert partial["errors"]["scan"] == [
            {"symbol": "BAD-EQ", "error": "temporary failure"}
        ]

        retried = controller.retry_decisions()
        assert retried["scan_status"] == "PARTIAL"
        assert retried["status"] == "PARTIAL"
        assert retried["decision_status"] == "COMPLETED"
        assert retried["operation_status"] == "COMPLETED"
        assert retried["qualified_plan_ids"] == [801, 802]
        assert calls == {
            "scan": 1,
            "decision": 2,
            "plan_ids": [[801, 802], [801, 802]],
        }

    with tempfile.TemporaryDirectory() as tmp:
        repo = _stage_one_test_repo(Path(tmp) / "algo.db")
        calls = {"decision": 0}

        class CrashedScanner:
            def run(self, progress_callback=None):
                if progress_callback:
                    progress_callback({"processed": 1, "total": 2})
                raise RuntimeError("Injected scanner interruption")

        class MustNotRunDecisionRunner:
            def run(self, plan_ids=None):
                calls["decision"] += 1
                raise AssertionError("DecisionRunner must not run")

        controller = WebScanController(
            run_repo=repo,
            scanner_factory=CrashedScanner,
            decision_runner_factory=MustNotRunDecisionRunner,
            thread_factory=ImmediateThread,
        )
        state = controller.start()
        assert state["scan_status"] == "FAILED"
        assert state["scan_loop_completed"] is False
        assert state["decision_eligible"] is False
        assert state["decision_status"] == "NOT_STARTED"
        assert state["operation_status"] == "FAILED"
        assert calls["decision"] == 0


def test_manual_stage_one_legacy_status_compatibility():
    WebScanController = _load_web_scan_controller_for_tests()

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
                if progress_callback:
                    progress_callback({"processed": 1, "total": 1})
                return {
                    "status": "COMPLETED",
                    "scan_status": "COMPLETED",
                    "processed": 1,
                    "total": 1,
                    "scanned": 0,
                    "results": [],
                }

        class InspectingDecisionRunner:
            def run(self, plan_ids=None):
                state = controller_ref["controller"].status()
                observed.update({
                    "status": state["status"],
                    "scan_status": state["scan_status"],
                    "operation_status": state["operation_status"],
                })
                return {
                    "status": "COMPLETED",
                    "processed": 0,
                    "approved": 0,
                    "failed": 0,
                    "results": [],
                }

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
    WebScanController = _load_web_scan_controller_for_tests()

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
                if progress_callback:
                    progress_callback({"processed": 1, "total": 1})
                return {
                    "status": "COMPLETED",
                    "scan_status": "COMPLETED",
                    "processed": 1,
                    "total": 1,
                    "scanned": 0,
                    "results": [],
                }

        class FailedDecisionRunner:
            def run(self, plan_ids=None):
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
        "Dashboard", "Operation", "Trade History", "Order History",
        "Daily Activity",
    ]
    assert [item["label"] for item in operation["items"]] == [
        "Scanner", "Watchlist & Entry Evaluation", "Trade Monitor",
        "Active Trades",
    ]
    assert operation["keys"] == [
        "scanner", "watchlist-entry", "trade-monitor", "active-trades"
    ]

    route_paths = {getattr(route, "path", None) for route in app.routes}
    assert {
        "/", "/dashboard", "/scanner", "/watchlist-entry",
        "/trade-monitor", "/trade-history", "/order-history",
        "/scheduler", "/api/scan/start", "/api/scan/status",
        "/api/scan/retry-decisions", "/api/watchlist/evaluate-entries",
        "/api/watchlist/cleanup/preview",
        "/api/watchlist/cleanup/confirm",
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
    assert "data.operation_active === true" in scanner
    assert "data.daily_scan_available !== true" in scanner
    assert "/api/watchlist/evaluate-entries" in watchlist
    assert "Clean Expired Records" in watchlist
    assert "Confirm Cleanup" in watchlist
    assert "decision_reason" in watchlist
    assert 'data-table data-filter-column="4"' in watchlist
    assert "item.validations" in watchlist
    assert "Start Trade Monitor" in monitor and "Stop Trade Monitor" in monitor
    assert "disabled" in monitor
    assert 'id="startMonitor"' in monitor
    assert 'id="stopMonitor"' in monitor
    assert "/api/trade-monitor/${action}" in monitor


def test_dashboard_uses_repository_counts():
    import asyncio
    from unittest.mock import patch
    from web import main as web_main

    class FakeWatchlistRepository:
        def fetch_all(self):
            return [
                {"symbol": "AAA", "status": "WATCH"},
                {"symbol": "BBB", "status": "APPROVED"},
                {"symbol": "CCC", "status": "ARCHIVED"},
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

        def restore_ready_if_entry_in_progress(self, trade_id):
            if self.trade["status"] != "ENTRY_IN_PROGRESS":
                return False
            self.trade["status"] = "READY"
            return True

    class FakeOrderRepository:
        def __init__(self):
            self.orders = []
            self.audits = []
            self.status_at_create = []
            self.fail_before_create = False
            self.fail_after_create = False
            self.trade_repository = None

        def fetch_by_trade(self, trade_id):
            return [
                order for order in self.orders
                if order["trade_id"] == trade_id
            ]

        def create_order(self, order):
            self.status_at_create.append(
                (self.trade_repository or trade_repo).trade["status"]
            )
            if self.fail_before_create:
                raise RuntimeError("Create failed before persistence.")
            self.orders.append(dict(order))
            if self.fail_after_create:
                raise RuntimeError("Create result was ambiguous.")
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
    assert order_repo.status_at_create == ["ENTRY_IN_PROGRESS"]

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

    # A definite pre-persistence failure can restore READY for a later retry.
    retry_trade_repo = FakeTradeRepository()
    retry_order_repo = FakeOrderRepository()
    retry_order_repo.trade_repository = retry_trade_repo
    retry_order_repo.fail_before_create = True
    retry_executor = EntryExecutor(retry_trade_repo, retry_order_repo)
    failed_before_persist = retry_executor.execute(
        101,
        paper_fill_price=250,
    )
    assert failed_before_persist["success"] is False
    assert retry_trade_repo.trade["status"] == "READY"
    assert retry_order_repo.orders == []

    # If create_order may have persisted, keep the claim and block retries.
    ambiguous_trade_repo = FakeTradeRepository()
    ambiguous_order_repo = FakeOrderRepository()
    ambiguous_order_repo.trade_repository = ambiguous_trade_repo
    ambiguous_order_repo.fail_after_create = True
    ambiguous_executor = EntryExecutor(
        ambiguous_trade_repo,
        ambiguous_order_repo,
    )
    ambiguous = ambiguous_executor.execute(
        101,
        paper_fill_price=250,
    )
    assert ambiguous["success"] is False
    assert ambiguous_trade_repo.trade["status"] == "ENTRY_IN_PROGRESS"
    assert len(ambiguous_order_repo.orders) == 1
    assert ambiguous_executor.execute(101)["success"] is False
    assert len(ambiguous_order_repo.orders) == 1

    # Monitor-originated execution must never fall through to LIVE mode.
    from unittest.mock import patch
    import config.trading_config as trading_config
    paper_only_trade_repo = FakeTradeRepository()
    paper_only_order_repo = FakeOrderRepository()
    paper_only_order_repo.trade_repository = paper_only_trade_repo
    paper_only_executor = EntryExecutor(
        paper_only_trade_repo,
        paper_only_order_repo,
    )
    with patch.object(trading_config, "PAPER_TRADE", False):
        paper_only_result = paper_only_executor.execute(
            101,
            paper_fill_price=250,
            paper_only=True,
        )
    assert paper_only_result["success"] is False
    assert paper_only_order_repo.orders == []
    assert paper_only_trade_repo.trade["status"] == "READY"

    print("PAPER entry execution: OK")
    print("Trade lifecycle transition: OK")
    print("Duplicate entry protection: OK")
    print("Unknown trade rejection: OK")
    print("Existing pending order protection: OK")
    print("Atomic PAPER claim and ambiguous create recovery: OK")


def test_trade_repository_atomic_entry_restore():
    from repositories.trade_repository import TradeRepository

    with tempfile.TemporaryDirectory() as temp_dir:
        db_path = Path(temp_dir) / "trade_claims.db"
        connection = sqlite3.connect(db_path)
        connection.execute("""
            CREATE TABLE tradefriend_trades (
                id INTEGER PRIMARY KEY,
                status TEXT NOT NULL,
                updated_at TEXT
            )
        """)
        connection.executemany(
            "INSERT INTO tradefriend_trades (id, status) VALUES (?, ?)",
            [(1, "READY"), (2, "ENTRY_IN_PROGRESS")],
        )
        connection.commit()
        connection.close()

        repository = TradeRepository.__new__(TradeRepository)
        repository.db_path = str(db_path)

        assert repository.restore_ready_if_entry_in_progress(1) is False
        assert repository.restore_ready_if_entry_in_progress(2) is True

        connection = sqlite3.connect(db_path)
        try:
            statuses = dict(connection.execute(
                "SELECT id, status FROM tradefriend_trades"
            ))
        finally:
            connection.close()
        assert statuses == {1: "READY", 2: "READY"}


def _make_ready_monitor_fixture(
    *,
    ltp=100.0,
    plan_status="APPROVED",
    expiry_date=None,
    latest_plan_id=501,
    quote_error=None,
    quote_symbol="TEST-EQ",
    active_trade_exists=False,
    existing_orders=None,
    fail_after_create=False,
):
    from copy import deepcopy

    from core.ready_trade_monitor import ReadyTradeMonitor

    trade = {
        "id": 101,
        "symbol": "TEST-EQ",
        "side": "BUY",
        "status": "READY",
        "swing_plan_id": 501,
        "planned_entry": 100.0,
        "entry": 100.0,
        "qty": 5,
        "initial_qty": 5,
        "remaining_qty": 5,
        "sl": 90.0,
        "target": 120.0,
    }

    class FakeTradeRepository:
        def __init__(self):
            self.trade = deepcopy(trade)
            self.active_trade_exists = active_trade_exists
            self.applied_entry_fills = []
            self.invalidate_calls = []

        def fetch_by_id(self, trade_id):
            return (
                deepcopy(self.trade)
                if int(trade_id) == self.trade["id"] else None
            )

        def fetch_ready_trades(self):
            return (
                [deepcopy(self.trade)]
                if self.trade["status"] == "READY" else []
            )

        def fetch_active_trades(self):
            if self.trade["status"] in {
                "READY", "ENTRY_IN_PROGRESS", "OPEN", "PARTIAL"
            }:
                return [deepcopy(self.trade)]
            return []

        def has_open_trade(self, symbol, include_ready=True):
            return self.active_trade_exists

        def promote_if_ready(self, trade_id):
            if (
                int(trade_id) != self.trade["id"]
                or self.trade["status"] != "READY"
            ):
                return False
            self.trade["status"] = "ENTRY_IN_PROGRESS"
            return True

        def restore_ready_if_entry_in_progress(self, trade_id):
            if self.trade["status"] != "ENTRY_IN_PROGRESS":
                return False
            self.trade["status"] = "READY"
            return True

        def apply_entry_fill(
            self,
            trade_id,
            order_id,
            filled_qty,
            avg_price,
            complete=False,
            failed=False,
            execution_time=None,
        ):
            if self.trade["status"] not in {
                "ENTRY_IN_PROGRESS", "PARTIAL", "OPEN", "INVALID"
            }:
                return False
            self.applied_entry_fills.append({
                "trade_id": trade_id,
                "order_id": order_id,
                "filled_qty": filled_qty,
                "avg_price": avg_price,
                "complete": complete,
                "failed": failed,
            })
            self.trade["entry"] = avg_price
            self.trade["qty"] = filled_qty
            self.trade["remaining_qty"] = filled_qty
            self.trade["status"] = "OPEN" if complete else "PARTIAL"
            return True

        def invalidate_trade(self, trade_id, reason):
            self.invalidate_calls.append((trade_id, reason))
            if self.trade["status"] != "READY":
                return False
            self.trade["status"] = "INVALID"
            self.trade["invalid_reason"] = reason
            return True

    class FakeSwingPlanRepository:
        def fetch_by_id(self, plan_id):
            if str(plan_id) != "501":
                return None
            return {
                "id": 501,
                "symbol": "TEST-EQ",
                "status": plan_status,
                "expiry_date": expiry_date,
                "sl": 90.0,
            }

        def get_valid_approved_plan_ids(self, today):
            if plan_status != "APPROVED":
                return set()
            if expiry_date and expiry_date < today:
                return set()
            return {501}

        def get_latest_approved_plan_id_by_symbol(self, symbol):
            return latest_plan_id

    class FakeStockRepository:
        def get_active_symbol(self, symbol):
            return {
                "symbol": symbol,
                "trading_symbol": "TEST-EQ",
                "token": "123",
            }

    class FakeOrderRepository:
        def __init__(self):
            self.orders = deepcopy(existing_orders or [])
            self.audits = []
            self.create_calls = 0
            self.status_at_create = []
            self.fail_after_create = fail_after_create

        def fetch_by_trade(self, trade_id):
            return deepcopy([
                order for order in self.orders
                if int(order["trade_id"]) == int(trade_id)
            ])

        def fetch_by_id(self, order_id):
            for order in self.orders:
                if str(order.get("id")) == str(order_id):
                    return deepcopy(order)
            return None

        def create_order(self, order):
            assert trade_repo.trade["status"] == "ENTRY_IN_PROGRESS"
            self.create_calls += 1
            self.status_at_create.append(trade_repo.trade["status"])
            order = deepcopy(order)
            order["id"] = max(
                [int(item.get("id") or 0) for item in self.orders] or [0]
            ) + 1
            self.orders.append(order)
            if self.fail_after_create:
                raise RuntimeError("Ambiguous order persistence result.")
            return order["id"]

        def record_audit(self, audit):
            self.audits.append(deepcopy(audit))
            return len(self.audits)

        def update_order_status(
            self,
            order_id,
            status,
            filled_qty=None,
            avg_price=None,
            rejection_reason=None,
        ):
            for order in self.orders:
                if str(order.get("id")) == str(order_id):
                    order["status"] = status
                    if filled_qty is not None:
                        order["filled_qty"] = filled_qty
                    if avg_price is not None:
                        order["avg_price"] = avg_price
                    return True
            return False

        def update_reconciliation(
            self,
            order_id,
            retry_count,
            error,
        ):
            return True

    class FakeSettingsRepository:
        def __init__(self):
            self.fills = []

        def apply_order_capital_fill(
            self,
            order_id,
            leg_type,
            filled_qty,
            avg_price,
        ):
            self.fills.append(
                (order_id, leg_type, filled_qty, avg_price)
            )

    class FakeTradeHistoryRepository:
        pass

    class FakeQuoteProvider:
        def get_ltp(self, *args):
            if quote_error:
                raise quote_error
            return {
                "ltp": ltp,
                "response_symbol": quote_symbol,
            }

    trade_repo = FakeTradeRepository()
    order_repo = FakeOrderRepository()
    settings_repo = FakeSettingsRepository()
    monitor = ReadyTradeMonitor(
        trade_repo=trade_repo,
        swing_plan_repo=FakeSwingPlanRepository(),
        stock_repo=FakeStockRepository(),
        order_repo=order_repo,
        settings_repo=settings_repo,
        trade_history_repo=FakeTradeHistoryRepository(),
        quote_provider=FakeQuoteProvider(),
    )
    return monitor, trade_repo, order_repo, settings_repo


def test_ready_trade_monitor_price_boundaries():
    from unittest.mock import patch
    import config.trading_config as trading_config

    cases = (
        (99.99, "WAITING", "READY", 0),
        (100.00, "RECONCILED", "OPEN", 1),
        (102.00, "RECONCILED", "OPEN", 1),
        (102.01, "WAITING", "READY", 0),
    )

    with patch.object(trading_config, "PAPER_TRADE", True), patch(
        "core.ready_trade_monitor.is_market_open",
        return_value=True,
    ):
        for ltp, expected_result, expected_trade_status, order_count in cases:
            monitor, trade_repo, order_repo, settings_repo = (
                _make_ready_monitor_fixture(ltp=ltp)
            )
            result = monitor.run_cycle()

            assert result["results"][0]["status"] == expected_result
            assert trade_repo.trade["status"] == expected_trade_status
            assert order_repo.create_calls == order_count
            assert len(trade_repo.applied_entry_fills) == order_count
            assert len(settings_repo.fills) == order_count
            if order_count:
                assert order_repo.status_at_create == [
                    "ENTRY_IN_PROGRESS"
                ]


def test_ready_trade_monitor_invalid_quote_and_plan():
    from datetime import date, timedelta
    from unittest.mock import patch

    import config.trading_config as trading_config

    yesterday = (date.today() - timedelta(days=1)).isoformat()
    scenarios = (
        {
            "kwargs": {"ltp": 0},
            "expected_status": "WAITING",
        },
        {
            "kwargs": {"quote_error": RuntimeError("NSE unavailable")},
            "expected_status": "WAITING",
        },
        {
            "kwargs": {"quote_symbol": "OTHER"},
            "expected_status": "WAITING",
        },
        {
            "kwargs": {
                "plan_status": "APPROVED",
                "expiry_date": yesterday,
            },
            "expected_status": "INVALIDATED",
        },
        {
            "kwargs": {"plan_status": "EXPIRED"},
            "expected_status": "INVALIDATED",
        },
        {
            "kwargs": {"latest_plan_id": 999},
            "expected_status": "BLOCKED",
        },
    )

    with patch.object(trading_config, "PAPER_TRADE", True), patch(
        "core.ready_trade_monitor.is_market_open",
        return_value=True,
    ):
        for scenario in scenarios:
            monitor, trade_repo, order_repo, _ = (
                _make_ready_monitor_fixture(**scenario["kwargs"])
            )
            result = monitor.run_cycle()

            assert result["results"][0]["status"] == (
                scenario["expected_status"]
            )
            if scenario["expected_status"] == "INVALIDATED":
                assert trade_repo.trade["status"] == "INVALID"
                assert len(trade_repo.invalidate_calls) == 1
                retry = monitor.run_cycle()
                assert retry["processed"] == 0
                assert len(trade_repo.invalidate_calls) == 1
            else:
                assert trade_repo.trade["status"] == "READY"
                assert trade_repo.invalidate_calls == []
            assert order_repo.create_calls == 0

        monitor, trade_repo, order_repo, _ = _make_ready_monitor_fixture(
            ltp=89.99
        )
        below_sl = monitor.run_cycle()
        assert below_sl["results"][0]["status"] == "INVALIDATED"
        assert trade_repo.trade["status"] == "INVALID"
        assert "below planned stop loss" in (
            trade_repo.trade["invalid_reason"]
        )
        assert order_repo.create_calls == 0

        monitor, trade_repo, order_repo, _ = _make_ready_monitor_fixture(
            ltp=90.0
        )
        at_sl = monitor.run_cycle()
        assert at_sl["results"][0]["status"] == "WAITING"
        assert trade_repo.trade["status"] == "READY"
        assert trade_repo.invalidate_calls == []


def test_ready_trade_monitor_order_recovery():
    from unittest.mock import patch

    import config.trading_config as trading_config

    persisted_order = {
        "id": 901,
        "trade_id": 101,
        "broker": "PAPER",
        "broker_order_id": "PAPER-901",
        "leg_type": "ENTRY",
        "order_mode": "PAPER",
        "side": "BUY",
        "qty": 5,
        "filled_qty": 0,
        "avg_price": 0,
        "status": "PENDING",
        "paper_fill_qty": 5,
        "paper_fill_price": 100.75,
    }

    with patch.object(trading_config, "PAPER_TRADE", True), patch(
        "core.ready_trade_monitor.is_market_open",
        return_value=True,
    ):
        monitor, trade_repo, order_repo, settings_repo = (
            _make_ready_monitor_fixture(
                existing_orders=[persisted_order],
            )
        )
        result = monitor.run_cycle()

        assert result["results"][0]["status"] == "RECONCILED"
        assert trade_repo.trade["status"] == "OPEN"
        assert order_repo.create_calls == 0
        assert trade_repo.applied_entry_fills == [{
            "trade_id": 101,
            "order_id": 901,
            "filled_qty": 5,
            "avg_price": 100.75,
            "complete": True,
            "failed": False,
        }]
        assert settings_repo.fills == [
            (901, "ENTRY", 5, 100.75)
        ]

        ambiguous_order = dict(persisted_order)
        ambiguous_order["paper_fill_price"] = None
        monitor, trade_repo, order_repo, _ = (
            _make_ready_monitor_fixture(
                existing_orders=[ambiguous_order],
            )
        )
        ambiguous = monitor.run_cycle()
        assert ambiguous["results"][0]["status"] == (
            "PENDING_RECONCILIATION"
        )
        assert trade_repo.trade["status"] == "ENTRY_IN_PROGRESS"
        assert order_repo.create_calls == 0

        monitor, trade_repo, order_repo, _ = (
            _make_ready_monitor_fixture(
                ltp=100,
                fail_after_create=True,
            )
        )
        first_attempt = monitor.run_cycle()
        assert first_attempt["results"][0]["status"] == (
            "EXECUTION_FAILED"
        )
        assert trade_repo.trade["status"] == "ENTRY_IN_PROGRESS"
        recovered_attempt = monitor.run_cycle()
        assert recovered_attempt["results"][0]["status"] == "RECONCILED"
        assert trade_repo.trade["status"] == "OPEN"
        assert order_repo.create_calls == 1

        second_order = dict(persisted_order)
        second_order["id"] = 902
        second_order["broker_order_id"] = "PAPER-902"
        monitor, trade_repo, order_repo, _ = (
            _make_ready_monitor_fixture(
                existing_orders=[persisted_order, second_order],
            )
        )
        multiple = monitor.run_cycle()
        assert multiple["results"][0]["status"] == (
            "PENDING_RECONCILIATION"
        )
        assert trade_repo.trade["status"] == "ENTRY_IN_PROGRESS"
        assert order_repo.create_calls == 0


def test_ready_trade_monitor_repeated_cycle_and_active_exclusion():
    from unittest.mock import patch

    import config.trading_config as trading_config

    with patch.object(trading_config, "PAPER_TRADE", True), patch(
        "core.ready_trade_monitor.is_market_open",
        return_value=True,
    ):
        monitor, trade_repo, order_repo, _ = (
            _make_ready_monitor_fixture(ltp=100)
        )
        first = monitor.run_cycle()
        second = monitor.run_cycle()
        assert first["results"][0]["status"] == "RECONCILED"
        assert second["processed"] == 0
        assert order_repo.create_calls == 1

        monitor, trade_repo, order_repo, _ = (
            _make_ready_monitor_fixture(
                ltp=100,
                active_trade_exists=True,
            )
        )
        blocked = monitor.run_cycle()
        assert blocked["results"][0]["status"] == "WAITING"
        assert trade_repo.trade["status"] == "READY"
        assert order_repo.create_calls == 0


def test_entry_executor_atomic_claim_concurrency():
    import threading
    from copy import deepcopy
    from unittest.mock import patch

    import config.trading_config as trading_config
    from core.entry_executor import EntryExecutor

    class FakeTradeRepository:
        def __init__(self):
            self.lock = threading.Lock()
            self.trade = {
                "id": 101,
                "symbol": "TEST-EQ",
                "side": "BUY",
                "qty": 5,
                "entry": 100,
                "status": "READY",
            }

        def fetch_by_id(self, trade_id):
            with self.lock:
                return deepcopy(self.trade)

        def promote_if_ready(self, trade_id):
            with self.lock:
                if self.trade["status"] != "READY":
                    return False
                self.trade["status"] = "ENTRY_IN_PROGRESS"
                return True

        def restore_ready_if_entry_in_progress(self, trade_id):
            with self.lock:
                if self.trade["status"] != "ENTRY_IN_PROGRESS":
                    return False
                self.trade["status"] = "READY"
                return True

    class FakeOrderRepository:
        def __init__(self, trade_repo):
            self.trade_repo = trade_repo
            self.orders = []
            self.lock = threading.Lock()
            self.read_barrier = threading.Barrier(2)
            self.read_count = 0

        def fetch_by_trade(self, trade_id):
            with self.lock:
                result = deepcopy(self.orders)
                should_wait = self.read_count < 2
                self.read_count += 1
            if should_wait:
                self.read_barrier.wait(timeout=2)
            return result

        def create_order(self, order):
            assert self.trade_repo.trade["status"] == (
                "ENTRY_IN_PROGRESS"
            )
            with self.lock:
                self.orders.append(deepcopy(order))
                return len(self.orders)

        def record_audit(self, audit):
            return True

    trade_repo = FakeTradeRepository()
    order_repo = FakeOrderRepository(trade_repo)
    executor = EntryExecutor(trade_repo, order_repo)
    results = []

    def execute():
        results.append(executor.execute(101, paper_fill_price=100))

    with patch.object(trading_config, "PAPER_TRADE", True):
        workers = [
            threading.Thread(target=execute),
            threading.Thread(target=execute),
        ]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(timeout=3)

    assert all(not worker.is_alive() for worker in workers)
    assert sum(bool(result.get("success")) for result in results) == 1
    assert len(order_repo.orders) == 1
    assert trade_repo.trade["status"] == "ENTRY_IN_PROGRESS"


def test_monitor_cycle_lifecycle_and_isolation():
    import threading
    import time
    from unittest.mock import patch

    import config.trading_config as trading_config
    import core.trade_scheduler as scheduler_module
    import core.watchlist_entry_service as watchlist_module
    import web.main as web_main
    import web.monitor_control as monitor_module
    from core.paper_monitor_cycle import PaperMonitorCycle
    from core.trade_scheduler import TradeScheduler
    from web.monitor_control import WebTradeMonitorController

    calls = []
    cycle_started = threading.Event()
    finish_cycle = threading.Event()

    def blocking_cycle():
        calls.append("cycle")
        cycle_started.set()
        finish_cycle.wait(timeout=2)
        return {"status": "COMPLETED"}

    with patch.object(trading_config, "PAPER_TRADE", True):
        controller = WebTradeMonitorController(blocking_cycle)
        controller.MONITOR_INTERVAL_SECONDS = 0.01
        started = controller.start()
        assert started["state"] == "RUNNING"
        assert cycle_started.wait(timeout=1)
        stopping = controller.stop()
        assert stopping["state"] == "STOPPING"
        finish_cycle.set()
        controller._thread.join(timeout=2)
        assert controller.status()["state"] == "STOPPED"
        time.sleep(0.03)
        assert calls == ["cycle"]

    disabled_calls = []
    with patch.object(trading_config, "PAPER_TRADE", False):
        disabled = WebTradeMonitorController(
            lambda: disabled_calls.append("cycle")
        )
        assert disabled.start()["state"] == "STOPPED"
        assert disabled_calls == []

    cycle_events = []

    class FakeReadyMonitor:
        def run_cycle(self):
            cycle_events.append("ready")
            return {"status": "COMPLETED"}

    cycle = PaperMonitorCycle(
        exit_cycle=lambda: (
            cycle_events.append("exit") or {"status": "COMPLETED"}
        ),
        ready_monitor_factory=FakeReadyMonitor,
    )
    with patch.object(trading_config, "PAPER_TRADE", True):
        cycle_result = cycle.run()
    assert cycle_result["status"] == "COMPLETED"
    assert cycle_events == ["exit", "ready"]

    concurrent_started = threading.Event()
    finish_concurrent = threading.Event()
    concurrent_ready_calls = []

    def slow_exit_cycle():
        concurrent_started.set()
        finish_concurrent.wait(timeout=2)
        return {"status": "COMPLETED"}

    class CountingReadyMonitor:
        def run_cycle(self):
            concurrent_ready_calls.append("ready")
            return {"status": "COMPLETED"}

    serialized_cycle = PaperMonitorCycle(
        exit_cycle=slow_exit_cycle,
        ready_monitor_factory=CountingReadyMonitor,
    )
    with patch.object(trading_config, "PAPER_TRADE", True):
        first_result = []
        worker = threading.Thread(
            target=lambda: first_result.append(serialized_cycle.run())
        )
        worker.start()
        assert concurrent_started.wait(timeout=1)
        overlapping = serialized_cycle.run()
        assert overlapping["status"] == "BUSY"
        finish_concurrent.set()
        worker.join(timeout=2)
    assert not worker.is_alive()
    assert first_result[0]["status"] == "COMPLETED"
    assert concurrent_ready_calls == ["ready"]

    # The monitor-only wiring calls only the existing exit cycle helper.
    class ClosableReadyMonitor(FakeReadyMonitor):
        def close(self):
            pass

    with (
        patch.object(trading_config, "PAPER_TRADE", True),
        patch.object(
            TradeScheduler,
            "_run_paper_trade_monitoring",
            return_value={"status": "COMPLETED"},
        ) as exit_cycle,
        patch.object(
            TradeScheduler,
            "start",
            side_effect=AssertionError("Full scheduler must not start."),
        ),
        patch.object(
            scheduler_module,
            "DailyScanner",
            side_effect=AssertionError("Scanner must not start."),
        ),
        patch.object(
            scheduler_module,
            "DecisionRunner",
            side_effect=AssertionError("DecisionRunner must not start."),
        ),
        patch.object(
            watchlist_module,
            "WatchlistEntryService",
            side_effect=AssertionError(
                "WatchlistEntryService must not be invoked."
            ),
        ),
        patch.object(
            monitor_module,
            "_build_ready_monitor",
            return_value=ClosableReadyMonitor(),
        ),
    ):
        monitor_result = monitor_module._run_monitor_cycle()
    assert monitor_result["status"] == "COMPLETED"
    exit_cycle.assert_called_once()

    route_methods = {
        (route.path, method)
        for route in web_main.app.routes
        for method in (getattr(route, "methods", None) or ())
    }
    assert ("/api/trade-monitor/status", "GET") in route_methods
    assert ("/api/trade-monitor/start", "POST") in route_methods
    assert ("/api/trade-monitor/stop", "POST") in route_methods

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

        def fetch_latest_entry_plan_by_symbol(self, symbol):
            return {
                "id": 501,
                "symbol": symbol,
                "status": self.status,
                "entry": 100,
            }

    class FakeTradeRepository:
        def __init__(self, trades):
            self.trades = deepcopy(trades)

        def fetch_active_trades(self):
            return deepcopy(self.trades)

    class FakeQuoteProvider:
        def __init__(
            self,
            ltp,
            returned_symbol="TEST",
            response=None,
            exception=None,
            use_custom_response=False,
        ):
            self.ltp = ltp
            self.returned_symbol = returned_symbol
            self.response = response
            self.exception = exception
            self.use_custom_response = use_custom_response
            self.calls = []

        def get_ltp(self, **kwargs):
            self.calls.append(kwargs)
            if self.exception is not None:
                raise self.exception
            if self.use_custom_response:
                return deepcopy(self.response)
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

        def execute(
            self,
            trade_id,
            paper_fill_price=None,
            paper_only=False,
        ):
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
        include_trade=True,
        quote_response=None,
        use_custom_quote_response=False,
        quote_exception=None,
    ):
        watchlist_repo = FakeWatchlistRepository([{
            "id": 11, "symbol": "TEST-EQ", "status": watchlist_status,
        }])
        trades = [{
            "id": 101,
            "symbol": "TEST-EQ",
            "side": "BUY",
            "status": trade_status,
            "swing_plan_id": 501,
            "planned_entry": 100,
            "entry": 100,
        }] if include_trade else []
        trade_repo = FakeTradeRepository(trades)
        order_repo = FakeOrderRepository(include_pending)
        executor = FakeEntryExecutor(order_repo)
        quote_provider = FakeQuoteProvider(
            ltp,
            returned_symbol,
            response=quote_response,
            exception=quote_exception,
            use_custom_response=use_custom_quote_response,
        )
        service = WatchlistEntryService(
            watchlist_repo=watchlist_repo,
            swing_plan_repo=FakeSwingPlanRepository(
                status=plan_status,
                expiry_date=expiry_date,
                exists=plan_exists,
                latest_plan_id=latest_plan_id,
            ),
            trade_repo=trade_repo,
            quote_provider=quote_provider,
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
            assert result["summary"]["trade_lookup_attempted"] == 1
            assert result["summary"]["trade_linked"] == 1
            assert result["summary"]["trade_not_linked"] == 0
            assert result["summary"]["quote_requests_attempted"] == 1
            assert result["summary"]["quote_retrieval_successful"] == 1
            assert result["summary"]["quote_retrieval_failed"] == 0
            assert result["summary"]["quote_validation_passed"] == 1
            assert result["summary"]["quote_validation_failed"] == 0
            assert result["summary"]["entry_range_matched"] == 1
            assert result["summary"]["entry_range_mismatched"] == 0
            assert result["summary"]["early_exits"] == 0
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
            assert result["summary"]["entry_range_matched"] == 0
            assert result["summary"]["entry_range_mismatched"] == 1

        service, watchlist_repo, executor, _ = make_service(
            99, watchlist_status="WAITING"
        )
        original_items = deepcopy(watchlist_repo.items)
        result = service.evaluate()
        assert result["results"][0]["status"] == "WAITING"
        assert watchlist_repo.items == original_items
        assert executor.calls == []

        service, _, executor, _ = make_service(100, include_trade=False)
        with patch(
            "core.watchlist_entry_service.logger.warning"
        ) as warning_log, patch(
            "core.watchlist_entry_service.logger.info"
        ) as missing_info_log:
            missing_trade_result = service.evaluate()
        waiting_without_trade = missing_trade_result["results"][0]
        assert waiting_without_trade["status"] == "WAITING"
        assert waiting_without_trade["plan_entry"] == 100
        assert waiting_without_trade["planned_entry"] == 100
        assert waiting_without_trade["entry_range"] == {
        "minimum": 100,
        "maximum": 102,
        }
        assert "ltp" not in waiting_without_trade
        assert service.quote_provider.calls == []
        assert missing_trade_result["summary"]["trade_lookup_attempted"] == 1
        assert missing_trade_result["summary"]["trade_linked"] == 0
        assert missing_trade_result["summary"]["trade_not_linked"] == 1
        assert missing_trade_result["summary"]["quote_requests_attempted"] == 0
        assert (
            waiting_without_trade["validations"]["quote_valid"]["status"]
            == "NOT_CHECKED"
        )
        assert waiting_without_trade["quote_retrieval_status"] == "NOT_ATTEMPTED"
        warning_messages = [
            str(call.args[0]) for call in warning_log.call_args_list
        ]
        assert any("TRADE_NOT_LINKED" in message for message in warning_messages)
        stop_calls = [
            call for call in missing_info_log.call_args_list
            if "PIPELINE_STOP" in str(call.args[0])
        ]
        assert len(stop_calls) == 1
        assert "QUOTE_RETRIEVAL" in str(stop_calls[0].args)
        assert missing_trade_result["summary"]["early_exits"] == 1
        assert executor.calls == []

        service, _, executor, _ = make_service(
            100,
            quote_response=None,
            use_custom_quote_response=True,
        )
        empty_quote = service.evaluate()
        empty_item = empty_quote["results"][0]
        assert empty_item["status"] == "PROCESSING_ERROR"
        assert empty_item["quote_retrieval_status"] == "FAILED"
        assert empty_item["validations"]["quote_valid"]["status"] == "FAILED"
        assert empty_quote["summary"]["quote_requests_attempted"] == 1
        assert empty_quote["summary"]["quote_retrieval_failed"] == 1
        assert empty_quote["summary"]["quote_validation_failed"] == 1
        assert empty_quote["summary"]["early_exits"] == 0
        assert executor.calls == []

        service, _, executor, _ = make_service(
            100,
            quote_response={
                "ltp": 0,
                "response_symbol": "TEST",
                "status": "OK",
            },
            use_custom_quote_response=True,
        )
        invalid_ltp = service.evaluate()
        invalid_item = invalid_ltp["results"][0]
        assert invalid_item["status"] == "PROCESSING_ERROR"
        assert invalid_item["quote_retrieval_status"] == "SUCCESS"
        assert invalid_item["validations"]["quote_valid"]["status"] == "FAILED"
        assert invalid_ltp["summary"]["quote_retrieval_successful"] == 1
        assert invalid_ltp["summary"]["quote_validation_failed"] == 1
        assert executor.calls == []

        service, _, executor, _ = make_service(
            100,
            quote_exception=RuntimeError("Injected quote-provider failure"),
        )
        with patch(
            "core.watchlist_entry_service.logger.exception"
        ) as error_log:
            quote_exception = service.evaluate()
        exception_item = quote_exception["results"][0]
        assert exception_item["status"] == "PROCESSING_ERROR"
        assert exception_item["quote_retrieval_status"] == "FAILED"
        assert quote_exception["summary"]["quote_requests_attempted"] == 1
        assert quote_exception["summary"]["quote_retrieval_failed"] == 1
        assert any(
            "QUOTE_ERROR" in str(call.args[0])
            for call in error_log.call_args_list
        )
        assert executor.calls == []

        service, _, executor, _ = make_service(
            100,
            returned_symbol="OTHER",
        )
        mismatched_quote = service.evaluate()
        mismatched_item = mismatched_quote["results"][0]
        assert mismatched_item["status"] == "PROCESSING_ERROR"
        assert mismatched_quote["summary"]["quote_validation_failed"] == 1
        assert mismatched_quote["summary"]["entry_range_mismatched"] == 0
        assert executor.calls == []

        service, _, executor, _ = make_service(100)
        with patch("core.watchlist_entry_service.logger.info") as info_log:
            logged_success = service.evaluate()
        assert logged_success["results"][0]["status"] == "EXECUTED"
        info_messages = [
            str(call.args[0]) for call in info_log.call_args_list
        ]
        for expected_stage in (
            "QUOTE_REQUEST_START",
            "QUOTE_RESPONSE",
            "ENTRY_PRICE_VALIDATION",
            "FINAL_DECISION",
        ):
            assert any(
                expected_stage in message for message in info_messages
            )
        assert service.quote_provider.calls == [{
            "exchange": "NSE",
            "trading_symbol": "TEST-EQ",
        }]
        assert executor.calls == [(101, 100.0)]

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
            assert service.quote_provider.calls == []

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
        assert service.quote_provider.calls == []
        assert executor.calls == []

        service, _, executor, _ = make_service(100, plan_status="PLANNED")
        invalid_plan = service.evaluate()["results"][0]
        assert invalid_plan["validations"]["plan_approved"]["status"] == "FAILED"
        assert invalid_plan["validations"]["quote_valid"]["status"] == "NOT_CHECKED"
        assert service.quote_provider.calls == []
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
                first_entry_time TEXT,
                entry_day TEXT,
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
                first_entry_time TEXT,
                entry_day TEXT,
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

        assert trade == ("EXITED", 0, 0, 100, 600)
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
        patch.object(scheduler_module, "is_market_open", return_value=True),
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
                first_entry_time TEXT,
                entry_day TEXT,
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
            "target": 350,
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
            "target": 150,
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
            action_type=None,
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
            patch.object(scheduler_module, "is_market_open",
                         return_value=True),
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


def test_trade_repository_ready_only_invalidation():
    from repositories.trade_repository import TradeRepository

    with tempfile.TemporaryDirectory() as temp_dir:
        db_path = Path(temp_dir) / "trade_invalidation.db"
        connection = sqlite3.connect(db_path)
        try:
            connection.execute("""
                CREATE TABLE tradefriend_trades (
                    id INTEGER PRIMARY KEY,
                    status TEXT NOT NULL,
                    updated_at TEXT
                )
            """)
            connection.executemany(
                """
                INSERT INTO tradefriend_trades (id, status)
                VALUES (?, ?)
                """,
                [
                    (1, "READY"),
                    (2, "ENTRY_IN_PROGRESS"),
                    (3, "OPEN"),
                    (4, "PARTIAL"),
                ],
            )
            connection.commit()
        finally:
            connection.close()

        repository = TradeRepository(db_path)
        try:
            assert repository.invalidate_trade(1, "Plan expired.")
            assert not repository.invalidate_trade(1, "Plan expired.")
            for trade_id in (2, 3, 4):
                assert not repository.invalidate_trade(
                    trade_id,
                    "Must not invalidate active execution.",
                )
            trade = repository.fetch_by_id(1)
            assert trade["status"] == "INVALID"
            assert trade["invalid_reason"] == "Plan expired."
            assert repository.fetch_by_id(2)["status"] == "ENTRY_IN_PROGRESS"
            assert repository.fetch_by_id(3)["status"] == "OPEN"
            assert repository.fetch_by_id(4)["status"] == "PARTIAL"
        finally:
            repository.close()


def test_decision_engine_does_not_repeat_confidence_gate():
    from unittest.mock import patch

    from core.decision_engine import DecisionEngine
    from core.trade_status import PlanStatus

    class FakeTradeRepository:
        def has_open_trade(self, symbol, include_ready=False):
            return False

        def fetch_ready_by_symbol(self, symbol):
            return None

    class FakeSizer:
        def calculate(self, entry_price):
            return {"qty": 4, "position_value": entry_price * 4}

    class FakeRiskManager:
        def can_take_trade(self, **kwargs):
            return True, "allowed", kwargs["candidate_qty"]

    engine = DecisionEngine.__new__(DecisionEngine)
    engine.trade_repo = FakeTradeRepository()
    engine.sizer = FakeSizer()
    engine.risk_manager = FakeRiskManager()
    plan = {
        "id": 9,
        "symbol": "PERSISTED-EQ",
        "direction": "BUY",
        "entry": 100,
        "sl": 95,
        "target1": 110,
        "confidence": 1,
        "atr": 2,
    }

    with patch("core.decision_engine.DISABLE_NEW_TRADES", False):
        result = engine.evaluate(plan)

    assert result["decision"] == PlanStatus.APPROVED
    assert result["trade"]["confidence"] == 1


def test_watchlist_cleanup_preview_and_confirmation():
    from datetime import date

    from core.watchlist_cleanup_service import WatchlistCleanupService

    today = date(2026, 1, 20)
    watchlist_rows = [
        {
            "symbol": "WATCH-OLD",
            "status": "WATCH",
            "scanned_on": "2026-01-16",
            "decision_at": None,
        },
        {
            "symbol": "WATCH-BOUNDARY",
            "status": "WATCH",
            "scanned_on": "2026-01-17",
            "decision_at": None,
        },
        {
            "symbol": "APPROVED-OLD",
            "status": "APPROVED",
            "scanned_on": "2026-01-18",
            "decision_at": "2026-01-09 10:00:00",
        },
        {
            "symbol": "APPROVED-BOUNDARY",
            "status": "APPROVED",
            "scanned_on": "2026-01-18",
            "decision_at": "2026-01-10 10:00:00",
        },
        {
            "symbol": "APPROVED-READY",
            "status": "APPROVED",
            "scanned_on": "2026-01-18",
            "decision_at": "2026-01-18 10:00:00",
        },
        {
            "symbol": "APPROVED-SL",
            "status": "APPROVED",
            "scanned_on": "2026-01-18",
            "decision_at": "2026-01-18 10:00:00",
        },
        {
            "symbol": "APPROVED-BAD-QUOTE",
            "status": "APPROVED",
            "scanned_on": "2026-01-18",
            "decision_at": "2026-01-18 10:00:00",
        },
        {
            "symbol": "APPROVED-OPEN",
            "status": "APPROVED",
            "scanned_on": "2026-01-01",
            "decision_at": "2026-01-01 10:00:00",
        },
        {
            "symbol": "APPROVED-IN-PROGRESS",
            "status": "APPROVED",
            "scanned_on": "2026-01-01",
            "decision_at": "2026-01-01 10:00:00",
        },
        {
            "symbol": "APPROVED-PARTIAL",
            "status": "APPROVED",
            "scanned_on": "2026-01-01",
            "decision_at": "2026-01-01 10:00:00",
        },
        {
            "symbol": "APPROVED-RECON",
            "status": "APPROVED",
            "scanned_on": "2026-01-01",
            "decision_at": "2026-01-01 10:00:00",
        },
        {
            "symbol": "APPROVED-PENDING",
            "status": "APPROVED",
            "scanned_on": "2026-01-01",
            "decision_at": "2026-01-01 10:00:00",
        },
        {
            "symbol": "APPROVED-STALE",
            "status": "APPROVED",
            "scanned_on": "2026-01-18",
            "decision_at": "2026-01-09 10:00:00",
        },
        {
            "symbol": "ARCHIVED-OLD",
            "status": "ARCHIVED",
            "scanned_on": "2026-01-01",
            "decision_at": None,
        },
    ]
    trades = [
        {
            "id": 11,
            "symbol": "APPROVED-READY",
            "swing_plan_id": 101,
            "status": "READY",
            "created_on": "2026-01-09",
        },
        {
            "id": 12,
            "symbol": "APPROVED-SL",
            "swing_plan_id": 102,
            "status": "READY",
            "created_on": "2026-01-18",
        },
        {
            "id": 13,
            "symbol": "APPROVED-OPEN",
            "swing_plan_id": 103,
            "status": "OPEN",
            "created_on": "2026-01-01",
        },
        {
            "id": 15,
            "symbol": "APPROVED-IN-PROGRESS",
            "swing_plan_id": 108,
            "status": "ENTRY_IN_PROGRESS",
            "created_on": "2026-01-01",
        },
        {
            "id": 16,
            "symbol": "APPROVED-PARTIAL",
            "swing_plan_id": 109,
            "status": "PARTIAL",
            "created_on": "2026-01-01",
        },
        {
            "id": 17,
            "symbol": "APPROVED-RECON",
            "swing_plan_id": 111,
            "status": "INVALID",
            "created_on": "2026-01-01",
        },
        {
            "id": 14,
            "symbol": "APPROVED-PENDING",
            "swing_plan_id": 104,
            "status": "READY",
            "created_on": "2026-01-01",
        },
    ]
    plans = {
        "APPROVED-READY": {"id": 101, "sl": 90, "status": "APPROVED"},
        "APPROVED-SL": {"id": 102, "sl": 90, "status": "APPROVED"},
        "APPROVED-BAD-QUOTE": {"id": 105, "sl": 90, "status": "APPROVED"},
        "APPROVED-OPEN": {"id": 103, "sl": 90, "status": "APPROVED"},
        "APPROVED-PENDING": {"id": 104, "sl": 90, "status": "APPROVED"},
        "APPROVED-OLD": {"id": 106, "sl": 90, "status": "APPROVED"},
        "APPROVED-BOUNDARY": {"id": 110, "sl": 90, "status": "APPROVED"},
        "APPROVED-STALE": {"id": 107, "sl": 90, "status": "APPROVED"},
        "APPROVED-IN-PROGRESS": {
            "id": 108, "sl": 90, "status": "APPROVED"
        },
        "APPROVED-PARTIAL": {"id": 109, "sl": 90, "status": "APPROVED"},
        "APPROVED-RECON": {"id": 111, "sl": 90, "status": "APPROVED"},
    }

    class FakeWatchlistRepository:
        def fetch_all(self):
            return [dict(row) for row in watchlist_rows]

        def fetch_by_symbol(self, symbol):
            row = next(
                (item for item in watchlist_rows if item["symbol"] == symbol),
                None,
            )
            return dict(row) if row else None

        def delete_if_unchanged(
            self,
            symbol,
            status,
            scanned_on,
            decision_at,
            decision_reason,
        ):
            row = next(
                (item for item in watchlist_rows if item["symbol"] == symbol),
                None,
            )
            if not row or (
                row["status"] != status
                or row["scanned_on"] != scanned_on
                or row["decision_at"] != decision_at
                or row.get("decision_reason") != decision_reason
            ):
                return False
            watchlist_rows.remove(row)
            return True

    class FakeSwingPlanRepository:
        def fetch_latest_for_symbol(self, symbol):
            return plans.get(symbol)

    class FakeTradeRepository:
        def __init__(self):
            self.invalidated = []

        def fetch_by_symbol(self, symbol):
            return [trade for trade in trades if trade["symbol"] == symbol]

        def fetch_by_id(self, trade_id):
            return next(
                (trade for trade in trades if trade["id"] == trade_id),
                None,
            )

        def invalidate_trade(self, trade_id, reason):
            trade = self.fetch_by_id(trade_id)
            if not trade or trade["status"] != "READY":
                return False
            trade["status"] = "INVALID"
            trade["invalid_reason"] = reason
            self.invalidated.append(trade_id)
            return True

    class FakeOrderRepository:
        def fetch_by_trade(self, trade_id):
            if trade_id == 14:
                return [{"status": "PENDING", "recon_error": None}]
            if trade_id == 16:
                return [{"status": "CANCELLED", "recon_error": "retry"}]
            if trade_id == 17:
                return [{"status": "CANCELLED", "recon_error": "unresolved"}]
            return []

    class FakeStockRepository:
        def get_active_symbol(self, symbol):
            return {
                "symbol": symbol,
                "trading_symbol": f"{symbol}-EQ",
                "token": "1",
            }

    class FakeQuoteProvider:
        def get_ltp(self, exchange, symbol, token):
            if symbol.startswith("APPROVED-BAD-QUOTE"):
                return {
                    "ltp": 80,
                    "response_symbol": "UNRELATED-EQ",
                }
            if symbol.startswith("APPROVED-SL"):
                return {"ltp": 89, "response_symbol": "APPROVED-SL"}
            return {"ltp": 100, "response_symbol": symbol}

    trade_repo = FakeTradeRepository()
    history_records = [{"id": 1, "symbol": "KEEP-HISTORY"}]
    capital_ledger = [{"order_id": 91, "amount": 100}]
    order_records = [{"trade_id": 14, "status": "PENDING"}]
    service = WatchlistCleanupService(
        watchlist_repo=FakeWatchlistRepository(),
        swing_plan_repo=FakeSwingPlanRepository(),
        trade_repo=trade_repo,
        order_repo=FakeOrderRepository(),
        stock_repo=FakeStockRepository(),
        quote_provider=FakeQuoteProvider(),
        today=today,
    )

    preview = service.preview()
    candidates = preview["candidates"]
    candidate_symbols = {item["symbol"] for item in candidates}
    assert candidate_symbols == {
        "WATCH-OLD",
        "APPROVED-OLD",
        "APPROVED-READY",
        "APPROVED-SL",
        "APPROVED-STALE",
    }
    assert next(
        item for item in candidates if item["symbol"] == "WATCH-OLD"
    )["age_days"] == 4
    ready_candidate = next(
        item for item in candidates if item["symbol"] == "APPROVED-READY"
    )
    assert ready_candidate["ready_created_on"] == "2026-01-09"
    assert "READY trade older" in ready_candidate["cleanup_reason"]
    sl_candidate = next(
        item for item in candidates if item["symbol"] == "APPROVED-SL"
    )
    assert "below planned stop loss" in sl_candidate["cleanup_reason"]
    assert "APPROVED-BAD-QUOTE" not in candidate_symbols
    assert "APPROVED-OPEN" not in candidate_symbols
    assert "APPROVED-IN-PROGRESS" not in candidate_symbols
    assert "APPROVED-PARTIAL" not in candidate_symbols
    assert "APPROVED-PENDING" not in candidate_symbols
    assert "APPROVED-RECON" not in candidate_symbols
    assert "APPROVED-BOUNDARY" not in candidate_symbols
    assert "ARCHIVED-OLD" not in candidate_symbols
    assert "WATCH-BOUNDARY" not in candidate_symbols
    assert trade_repo.invalidated == []
    assert len(watchlist_rows) == 14

    stale_row = next(
        item for item in watchlist_rows
        if item["symbol"] == "APPROVED-STALE"
    )
    stale_row["decision_at"] = "2026-01-20 10:00:00"
    confirmed = service.confirm(candidates)
    assert confirmed["deleted"] == 4
    assert confirmed["skipped"] == 1
    assert confirmed["errors"] == 0
    assert trade_repo.invalidated == [11, 12]
    assert next(trade for trade in trades if trade["id"] == 11)[
        "status"
    ] == "INVALID"
    assert next(trade for trade in trades if trade["id"] == 12)[
        "status"
    ] == "INVALID"
    assert next(trade for trade in trades if trade["id"] == 13)[
        "status"
    ] == "OPEN"
    assert next(trade for trade in trades if trade["id"] == 14)[
        "status"
    ] == "READY"
    assert any(row["symbol"] == "APPROVED-PENDING" for row in watchlist_rows)
    assert any(row["symbol"] == "APPROVED-STALE" for row in watchlist_rows)
    assert history_records == [{"id": 1, "symbol": "KEEP-HISTORY"}]
    assert capital_ledger == [{"order_id": 91, "amount": 100}]
    assert order_records == [{"trade_id": 14, "status": "PENDING"}]

    repeated = service.confirm(candidates)
    assert repeated["deleted"] == 0
    assert trade_repo.invalidated == [11, 12]


def test_watchlist_cleanup_protects_unreconciled_entry_fill():
    from datetime import date

    from core.watchlist_cleanup_service import WatchlistCleanupService

    watchlist_row = {
        "symbol": "PARTIAL-ENTRY",
        "status": "APPROVED",
        "scanned_on": "2026-01-01",
        "decision_at": "2026-01-01 10:00:00",
        "decision_reason": "READY trade created",
    }
    trade = {
        "id": 21,
        "symbol": "PARTIAL-ENTRY",
        "swing_plan_id": 201,
        "status": "READY",
        "created_on": "2026-01-01",
    }

    class FakeWatchlistRepository:
        def fetch_all(self):
            return [dict(watchlist_row)]

    class FakeSwingPlanRepository:
        def fetch_latest_for_symbol(self, symbol):
            return {"id": 201, "sl": 90, "status": "APPROVED"}

    class FakeTradeRepository:
        def fetch_by_symbol(self, symbol):
            return [dict(trade)]

    class FakeOrderRepository:
        def fetch_by_trade(self, trade_id):
            return [{
                "leg_type": "ENTRY",
                "status": "CANCELLED",
                "filled_qty": 2,
                "recon_error": None,
            }]

    class FakeStockRepository:
        def get_active_symbol(self, symbol):
            return {
                "symbol": symbol,
                "trading_symbol": f"{symbol}-EQ",
                "token": "1",
            }

    class FakeQuoteProvider:
        def get_ltp(self, exchange, symbol, token):
            return {"ltp": 100, "response_symbol": symbol}

    service = WatchlistCleanupService(
        watchlist_repo=FakeWatchlistRepository(),
        swing_plan_repo=FakeSwingPlanRepository(),
        trade_repo=FakeTradeRepository(),
        order_repo=FakeOrderRepository(),
        stock_repo=FakeStockRepository(),
        quote_provider=FakeQuoteProvider(),
        today=date(2026, 1, 20),
    )

    preview = service.preview()
    assert preview["candidates"] == []
    assert preview["skipped"] == [{
        "symbol": "PARTIAL-ENTRY",
        "reason": "A pending or unresolved order exists.",
    }]

def test_historical_plan_revalidation_outcomes():
    from datetime import date, timedelta

    from core.historical_plan_revalidator import HistoricalPlanRevalidator
    from core.scan_result_builder import ScanResultBuilder
    from core.confidence_scorer import ConfidenceScorer
    from core.market_data_processor import MarketDataProcessor

    class FakeTradeRepo:
        def __init__(self, linked=None):
            self.linked = linked
            self.calls = []

        def fetch_by_swing_plan_id(self, plan_id):
            self.calls.append(plan_id)
            return self.linked

    class FakePlanRepo:
        def __init__(self, refresh_result=True):
            self.refresh_result = refresh_result
            self.refresh_calls = []

        def refresh_watch_plan(self, **kwargs):
            self.refresh_calls.append(kwargs)
            return self.refresh_result

    class FakeProcessor:
        def __init__(self, candles=None, error=None):
            self.candles = candles or []
            self.error = error
            self.calls = []

        def fetch_daily_candles(self, stock):
            self.calls.append(stock)
            if self.error:
                raise self.error
            return self.candles

    class FakeIndicatorCalculator:
        def calculate(self, candles):
            return {
                "htf_trend": True,
                "location": True,
                "rsi_confirmation": True,
                "volume_confirmation": True,
            }

    class FixedBuilder:
        def __init__(self, result):
            self.result = result
            self.received_candles = None

        def build(self, symbol, candles, indicators):
            self.received_candles = candles
            return self.result

    def make_plan():
        return {
            "id": 101,
            "symbol": "TEST-EQ",
            "watchlist_status": "WATCH",
            "watchlist_match_count": 1,
            "entry": 150.0,
            "sl": 145.0,
            "target1": 160.0,
            "rr": 2.0,
            "atr": 2.5,
            "confidence": 8,
            "score": 8,
        }

    def make_result(**overrides):
        result = {
            "entry": 150.0,
            "sl": 145.0,
            "target1": 160.0,
            "rr": 2.0,
            "atr": 2.5,
            "confidence": 8,
            "score": 8,
        }
        result.update(overrides)
        return result

    def make_revalidator(
        plan_repo=None,
        processor=None,
        builder=None,
        trade_repo=None,
        today=None,
    ):
        return HistoricalPlanRevalidator(
            plan_repo=plan_repo or FakePlanRepo(),
            trade_repo=trade_repo or FakeTradeRepo(),
            market_data_processor=processor or FakeProcessor(
                candles=[{"timestamp": "2026-12-30"}]
            ),
            result_builder=builder or FixedBuilder(make_result()),
            indicator_calculator=FakeIndicatorCalculator(),
            today=today or date(2026, 12, 31),
        )

    # V01: Unchanged plan must not trigger a repository refresh.
    repo = FakePlanRepo()
    result = make_revalidator(plan_repo=repo).revalidate(make_plan())

    assert result["status"] == "VALID_UNCHANGED"
    assert repo.refresh_calls == []

    # V02: Changed setup must refresh the same plan ID.
    repo = FakePlanRepo()
    changed = make_result(entry=151.0, confidence=9, score=9)

    result = make_revalidator(
        plan_repo=repo,
        builder=FixedBuilder(changed),
    ).revalidate(make_plan())

    assert result["status"] == "VALID_REFRESHED"
    assert len(repo.refresh_calls) == 1
    assert repo.refresh_calls[0]["plan_id"] == 101
    assert repo.refresh_calls[0]["updates"]["entry"] == 151.0
    assert repo.refresh_calls[0]["updates"]["score"] == 9

    # V03: Entry planner returning no plan must be rejected.
    class NoPlanPlanner:
        def create_plan(self, symbol, candles, indicators):
            return None

    builder = ScanResultBuilder(
        confidence_scorer=ConfidenceScorer(),
        entry_planner=NoPlanPlanner(),
    )

    result = builder.build(
        "TEST-EQ",
        [{"timestamp": "2026-12-30"}],
        {
            "htf_trend": True,
            "location": True,
            "rsi_confirmation": True,
            "volume_confirmation": True,
        },
    )

    assert result is None

    # V04: Confidence below 5 must be rejected by the real scorer/builder.
    class LowConfidencePlanner:
        def create_plan(self, symbol, candles, indicators):
            return {
                "entry": 150.0,
                "sl": 145.0,
                "target1": 160.0,
                "rr": 1.0,
                "atr": 2.5,
            }

    builder = ScanResultBuilder(
        confidence_scorer=ConfidenceScorer(),
        entry_planner=LowConfidencePlanner(),
    )

    result = builder.build(
        "TEST-EQ",
        [{"timestamp": "2026-12-30"}],
        {
            "htf_trend": True,
            "location": False,
            "rsi_confirmation": False,
            "volume_confirmation": False,
        },
    )

    assert ConfidenceScorer().calculate_confidence(
        htf_trend=True,
        location=False,
        rsi=False,
        volume=False,
        risk_reward=False,
    ) == 3
    assert result is None

    # V05: Provider failure must produce retryable HOLD.
    processor = FakeProcessor(error=RuntimeError("Provider unavailable"))

    result = make_revalidator(processor=processor).revalidate(make_plan())

    assert result["status"] == "HOLD"
    assert "retryable" in result["reason"].lower()

    # V06: Current-day and future candles must be excluded.
    processor = FakeProcessor(candles=[
        {"timestamp": "2026-12-30", "close": 150},
        {"timestamp": "2026-12-31", "close": 151},
        {"timestamp": "2027-01-01", "close": 152},
    ])
    builder = FixedBuilder(make_result())

    result = make_revalidator(
        processor=processor,
        builder=builder,
        today=date(2026, 12, 31),
    ).revalidate(make_plan())

    assert result["status"] == "VALID_UNCHANGED"
    assert [c["timestamp"] for c in builder.received_candles] == [
        "2026-12-30"
    ]

    # V07: No maximum historical-age policy is currently implemented.
    # This scenario is intentionally not marked PASS.

    # V08: Invalid OHLCV rows are rejected and duplicate dates deduplicated.
    class FakeProvider:
        def get_daily_candles(self, **kwargs):
            start = date(2025, 1, 1)
            rows = []

            for offset in range(200):
                candle_date = start + timedelta(days=offset)
                rows.append({
                    "date": candle_date.isoformat(),
                    "open": 100,
                    "high": 105,
                    "low": 95,
                    "close": 102,
                    "volume": 1000,
                })

            # Invalid high/low relationship.
            rows.append({
                "date": "2025-08-01",
                "open": 100,
                "high": 90,
                "low": 95,
                "close": 102,
                "volume": 1000,
            })

            # Duplicate date; this later row should win.
            rows.append({
                "date": "2025-07-19",
                "open": 100,
                "high": 1000,
                "low": 95,
                "close": 999,
                "volume": 1000,
            })

            return rows

    processor = MarketDataProcessor(
        market_data_provider=FakeProvider(),
        symbol_resolver=None,
    )

    candles = processor.fetch_daily_candles({"symbol": "TEST-EQ"})

    assert len(candles) == 200
    duplicate = next(
        candle for candle in candles
        if candle["timestamp"] == "2025-07-19"
    )
    assert duplicate["close"] == 999

    assert MarketDataProcessor._normalize_candle({
        "date": "2025-01-01",
        "open": 100,
        "high": 90,
        "low": 95,
        "close": 102,
        "volume": 1000,
    }) is None

    # V09: Missing exact Watchlist association must HOLD before fetching.
    processor = FakeProcessor(candles=[{"timestamp": "2026-12-30"}])
    plan = make_plan()
    plan["watchlist_match_count"] = 0

    result = make_revalidator(processor=processor).revalidate(plan)

    assert result["status"] == "HOLD"
    assert processor.calls == []

    # V10: Ambiguous exact association must HOLD before fetching.
    processor = FakeProcessor(candles=[{"timestamp": "2026-12-30"}])
    plan = make_plan()
    plan["watchlist_match_count"] = 2

    result = make_revalidator(processor=processor).revalidate(plan)

    assert result["status"] == "HOLD"
    assert processor.calls == []

    print("Historical revalidation V01-V06 and V08-V10 passed.")
    print("V07 remains untested: maximum historical-age policy is undefined.")

if __name__ == "__main__":
    main()
