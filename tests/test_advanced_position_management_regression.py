"""Permanent isolated regression coverage for advanced position management."""

import os
import sqlite3
import tempfile
import unittest
import importlib

import config.trading_config as trading_config
from core.entry_executor import EntryExecutor
from core.exit_executor import ExitExecutor
from core.order_reconciler import OrderReconciler
from core.trade_monitor import TradeMonitor
from core.trailing_stop_manager import TrailingStopManager
from core.trade_scheduler import TradeScheduler
from unittest.mock import patch
from repositories.order_repository import OrderRepository
from repositories.trade_repository import TradeRepository


TRADE_SCHEMA = """
CREATE TABLE tradefriend_trades (
    id INTEGER PRIMARY KEY AUTOINCREMENT, swing_plan_id INTEGER,
    symbol TEXT, side TEXT, entry REAL, sl REAL, trailing_sl REAL,
    target REAL, qty INTEGER, initial_qty INTEGER, remaining_qty INTEGER,
    position_value REAL, risk_amount REAL, planned_entry REAL,
    first_entry_time TEXT, confidence REAL, status TEXT, hold_mode INTEGER,
    entry_day TEXT, created_on TEXT, updated_at TEXT
)
"""

ORDER_SCHEMA = """
CREATE TABLE tradefriend_orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT, trade_id INTEGER, broker TEXT,
    broker_order_id TEXT, broker_unique_id TEXT, leg_type TEXT,
    order_mode TEXT, side TEXT, qty INTEGER, filled_qty INTEGER,
    avg_price REAL, status TEXT, rejection_reason TEXT,
    recon_retry_count INTEGER, recon_error TEXT, last_reconciled_at TEXT,
    created_on TEXT, updated_on TEXT, paper_fill_qty INTEGER,
    paper_fill_price REAL, paper_fill_at TEXT, action_type TEXT
)
"""

AUDIT_SCHEMA = """
CREATE TABLE tradefriend_order_audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT, trade_id INTEGER, symbol TEXT,
    broker TEXT, order_mode TEXT, side TEXT, qty INTEGER, resolved_id TEXT,
    exchange TEXT, product TEXT, order_type TEXT, request_payload TEXT,
    response_payload TEXT, status TEXT, error_message TEXT
)
"""


class _Finalizer:
    def finalize(self, *_args, **_kwargs):
        return {"success": True}


class _Stock:
    def get_active_symbol(self, _symbol):
        return {"trading_symbol": "TEST", "token": "1"}


class _Market:
    def __init__(self, price):
        self.price = price

    def get_ltp(self, *_args):
        return {"ltp": self.price}


class _UnknownClient:
    def is_connected(self):
        return True

    def place_order(self, _params):
        raise TimeoutError("mock submission timeout")


class _LoginForbiddenClient:
    def __init__(self):
        self.login_calls = 0

    def login(self):
        self.login_calls += 1
        raise AssertionError("PAPER execution attempted broker login")

    def place_order(self, _params):
        raise AssertionError("PAPER execution attempted broker order")


class _LiveClient:
    def is_connected(self):
        return True

    def place_order(self, _params):
        return {"data": {"orderid": "MOCK-LIVE-1"}}


class _Resolver:
    def resolve(self, _symbol):
        return {"trading_symbol": "TEST", "symbol_token": "1"}


class _History:
    def create_from_trade(self, *_args, **_kwargs):
        return None


class _Settings:
    def __init__(self):
        self.connection = sqlite3.connect(":memory:")

    def apply_order_capital_fill(self, *_args, **_kwargs):
        return True


class AdvancedPositionManagementRegressionTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.trade_db = os.path.join(self.tempdir.name, "trades.db")
        self.order_db = os.path.join(self.tempdir.name, "orders.db")
        self.audit_db = os.path.join(self.tempdir.name, "audit.db")
        self._create_db(self.trade_db, TRADE_SCHEMA)
        self._create_db(self.order_db, ORDER_SCHEMA)
        self._create_db(self.audit_db, AUDIT_SCHEMA)
        self.trades = TradeRepository(self.trade_db)
        self.orders = OrderRepository(self.order_db, self.audit_db)
        self.old_advanced = trading_config.ENABLE_ADVANCED_POSITION_MANAGEMENT
        trading_config.PAPER_TRADE = True
        trading_config.LIVE_TRADING_ENABLED = False

    def tearDown(self):
        trading_config.ENABLE_ADVANCED_POSITION_MANAGEMENT = self.old_advanced
        self.tempdir.cleanup()

    @staticmethod
    def _create_db(path, schema):
        conn = sqlite3.connect(path)
        conn.execute(schema)
        conn.commit()
        conn.close()

    def _ready_trade(self, quantity=8, suffix=None):
        suffix = quantity if suffix is None else suffix
        suffix_code = sum(ord(char) for char in str(suffix))
        result = self.trades.create_ready_trade_for_plan({
            "swing_plan_id": 900 + quantity * 100 + suffix_code % 50,
            "symbol": f"TEST{quantity}{suffix}",
            "side": "BUY",
            "entry": 320.90,
            "sl": 302.60,
            "target": 351.51,
            "qty": quantity,
            "initial_qty": quantity,
            "position_value": 320.90 * quantity,
            "planned_entry": 320.90,
        })
        return result["trade_id"]

    def _open_trade(self, quantity=8, suffix=None):
        trade_id = self._ready_trade(quantity, suffix)
        result = EntryExecutor(self.trades, self.orders).execute(
            trade_id, paper_fill_price=320.90
        )
        OrderReconciler(
            self.orders, self.trades,
                lambda _order: {"status": "complete", "filled_qty": quantity,
                            "avg_price": 320.90},
            trade_finalizer=_Finalizer(),
        ).reconcile_order(self.orders.fetch_by_id(result["order_id"]))
        return trade_id

    def test_adverse_quantity_matrix_uses_floor_and_no_zero_order(self):
        expected = {1: 0, 2: 1, 3: 1, 4: 2, 5: 2,
                    7: 3, 8: 4, 10: 5, 25: 12, 100: 50}
        trading_config.ENABLE_ADVANCED_POSITION_MANAGEMENT = True
        for quantity, reduction in expected.items():
            with self.subTest(quantity=quantity):
                trade_id = self._open_trade(quantity)
                decision = TradeMonitor(
                    self.trades, _Stock(), _Market(311.75)
                ).monitor_trade(self.trades.fetch_by_id(trade_id))
                action = decision["partial_booking"]
                if reduction == 0:
                    self.assertIsNone(action)
                else:
                    self.assertEqual(action["action"], "ADVERSE_REDUCTION")
                    self.assertEqual(action["quantity"], reduction)
                    self.assertGreater(action["quantity"], 0)

    def test_adverse_reduction_starts_at_the_half_r_threshold(self):
        trading_config.ENABLE_ADVANCED_POSITION_MANAGEMENT = True
        trade_id = self._open_trade(8)
        monitor = TradeMonitor(self.trades, _Stock(), _Market(311.76))

        before_threshold = monitor.monitor_trade(
            self.trades.fetch_by_id(trade_id)
        )
        self.assertIsNone(before_threshold["partial_booking"])

        monitor.market_data_provider = _Market(311.75)
        at_threshold = monitor.monitor_trade(
            self.trades.fetch_by_id(trade_id)
        )
        self.assertEqual(
            at_threshold["partial_booking"]["action"],
            "ADVERSE_REDUCTION",
        )
        self.assertEqual(at_threshold["partial_booking"]["quantity"], 4)

    def test_paper_entry_never_calls_angel_one_login(self):
        trade_id = self._ready_trade()
        broker = _LoginForbiddenClient()
        result = EntryExecutor(
            self.trades,
            self.orders,
            angel_client=broker,
        ).execute(trade_id, paper_fill_price=320.90)

        self.assertTrue(result["success"])
        self.assertEqual(broker.login_calls, 0)

    def test_recovery_does_not_restore_reduced_quantity(self):
        trading_config.ENABLE_ADVANCED_POSITION_MANAGEMENT = True
        trade_id = self._open_trade(8)
        monitor = TradeMonitor(self.trades, _Stock(), _Market(311.75))
        decision = monitor.monitor_trade(self.trades.fetch_by_id(trade_id))
        action = decision["partial_booking"]
        order = ExitExecutor(self.trades, self.orders).execute_partial_exit(
            trade_id, action["quantity"], action["reason"], 311.75,
            action["action"]
        )
        OrderReconciler(
            self.orders, self.trades,
            lambda _order: {"status": "complete", "filled_qty": 4,
                            "avg_price": 311.75},
            trade_finalizer=_Finalizer(),
        ).reconcile_order(self.orders.fetch_by_id(order["order_id"]))
        recovered = self.trades.fetch_by_id(trade_id)
        self.assertEqual(recovered["remaining_qty"], 4)
        self.assertEqual(recovered["qty"], 8)
        self.assertEqual(recovered["entry"], 320.90)
        orders_before_retry = self.orders.fetch_by_trade(trade_id)
        reentry = EntryExecutor(self.trades, self.orders).execute(
            trade_id, paper_fill_price=328.5525
        )
        self.assertFalse(reentry["success"])
        self.assertEqual(
            len(self.orders.fetch_by_trade(trade_id)),
            len(orders_before_retry),
        )

    def test_zero_fill_adverse_rejection_and_cancellation_retry(self):
        trading_config.ENABLE_ADVANCED_POSITION_MANAGEMENT = True
        for terminal_status in ("rejected", "cancelled"):
            with self.subTest(status=terminal_status):
                trade_id = self._open_trade(8, terminal_status)
                monitor = TradeMonitor(self.trades, _Stock(), _Market(311.75))
                action = monitor.monitor_trade(
                    self.trades.fetch_by_id(trade_id)
                )["partial_booking"]
                order = ExitExecutor(
                    self.trades, self.orders
                ).execute_partial_exit(
                    trade_id, action["quantity"], action["reason"],
                    311.75, action["action"]
                )
                reconciler = OrderReconciler(
                    self.orders, self.trades,
                    lambda _order: {"status": terminal_status,
                                    "filled_qty": 0, "avg_price": 0},
                    trade_finalizer=_Finalizer(),
                )
                reconciler.reconcile_order(
                    self.orders.fetch_by_id(order["order_id"])
                )
                retry = monitor.monitor_trade(
                    self.trades.fetch_by_id(trade_id)
                )["partial_booking"]
                self.assertEqual(retry["action"], "ADVERSE_REDUCTION")
                self.assertEqual(retry["quantity"], 4)
                self.assertEqual(
                    self.trades.fetch_by_id(trade_id)["remaining_qty"], 8
                )

    def test_zero_fill_profit_rejection_and_cancellation_retry(self):
        trading_config.ENABLE_ADVANCED_POSITION_MANAGEMENT = True
        for terminal_status in ("rejected", "cancelled"):
            with self.subTest(status=terminal_status):
                trade_id = self._open_trade(8, terminal_status)
                monitor = TradeMonitor(self.trades, _Stock(), _Market(336.205))
                action = monitor.monitor_trade(
                    self.trades.fetch_by_id(trade_id)
                )["partial_booking"]
                self.assertEqual(action["action"], "PROFIT_BOOKING")
                order = ExitExecutor(
                    self.trades, self.orders
                ).execute_partial_exit(
                    trade_id, action["quantity"], action["reason"],
                    336.205, action["action"]
                )
                reconciler = OrderReconciler(
                    self.orders, self.trades,
                    lambda _order: {"status": terminal_status,
                                    "filled_qty": 0, "avg_price": 0},
                    trade_finalizer=_Finalizer(),
                )
                reconciler.reconcile_order(
                    self.orders.fetch_by_id(order["order_id"])
                )
                retry = monitor.monitor_trade(
                    self.trades.fetch_by_id(trade_id)
                )["partial_booking"]
                self.assertEqual(retry["action"], "PROFIT_BOOKING")
                self.assertEqual(retry["quantity"], 4)

    def test_partial_cumulative_duplicate_adverse_fill_is_idempotent(self):
        trading_config.ENABLE_ADVANCED_POSITION_MANAGEMENT = True
        trade_id = self._open_trade(8)
        monitor = TradeMonitor(self.trades, _Stock(), _Market(311.75))
        action = monitor.monitor_trade(
            self.trades.fetch_by_id(trade_id)
        )["partial_booking"]
        order = ExitExecutor(self.trades, self.orders).execute_partial_exit(
            trade_id, action["quantity"], action["reason"], 311.75,
            action["action"]
        )
        response = {"status": "partially filled", "filled_qty": 2,
                    "avg_price": 311.75}
        reconciler = OrderReconciler(
            self.orders, self.trades, lambda _order: response,
            trade_finalizer=_Finalizer(),
        )
        reconciler.reconcile_order(self.orders.fetch_by_id(order["order_id"]))
        self.assertEqual(self.trades.fetch_by_id(trade_id)["remaining_qty"], 6)
        response.update(status="complete", filled_qty=4)
        reconciler.reconcile_order(self.orders.fetch_by_id(order["order_id"]))
        after = self.trades.fetch_by_id(trade_id)
        self.assertEqual(after["remaining_qty"], 4)
        self.assertEqual(after["partial_booked_qty"], 0)
        reconciler.reconcile_order(self.orders.fetch_by_id(order["order_id"]))
        duplicate = self.trades.fetch_by_id(trade_id)
        self.assertEqual(duplicate["remaining_qty"], 4)
        self.assertEqual(duplicate["realized_pnl"], after["realized_pnl"])

    def test_partial_cumulative_duplicate_profit_fill_is_idempotent(self):
        trading_config.ENABLE_ADVANCED_POSITION_MANAGEMENT = True
        trade_id = self._open_trade(8)
        monitor = TradeMonitor(self.trades, _Stock(), _Market(336.205))
        action = monitor.monitor_trade(
            self.trades.fetch_by_id(trade_id)
        )["partial_booking"]
        order = ExitExecutor(self.trades, self.orders).execute_partial_exit(
            trade_id, action["quantity"], action["reason"], 336.205,
            action["action"]
        )
        response = {"status": "partially filled", "filled_qty": 1,
                    "avg_price": 336.205}
        reconciler = OrderReconciler(
            self.orders, self.trades, lambda _order: response,
            trade_finalizer=_Finalizer(),
        )
        reconciler.reconcile_order(self.orders.fetch_by_id(order["order_id"]))
        response.update(status="complete", filled_qty=4)
        reconciler.reconcile_order(self.orders.fetch_by_id(order["order_id"]))
        after = self.trades.fetch_by_id(trade_id)
        self.assertEqual(after["remaining_qty"], 4)
        self.assertEqual(after["partial_booked_qty"], 4)
        reconciler.reconcile_order(self.orders.fetch_by_id(order["order_id"]))
        self.assertEqual(self.trades.fetch_by_id(trade_id)["remaining_qty"], 4)

    def test_restart_preserves_pending_adverse_state_and_order(self):
        trading_config.ENABLE_ADVANCED_POSITION_MANAGEMENT = True
        trade_id = self._open_trade(8)
        action = TradeMonitor(self.trades, _Stock(), _Market(311.75)).monitor_trade(
            self.trades.fetch_by_id(trade_id))["partial_booking"]
        order = ExitExecutor(self.trades, self.orders).execute_partial_exit(
            trade_id, action["quantity"], action["reason"], 311.75,
            action["action"]
        )
        self.trades.attach_adverse_reduction_order(trade_id, order["order_id"])
        restarted_trades = TradeRepository(self.trade_db)
        restarted_orders = OrderRepository(self.order_db, self.audit_db)
        state = restarted_trades.fetch_adverse_reduction(trade_id)
        self.assertEqual(state["status"], "PENDING")
        self.assertEqual(state["order_id"], order["order_id"])
        self.assertEqual(len(restarted_orders.fetch_pending_paper_reconciliation()), 1)

    def test_restart_preserves_pending_profit_state_and_order(self):
        trading_config.ENABLE_ADVANCED_POSITION_MANAGEMENT = True
        trade_id = self._open_trade(8)
        action = TradeMonitor(self.trades, _Stock(), _Market(336.205)).monitor_trade(
            self.trades.fetch_by_id(trade_id))["partial_booking"]
        order = ExitExecutor(self.trades, self.orders).execute_partial_exit(
            trade_id, action["quantity"], action["reason"], 336.205,
            action["action"]
        )
        self.trades.attach_profit_milestone_order(
            trade_id, 50, order["order_id"], action["quantity"]
        )
        restarted_trades = TradeRepository(self.trade_db)
        restarted_orders = OrderRepository(self.order_db, self.audit_db)
        connection = restarted_trades._connect()
        row = connection.execute(
            "SELECT status, order_id FROM tradefriend_profit_milestones WHERE trade_id=?",
            (trade_id,),
        ).fetchone()
        connection.close()
        self.assertEqual(row[0], "PENDING")
        self.assertEqual(row[1], order["order_id"])
        self.assertEqual(len(restarted_orders.fetch_pending_paper_reconciliation()), 1)

    def test_tighter_sl_is_not_weakened_and_stop_has_priority(self):
        trade_id = self._open_trade(8)
        self.trades.update_sl(trade_id, 340.00, 340.00)
        trade = self.trades.fetch_by_id(trade_id)
        result = TrailingStopManager(self.trades).update_trailing_stop(trade, 336.205)
        self.assertEqual(result["status"], "UNCHANGED")
        self.assertEqual(round(self.trades.fetch_by_id(trade_id)["trailing_sl"], 2), 340.00)
        stop = TradeMonitor(self.trades, _Stock(), _Market(339.00), TrailingStopManager(self.trades)).monitor_trade(
            self.trades.fetch_by_id(trade_id)
        )
        self.assertIn(stop["exit_signal"], {"INITIAL_SL_HIT", "BREAKEVEN_SL_HIT", "PROFIT_LOCK_SL_HIT", "TRAILING_SL_HIT", "STOP_LOSS"})
        self.assertIsNone(stop["partial_booking"])

    def test_submission_unknown_persists_and_blocks_duplicate_submission(self):
        trade_id = self._open_trade(8)
        old_paper = trading_config.PAPER_TRADE
        old_live = trading_config.LIVE_TRADING_ENABLED
        trading_config.PAPER_TRADE = False
        trading_config.LIVE_TRADING_ENABLED = True
        try:
            from core.exit_executor import ExitExecutor
            executor = ExitExecutor(
                self.trades, self.orders, _UnknownClient(), _Resolver()
            )
            with self.assertRaises(RuntimeError):
                executor.execute_partial_exit(
                    trade_id, 4, "ADVERSE_REDUCTION", action_type="ADVERSE_REDUCTION"
                )
            pending = self.orders.fetch_by_trade(trade_id)
            self.assertEqual(len(pending), 2)
            self.assertEqual(pending[-1]["status"], "SUBMISSION_UNKNOWN")
            with self.assertRaises(RuntimeError):
                executor.execute_partial_exit(
                    trade_id, 4, "ADVERSE_REDUCTION", action_type="ADVERSE_REDUCTION"
                )
            self.assertEqual(len(self.orders.fetch_by_trade(trade_id)), 2)
        finally:
            trading_config.PAPER_TRADE = old_paper
            trading_config.LIVE_TRADING_ENABLED = old_live

    def test_mocked_live_action_classification_and_audit_metadata(self):
        trade_id = self._open_trade(8)
        old_paper = trading_config.PAPER_TRADE
        old_live = trading_config.LIVE_TRADING_ENABLED
        trading_config.PAPER_TRADE = False
        trading_config.LIVE_TRADING_ENABLED = True
        try:
            executor = ExitExecutor(
                self.trades, self.orders, _LiveClient(), _Resolver()
            )
            result = executor.execute_partial_exit(
                trade_id, 4, "PROFIT_BOOKING_50", action_type="PROFIT_BOOKING"
            )
            order = self.orders.fetch_by_id(result["order_id"])
            self.assertEqual(order["action_type"], "PROFIT_BOOKING")
            audit = self.orders.fetch_audit_by_trade(trade_id)
            self.assertTrue(any("PROFIT_BOOKING" in row["request_payload"]
                                for row in audit))
        finally:
            trading_config.PAPER_TRADE = old_paper
            trading_config.LIVE_TRADING_ENABLED = old_live

    def test_scheduler_drives_paper_adverse_submission_and_reconciliation(self):
        trading_config.ENABLE_ADVANCED_POSITION_MANAGEMENT = True
        trade_id = self._open_trade(8)
        deps = {
            "stock_repo": _Stock(),
            "trade_repo": self.trades,
            "order_repo": self.orders,
            "settings_repo": _Settings(),
            "trade_history_repo": _History(),
            "market_data_provider": _Market(311.75),
        }
        with patch("core.trade_scheduler.current_market_time") as now, \
             patch("core.trade_scheduler.is_market_open", return_value=True):
            now.return_value = __import__("datetime").datetime(2027, 1, 1, 10, 0)
            result = TradeScheduler._run_paper_trade_monitoring(deps)
        self.assertEqual(result["status"], "COMPLETED")
        trade = self.trades.fetch_by_id(trade_id)
        self.assertEqual(trade["remaining_qty"], 4)
        orders = self.orders.fetch_by_trade(trade_id)
        self.assertEqual(orders[-1]["action_type"], "ADVERSE_REDUCTION")

    def test_scheduler_and_broker_modules_import_without_network(self):
        import core.trade_scheduler as scheduler_module
        import providers.angel_client as broker_module

        class BlockedSocket:
            def __init__(self, *args, **kwargs):
                raise AssertionError("network attempted during import")

        with patch("socket.socket", BlockedSocket):
            importlib.reload(broker_module)
            importlib.reload(scheduler_module)
        self.assertTrue(hasattr(scheduler_module, "TradeScheduler"))
        self.assertTrue(hasattr(broker_module, "AngelOneClient"))

    def test_multiple_same_symbol_trades_are_isolated_by_trade_id(self):
        first = self._open_trade(8, "A")
        second = self._open_trade(5, "B")
        self.assertNotEqual(first, second)
        self.assertEqual(self.trades.fetch_by_id(first)["swing_plan_id"], 1715)
        self.assertEqual(self.trades.fetch_by_id(second)["swing_plan_id"], 1416)
        self.assertEqual(self.trades.fetch_by_id(first)["remaining_qty"], 8)
        self.assertEqual(self.trades.fetch_by_id(second)["remaining_qty"], 5)

    def test_live_disabled_and_advanced_off_blocks_adverse_claim(self):
        trade_id = self._ready_trade()
        self.assertFalse(trading_config.LIVE_TRADING_ENABLED)
        trading_config.ENABLE_ADVANCED_POSITION_MANAGEMENT = False
        self.assertIsNone(
            self.trades.claim_adverse_reduction(
                self.trades.fetch_by_id(trade_id), 311.75
            )
        )

    def test_real_entry_executor_and_reconciler_create_open_trade(self):
        trade_id = self._ready_trade()
        result = EntryExecutor(self.trades, self.orders).execute(
            trade_id, paper_fill_price=320.90
        )
        self.assertTrue(result["success"])
        order = self.orders.fetch_by_id(result["order_id"])
        reconciler = OrderReconciler(
            self.orders,
            self.trades,
            lambda _order: {
                "status": "complete",
                "filled_qty": 8,
                "avg_price": 320.90,
            },
            trade_finalizer=_Finalizer(),
        )
        reconciler.reconcile_order(order)
        trade = self.trades.fetch_by_id(trade_id)
        self.assertEqual(trade["status"], "OPEN")
        self.assertEqual(trade["qty"], 8)
        self.assertEqual(trade["remaining_qty"], 8)
        self.assertEqual(trade["entry"], 320.90)

    def test_partial_exit_persists_distinct_action_and_audit(self):
        trade_id = self._ready_trade()
        entry_result = EntryExecutor(self.trades, self.orders).execute(
            trade_id, paper_fill_price=320.90
        )
        entry_order = self.orders.fetch_by_id(entry_result["order_id"])
        OrderReconciler(
            self.orders,
            self.trades,
            lambda _order: {"status": "complete", "filled_qty": 8,
                            "avg_price": 320.90},
            trade_finalizer=_Finalizer(),
        ).reconcile_order(entry_order)

        result = ExitExecutor(self.trades, self.orders).execute_partial_exit(
            trade_id, 4, reason="ADVERSE_REDUCTION",
            paper_fill_price=311.75, action_type="ADVERSE_REDUCTION"
        )
        self.assertTrue(result["success"])
        order = self.orders.fetch_by_id(result["order_id"])
        self.assertEqual(order["action_type"], "ADVERSE_REDUCTION")
        audit = self.orders.fetch_audit_by_trade(trade_id)
        exit_audits = [row for row in audit if row["qty"] == 4]
        self.assertEqual(len(exit_audits), 1)
        self.assertIn("ADVERSE_REDUCTION", exit_audits[0]["request_payload"])

    def test_adverse_fill_then_monitor_recovery_and_entry_sl_milestone(self):
        trading_config.ENABLE_ADVANCED_POSITION_MANAGEMENT = True
        trade_id = self._open_trade()
        repo = self.trades
        monitor = TradeMonitor(repo, _Stock(), _Market(311.75),
                               TrailingStopManager(repo))
        decision = monitor.monitor_trade(repo.fetch_by_id(trade_id))
        self.assertEqual(decision["partial_booking"]["action"],
                         "ADVERSE_REDUCTION")
        action = decision["partial_booking"]
        order_result = ExitExecutor(repo, self.orders).execute_partial_exit(
            trade_id, action["quantity"], action["reason"], 311.75,
            action["action"]
        )
        reconciler = OrderReconciler(
            self.orders, repo,
            lambda _order: {"status": "complete", "filled_qty": 4,
                            "avg_price": 311.75},
            trade_finalizer=_Finalizer(),
        )
        reconciler.reconcile_order(self.orders.fetch_by_id(
            order_result["order_id"]
        ))
        reduced = repo.fetch_by_id(trade_id)
        self.assertEqual(reduced["remaining_qty"], 4)
        self.assertEqual(reduced["partial_booked_qty"], 0)

        recovery = TradeMonitor(
            repo, _Stock(), _Market(328.5525), TrailingStopManager(repo)
        ).monitor_trade(repo.fetch_by_id(trade_id))
        self.assertEqual(round(recovery["stop_loss"], 2), 320.90)
        self.assertIsNone(recovery["partial_booking"])
        persisted = repo.fetch_by_id(trade_id)
        self.assertEqual(round(persisted["trailing_sl"], 2), 320.90)
        stop_progression = [float(persisted["trailing_sl"])]

        profit = TradeMonitor(
            repo, _Stock(), _Market(336.205), TrailingStopManager(repo)
        ).monitor_trade(repo.fetch_by_id(trade_id))
        self.assertEqual(profit["partial_booking"]["action"],
                         "PROFIT_BOOKING")
        self.assertEqual(profit["partial_booking"]["quantity"], 2)
        profit_order = ExitExecutor(repo, self.orders).execute_partial_exit(
            trade_id, 2, profit["partial_booking"]["reason"], 336.205,
            profit["partial_booking"]["action"]
        )
        profit_rec = OrderReconciler(
            self.orders, repo,
            lambda _order: {"status": "complete", "filled_qty": 2,
                            "avg_price": 336.205},
            trade_finalizer=_Finalizer(),
        )
        profit_rec.reconcile_order(self.orders.fetch_by_id(
            profit_order["order_id"]
        ))
        booked = repo.fetch_by_id(trade_id)
        self.assertEqual(booked["remaining_qty"], 2)
        self.assertEqual(booked["partial_booked_qty"], 2)
        stop_progression.append(float(booked["trailing_sl"]))

        at_75 = TradeMonitor(
            repo, _Stock(), _Market(343.8575), TrailingStopManager(repo)
        ).monitor_trade(repo.fetch_by_id(trade_id))
        self.assertEqual(round(at_75["stop_loss"], 2), 336.20)
        self.assertIsNone(at_75["partial_booking"])
        stop_progression.append(float(at_75["stop_loss"]))
        self.assertEqual(stop_progression, sorted(stop_progression))

        at_target = TradeMonitor(
            repo, _Stock(), _Market(351.51), TrailingStopManager(repo)
        ).monitor_trade(repo.fetch_by_id(trade_id))
        self.assertEqual(at_target["exit_signal"], "TARGET_HIT_FULL")
        final_order = ExitExecutor(repo, self.orders).execute_full_exit(
            trade_id, at_target["exit_signal"], 351.51
        )
        final_rec = OrderReconciler(
            self.orders, repo,
            lambda _order: {"status": "complete", "filled_qty": 2,
                            "avg_price": 351.51},
            trade_finalizer=_Finalizer(),
        )
        final_rec.reconcile_order(self.orders.fetch_by_id(
            final_order["order_id"]
        ))
        closed = repo.fetch_by_id(trade_id)
        self.assertEqual(closed["remaining_qty"], 0)
        self.assertEqual(closed["status"], "EXITED")
        self.assertEqual(closed["partial_booked_qty"], 2)
        adverse_fill = self.orders.fetch_by_id(
            order_result["order_id"]
        )["filled_qty"]
        profit_fill = self.orders.fetch_by_id(
            profit_order["order_id"]
        )["filled_qty"]
        final_fill = self.orders.fetch_by_id(
            final_order["order_id"]
        )["filled_qty"]
        self.assertEqual(adverse_fill, 4)
        self.assertEqual(profit_fill, 2)
        self.assertEqual(final_fill, 2)
        self.assertEqual(
            closed["initial_qty"],
            closed["remaining_qty"] + adverse_fill + profit_fill + final_fill,
        )
        self.assertEqual(closed["partial_booked_qty"], profit_fill)


if __name__ == "__main__":
    unittest.main()
