
from pathlib import Path
import json
import sqlite3
from datetime import datetime
from zoneinfo import ZoneInfo
from typing import Any

from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

import config.trading_config as trading_config

from web.scheduler_control import scheduler_controller
from web.scan_control import scan_controller
from web.monitor_control import monitor_controller
from web.trading_config_routes import router as trading_config_router

# Configure application logging before importing application modules.
from utils.logger import configure_logging, get_logger

configure_logging()

from repositories.watchlist_repository import WatchlistRepository
from repositories.swing_plan_repository import SwingPlanRepository
from repositories.trade_repository import TradeRepository
from repositories.order_repository import OrderRepository
from repositories.settings_repository import SettingsRepository
from repositories.trade_history_repository import TradeHistoryRepository
from repositories.stock_repository import StockRepository
from repositories.active_trade_repository import ActiveTradeRepository

from providers.nse_quote_provider import NSEQuoteProvider

from core.entry_executor import EntryExecutor
from core.trade_finalizer import TradeFinalizer
from core.order_reconciler import OrderReconciler
from core.watchlist_entry_service import WatchlistEntryService
from core.watchlist_cleanup_service import WatchlistCleanupService


# ---------------------------------------------------------
# APPLICATION CONFIGURATION
# ---------------------------------------------------------

BASE_DIR = Path(__file__).resolve().parents[1]
DB_DIR = BASE_DIR / "dbdata"
CONFIG_DIR = BASE_DIR / "config"
TEMPLATE_DIR = BASE_DIR / "web" / "templates"

logger = get_logger(__name__)

logger.info(
    "WEB APPLICATION | Logging initialized successfully."
)

app = FastAPI(
    title="TradeMadeEasy Web",
    description="Local-first PAPER trading workflow. LIVE execution is disabled.",
)

app.include_router(trading_config_router)

app.mount(
    "/static",
    StaticFiles(directory=str(BASE_DIR / "web" / "static")),
    name="static",
)

templates = Jinja2Templates(directory=str(TEMPLATE_DIR))

# Web UI must not start trading execution during page loading.
TRADING_EXECUTION_ENABLED = False
ENGINE_STARTED = False


# ---------------------------------------------------------
# NAVIGATION
# ---------------------------------------------------------

NAV_GROUPS = [
    {
        "kind": "primary",
        "keys": [
            "dashboard",
            "scanner",
            "watchlist-entry",
            "trade-monitor",
            "active-trades",
            "trade-history",
            "order-history",
            "daily-activity",
        ],
        "items": [
            {
                "key": "dashboard",
                "label": "Dashboard",
                "url": "/dashboard",
                "icon": "▦",
            },
            {
                "key": "operation",
                "label": "Operation",
                "icon": "◷",
                "keys": [
                    "scanner",
                    "watchlist-entry",
                    "trade-monitor",
                    "active-trades",
                ],
                "items": [
                    {
                        "key": "scanner",
                        "label": "Scanner",
                        "url": "/scanner",
                        "icon": "◉",
                    },
                    {
                        "key": "watchlist-entry",
                        "label": "Watchlist & Entry Evaluation",
                        "url": "/watchlist-entry",
                        "icon": "☷",
                    },
                    {
                        "key": "trade-monitor",
                        "label": "Trade Monitor",
                        "url": "/trade-monitor",
                        "icon": "◷",
                    },
                    {
                        "key": "active-trades",
                        "label": "Active Trades",
                        "url": "/active-trades",
                        "icon": "▣",
                    },
                ],
            },
            {
                "key": "trade-history",
                "label": "Trade History",
                "url": "/trade-history",
                "icon": "↶",
            },
            {
                "key": "order-history",
                "label": "Order History",
                "url": "/order-history",
                "icon": "☰",
            },
            {
                "key": "daily-activity",
                "label": "Daily Activity",
                "url": "/daily-activity",
                "icon": "▤",
            },
        ],
    },
    {
        "kind": "primary",
        "label": "CONFIGURATION",
        "keys": [
            "stock-master",
            "settings",
            "broker-config",
            "system-status",
            "trading",
        ],
        "items": [
            {
                "key": "stock-master",
                "label": "Stock Master",
                "url": "/stock-master",
                "icon": "▤",
            },
            {
                "key": "settings",
                "label": "General Settings",
                "url": "/settings",
                "icon": "⚙",
            },
            {
                "key": "broker-config",
                "label": "Angel One Config",
                "url": "/broker-config",
                "icon": "◇",
            },
            {
                "key": "system-status",
                "label": "System Status",
                "url": "/system-status",
                "icon": "●",
            },
            {
                "key": "trading",
                "label": "Trading Configuration",
                "url": "/settings/trading",
                "icon": "⚙",
            },
        ],
    },
]


# ---------------------------------------------------------
# READ-ONLY DATABASE ACCESS
# ---------------------------------------------------------

def db_rows(
    database: str,
    query: str,
    params: tuple = (),
) -> list[dict]:
    path = DB_DIR / database

    if not path.exists():
        raise FileNotFoundError(
            f"Required database is unavailable: {path}"
        )

    try:
        uri = path.resolve().as_uri() + "?mode=ro"

        with sqlite3.connect(uri, uri=True, timeout=5) as connection:
            connection.row_factory = sqlite3.Row

            return [
                dict(row)
                for row in connection.execute(query, params).fetchall()
            ]

    except sqlite3.Error as exc:
        logger.exception(
            "WEB DATABASE | Read failed | Database=%s",
            database,
        )
        raise RuntimeError(
            f"Could not read required database: {database}"
        ) from exc


def db_one(
    database: str,
    query: str,
    params: tuple = (),
) -> dict:
    rows = db_rows(database, query, params)
    return rows[0] if rows else {}


# ---------------------------------------------------------
# REPOSITORY READ HELPERS
# ---------------------------------------------------------

def fetch_watchlist_by_status(statuses: set[str]) -> list[dict]:
    repository = WatchlistRepository()

    try:
        records = repository.fetch_all()

        return [
            item
            for item in records
            if str(item.get("status") or "").strip().upper() in statuses
        ]
    finally:
        close_method = getattr(repository, "close", None)
        if callable(close_method):
            close_method()


def fetch_active_trade_rows() -> list[dict]:
    """
    Read existing OPEN/PARTIAL positions.

    This method does not initiate monitoring, entry evaluation,
    order placement or trade finalization.
    """
    repository = ActiveTradeRepository()

    try:
        rows = repository.fetch_active_trades()

        return [
            row
            for row in rows
            if str(row.get("status") or "").strip().upper()
            in {"OPEN", "PARTIAL"}
        ]
    finally:
        close_method = getattr(repository, "close", None)
        if callable(close_method):
            close_method()


def enrich_active_trade_rows(rows: list[dict]) -> list[dict]:
    """
    Add display-only NSE LTP and P&L.

    This function does not call TradeMonitor, update trailing stops,
    create orders, or modify trade records.
    """
    if not rows:
        return rows

    stock_repo = StockRepository()
    quote_provider = NSEQuoteProvider()

    try:
        for row in rows:
            row["ltp"] = None
            row["unrealized_pnl"] = None
            row["realized_pnl"] = float(
                row.get("realized_pnl") or 0
            )
            row["total_pnl"] = None
            row["quote_time"] = None
            row["quote_error"] = None

            try:
                stock = stock_repo.get_active_symbol(
                    str(row.get("symbol") or "").strip()
                )

                if not stock:
                    raise ValueError("Active Stock Master symbol not found.")

                market_data = quote_provider.get_ltp(
                    "NSE",
                    stock.get("trading_symbol") or stock["symbol"],
                    stock["token"],
                )

                ltp = float(market_data["ltp"])
                entry = float(row["entry"])
                remaining_qty = int(row.get("remaining_qty") or 0)
                side = str(row.get("side") or "").upper()

                if side == "BUY":
                    unrealized = (ltp - entry) * remaining_qty
                elif side == "SELL":
                    unrealized = (entry - ltp) * remaining_qty
                else:
                    raise ValueError(
                        f"Unsupported trade side: {side}"
                    )

                row["ltp"] = round(ltp, 2)
                row["unrealized_pnl"] = round(unrealized, 2)
                row["total_pnl"] = round(
                    row["realized_pnl"] + row["unrealized_pnl"],
                    2,
                )
                row["quote_time"] = market_data.get("retrieved_at")

            except Exception as exc:
                logger.warning(
                    "Active Trades quote unavailable for %s: %s",
                    row.get("symbol"),
                    exc,
                )
                row["quote_error"] = str(exc)

        return rows

    finally:
        stock_repo.close()


# ---------------------------------------------------------
# COMMON HELPERS
# ---------------------------------------------------------

def load_json_config(filename: str) -> dict:
    path = CONFIG_DIR / filename

    if not path.exists():
        return {}

    try:
        with path.open("r", encoding="utf-8") as file:
            data = json.load(file)

        return data if isinstance(data, dict) else {}

    except (OSError, json.JSONDecodeError):
        logger.exception(
            "WEB CONFIG | Could not load %s",
            filename,
        )
        return {}


def secret_status(value) -> str:
    return "Configured (hidden)" if value else "Not configured"


def money(value: Any) -> str:
    try:
        return f"\u20b9{float(value or 0):,.2f}"
    except (TypeError, ValueError):
        return "\u20b90.00"


def render(
    request: Request,
    template: str,
    key: str,
    title: str,
    description: str,
    **data,
):
    context = {
        "request": request,
        "nav_groups": NAV_GROUPS,
        "active": key,
        "title": title,
        "description": description,
        **data,
    }

    return templates.TemplateResponse(
        request=request,
        name=template,
        context=context,
    )


# ---------------------------------------------------------
# HOME
# ---------------------------------------------------------

@app.get("/", response_class=HTMLResponse)
async def home(request: Request):
    settings = db_one(
        "tradefriend_settings.db",
        """
        SELECT *
        FROM tradefriend_settings
        ORDER BY id DESC
        LIMIT 1
        """,
    )

    stocks = db_rows(
        "tradefriend_stocmaster.db",
        """
        SELECT symbol, symbol_name, is_active, last_ltp_check
        FROM tradefriend_stocmaster
        ORDER BY symbol
        LIMIT 20
        """,
    )

    stock_count = db_one(
        "tradefriend_stocmaster.db",
        """
        SELECT COUNT(*) AS total
        FROM tradefriend_stocmaster
        WHERE is_active = 1
        """,
    )

    return render(
        request,
        "home.html",
        "home",
        "Home",
        "TradeMadeEasy overview",
        settings=settings,
        stocks=stocks,
        stock_count=stock_count.get("total", 0),
    )


# ---------------------------------------------------------
# DASHBOARD
# ---------------------------------------------------------

@app.get("/dashboard", response_class=HTMLResponse)
async def dashboard(request: Request):
    settings = db_one(
        "tradefriend_settings.db",
        """
        SELECT *
        FROM tradefriend_settings
        ORDER BY id DESC
        LIMIT 1
        """,
    )

    trade_status_rows = db_rows(
        "tradefriend_trades.db",
        """
        SELECT UPPER(status) AS status, COUNT(*) AS total
        FROM tradefriend_trades
        WHERE UPPER(status) IN ('READY', 'OPEN', 'PARTIAL')
        GROUP BY UPPER(status)
        """,
    )

    trade_counts = {
        "READY": 0,
        "OPEN": 0,
        "PARTIAL": 0,
    }

    trade_counts.update({
        row["status"]: row["total"]
        for row in trade_status_rows
        if row.get("status") in trade_counts
    })

    watchlist = fetch_watchlist_by_status({"WATCH", "APPROVED"})

    used_capital = (
        float(settings.get("max_swing_capital") or 0)
        - float(settings.get("available_swing_capital") or 0)
    )

    return render(
        request,
        "dashboard.html",
        "dashboard",
        "Dashboard",
        "System and workflow overview",
        settings=settings,
        watchlist_count=len(watchlist),
        trade_counts=trade_counts,
        used_capital=used_capital,
        scheduler_state=scheduler_controller.status().get(
            "state",
            "UNKNOWN",
        ),
        money=money,
    )


# ---------------------------------------------------------
# SCANNER
# ---------------------------------------------------------

@app.get("/scanner", response_class=HTMLResponse)
async def scanner_page(request: Request):
    return render(
        request,
        "scanner.html",
        "scanner",
        "Scanner",
        "Review WATCH candidates and the latest DecisionRunner results",
        scan=scan_controller.status(),
    )


# ---------------------------------------------------------
# WATCHLIST & ENTRY EVALUATION
# ---------------------------------------------------------

@app.get("/watchlist-entry", response_class=HTMLResponse)
async def watchlist_entry_page(request: Request):
    # Only approved records belong on the entry evaluation page.
    watchlist = fetch_watchlist_by_status({"APPROVED"})

    return render(
        request,
        "watchlist_entry.html",
        "watchlist-entry",
        "Watchlist & Entry Evaluation",
        "Review approved records and manually evaluate PAPER entry eligibility",
        watchlist=watchlist,
    )


# ---------------------------------------------------------
# TRADE MONITOR
# ---------------------------------------------------------

@app.get("/trade-monitor", response_class=HTMLResponse)
async def trade_monitor_page(request: Request):
    active_trades = db_rows(
        "tradefriend_trades.db",
        """
        SELECT id, symbol, side, entry, remaining_qty, status
        FROM tradefriend_trades
        WHERE UPPER(status) IN ('OPEN', 'PARTIAL')
        ORDER BY id DESC
        """,
    )

    ready_trades = db_rows(
        "tradefriend_trades.db",
        """
        SELECT id, symbol, side,
               COALESCE(planned_entry, entry) AS planned_entry,
               status
        FROM tradefriend_trades
        WHERE UPPER(status) = 'READY'
        ORDER BY id DESC
        """,
    )

    return render(
        request,
        "trade_monitor.html",
        "trade-monitor",
        "Trade Monitor",
        "Independent PAPER monitoring for READY entries and open positions",
        active_trades=active_trades,
        ready_trades=ready_trades,
        monitor_status=monitor_controller.status(),
    )


@app.get("/api/trade-monitor/status")
async def trade_monitor_status():
    return monitor_controller.status()


@app.post("/api/trade-monitor/start")
async def trade_monitor_start():
    return monitor_controller.start()


@app.post("/api/trade-monitor/stop")
async def trade_monitor_stop():
    return monitor_controller.stop()


# ---------------------------------------------------------
# ACTIVE TRADES
# ---------------------------------------------------------


@app.get("/active-trades", response_class=HTMLResponse)
async def active_trades(request: Request):
    """
    Display persisted OPEN and PARTIAL trades.

    This route is read-only:
    - Fetches active trades through ActiveTradeRepository.
    - Fetches NSE quotes for display-only P&L.
    - Reads capital settings through SettingsRepository.
    - Does not initiate entries, exits, monitoring cycles
      or modify persisted trade records.
    """

    # -----------------------------------------------------
    # 1. FETCH ACTIVE TRADES
    # -----------------------------------------------------

    rows = fetch_active_trade_rows()

    # -----------------------------------------------------
    # 2. ENRICH TRADES WITH NSE QUOTES AND P&L
    # -----------------------------------------------------

    rows = enrich_active_trade_rows(rows)

    # -----------------------------------------------------
    # 3. FETCH CAPITAL SETTINGS THROUGH REPOSITORY
    # -----------------------------------------------------

    settings_repo = SettingsRepository()

    try:
        settings = settings_repo.get_settings() or {}
    finally:
        settings_repo.close()

    max_swing_capital = float(
        settings.get("max_swing_capital") or 0
    )

    available_capital = float(
        settings.get("available_swing_capital") or 0
    )

    used_capital = round(
        max_swing_capital - available_capital,
        2,
    )

    # -----------------------------------------------------
    # 4. POSITION COUNTS
    # -----------------------------------------------------

    open_count = sum(
        str(row.get("status") or "").strip().upper() == "OPEN"
        for row in rows
    )

    partial_count = sum(
        str(row.get("status") or "").strip().upper() == "PARTIAL"
        for row in rows
    )

    # -----------------------------------------------------
    # 5. CONSOLIDATED REALISED P&L
    # -----------------------------------------------------

    total_realized_pnl = round(
        sum(
            float(row.get("realized_pnl") or 0)
            for row in rows
        ),
        2,
    )

    # -----------------------------------------------------
    # 6. CONSOLIDATED UNREALISED P&L
    # -----------------------------------------------------

    quoted_rows = [
        row
        for row in rows
        if row.get("unrealized_pnl") is not None
    ]

    unavailable_quotes = len(rows) - len(quoted_rows)

    total_unrealized_pnl = round(
        sum(
            float(row["unrealized_pnl"])
            for row in quoted_rows
        ),
        2,
    )

    # -----------------------------------------------------
    # 7. CONSOLIDATED NET P&L
    # -----------------------------------------------------

    # Do not display an incomplete consolidated value
    # when any active position has an unavailable quote.

    total_net_pnl = (
        round(
            total_realized_pnl + total_unrealized_pnl,
            2,
        )
        if unavailable_quotes == 0
        else None
    )

    # -----------------------------------------------------
    # 8. RUNNING TRADES TABLE COLUMNS
    # -----------------------------------------------------

    columns = [
        "id",
        "symbol",
        "side",
        "entry",
        "ltp",
        "qty",
        "remaining_qty",
        "sl",
        "trailing_sl",
        "target",
        "unrealized_pnl",
        "realized_pnl",
        "total_pnl",
        "status",
        "created_on",
    ]

    # -----------------------------------------------------
    # 9. MONITORING STATUS
    # -----------------------------------------------------

    monitor = monitor_controller.status()

    monitor_status = (
        monitor.get("state", "UNKNOWN")
        if isinstance(monitor, dict)
        else "UNKNOWN"
    )

    # -----------------------------------------------------
    # 10. RENDER ACTIVE TRADES PAGE
    # -----------------------------------------------------

    return render(
        request,
        "active_trades.html",
        "active-trades",
        "Active Trades",
        "Currently open and partially exited positions",
        rows=rows,
        columns=columns,
        open_count=open_count,
        partial_count=partial_count,
        monitor_status=monitor_status,
        available_capital=available_capital,
        used_capital=used_capital,
        total_realized_pnl=total_realized_pnl,
        total_unrealized_pnl=total_unrealized_pnl,
        total_net_pnl=total_net_pnl,
        unavailable_quotes=unavailable_quotes,
        money=money,
    )

# ---------------------------------------------------------
# TRADE HISTORY
# ---------------------------------------------------------


@app.get("/trade-history", response_class=HTMLResponse)
async def trade_history(request: Request):
    rows = db_rows(
        "tradefriend_trade_history.db",
        """
        SELECT id, symbol, entry, exit_price, qty, initial_qty,
               exit_reason, status, entry_day, created_on, closed_on,
               realized_pnl
        FROM tradefriend_trade_history
        ORDER BY id DESC
        LIMIT 500
        """,
    )

    for row in rows:
        row["pnl"] = (
            round(float(row.get("realized_pnl") or 0), 2)
            if row.get("realized_pnl") is not None else ""
        )

    return render(
        request,
        "data_table.html",
        "trade-history",
        "Trade History",
        "Historical trade records",
        columns=[
            "id",
            "symbol",
            "entry",
            "exit_price",
            "qty",
            "initial_qty",
            "pnl",
            "exit_reason",
            "status",
            "entry_day",
            "created_on",
            "closed_on",
        ],
        rows=rows,
        empty="No trade history records found.",
    )


# ---------------------------------------------------------
# ORDER HISTORY
# ---------------------------------------------------------


@app.get("/order-history", response_class=HTMLResponse)
async def order_history(request: Request):
    rows = db_rows(
        "tradefriend_orders.db",
        """
        SELECT id, trade_id, broker, broker_order_id,
               leg_type, order_mode, side, qty, filled_qty,
               avg_price, status, rejection_reason, created_on
        FROM tradefriend_orders
        ORDER BY id DESC
        LIMIT 500
        """,
    )

    trade_ids = list(dict.fromkeys(
        row.get("trade_id")
        for row in rows
        if row.get("trade_id") is not None
    ))

    symbol_by_trade_id = {}
    entry_price_by_trade_id = {}

    if trade_ids:
        placeholders = ", ".join("?" for _ in trade_ids)

        # Retrieve trade symbols.
        trade_rows = db_rows(
            "tradefriend_trades.db",
            f"""
            SELECT id, symbol
            FROM tradefriend_trades
            WHERE id IN ({placeholders})
            """,
            tuple(trade_ids),
        )

        symbol_by_trade_id = {
            row["id"]: row.get("symbol")
            for row in trade_rows
        }

        # Retrieve symbols for trades already moved to history.
        missing_trade_ids = [
            trade_id
            for trade_id in trade_ids
            if trade_id not in symbol_by_trade_id
        ]

        if missing_trade_ids:
            history_placeholders = ", ".join(
                "?" for _ in missing_trade_ids
            )

            history_rows = db_rows(
                "tradefriend_trade_history.db",
                f"""
                SELECT source_trade_id, symbol
                FROM tradefriend_trade_history
                WHERE source_trade_id IN ({history_placeholders})
                """,
                tuple(missing_trade_ids),
            )

            symbol_by_trade_id.update({
                row["source_trade_id"]: row.get("symbol")
                for row in history_rows
            })

        # Calculate weighted average entry price per trade.
        entry_rows = db_rows(
            "tradefriend_orders.db",
            f"""
            SELECT trade_id, filled_qty, avg_price
            FROM tradefriend_orders
            WHERE trade_id IN ({placeholders})
              AND UPPER(leg_type) = 'ENTRY'
              AND filled_qty > 0
            """,
            tuple(trade_ids),
        )

        entry_totals = {}

        for item in entry_rows:
            trade_id = item["trade_id"]
            qty = int(item.get("filled_qty") or 0)
            price = float(item.get("avg_price") or 0)

            if qty > 0 and price > 0:
                total_qty, total_value = entry_totals.get(
                    trade_id, (0, 0.0)
                )

                entry_totals[trade_id] = (
                    total_qty + qty,
                    total_value + (qty * price),
                )

        for trade_id, (total_qty, total_value) in entry_totals.items():
            if total_qty > 0:
                entry_price_by_trade_id[trade_id] = (
                    total_value / total_qty
                )

    # Calculate realized P&L for each exit order.
    for row in rows:
        row["symbol"] = (
            symbol_by_trade_id.get(row.get("trade_id")) or ""
        )

        row["pnl"] = ""

        leg_type = (row.get("leg_type") or "").upper()

        if leg_type in ("EXIT", "PARTIAL_EXIT"):
            entry_price = entry_price_by_trade_id.get(
                row.get("trade_id")
            )

            exit_price = float(row.get("avg_price") or 0)
            filled_qty = int(row.get("filled_qty") or 0)

            if entry_price is not None and exit_price > 0 and filled_qty > 0:
                row["pnl"] = round(
                    (exit_price - entry_price) * filled_qty,
                    2,
                )

    return render(
        request,
        "data_table.html",
        "order-history",
        "Order History",
        "Historical application order records",
        columns=[
            "id",
            "trade_id",
            "symbol",
            "broker",
            "broker_order_id",
            "leg_type",
            "order_mode",
            "side",
            "qty",
            "filled_qty",
            "avg_price",
            "pnl",
            "status",
            "rejection_reason",
            "created_on",
        ],
        rows=rows,
        empty="No order records found.",
    )

# ---------------------------------------------------------
# DAILY ACTIVITY
# ---------------------------------------------------------


@app.get("/daily-activity", response_class=HTMLResponse)
async def daily_activity(request: Request):
    """Strictly read-only activity view over the existing databases."""
    trades = db_rows("tradefriend_trades.db", "SELECT * FROM tradefriend_trades")
    history = db_rows("tradefriend_trade_history.db", "SELECT * FROM tradefriend_trade_history")
    orders = db_rows(
        "tradefriend_orders.db",
        """SELECT id, trade_id, order_mode, leg_type, filled_qty, avg_price,
                  status, created_on, paper_fill_at
           FROM tradefriend_orders
           WHERE UPPER(status) = 'FILLED' AND filled_qty > 0
           ORDER BY id""",
    )

    def day(value):
        if not value:
            return ""
        text = str(value).strip().replace("Z", "+00:00")
        try:
            parsed = datetime.fromisoformat(text)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=ZoneInfo("Asia/Kolkata"))
            return str(parsed.astimezone(ZoneInfo("Asia/Kolkata")).date())
        except ValueError:
            return text[:10]

    def local_datetime(value):
        if not value:
            return None
        text = str(value).strip().replace("Z", "+00:00")
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=ZoneInfo("Asia/Kolkata"))
        return parsed.astimezone(ZoneInfo("Asia/Kolkata"))

    def display_time(value):
        parsed = local_datetime(value)
        return parsed.strftime("%d-%b-%Y %I:%M:%S %p") if parsed else "Unknown"

    dates = {day(row.get("closed_on")) for row in history}
    dates.update(day(row.get("paper_fill_at") or row.get("created_on")) for row in orders)
    dates.update(day(row.get("first_entry_time")) for row in trades)
    dates.discard("")
    selected_date = request.query_params.get("date") or (
        max(dates) if dates else datetime.now(ZoneInfo("Asia/Kolkata")).date().isoformat()
    )

    by_trade = {int(row["id"]): row for row in trades}
    for row in history:
        if row.get("source_trade_id") is not None:
            by_trade.setdefault(int(row["source_trade_id"]), row)

    # Legacy completed trades may not have entry_day persisted. Derive the
    # date only from a confirmed PAPER ENTRY fill, never from trade creation.
    entry_dates_by_trade = {}
    entry_times_by_trade = {}
    for order in orders:
        if str(order.get("leg_type") or "").upper() != "ENTRY":
            continue
        if int(order.get("filled_qty") or 0) <= 0:
            continue
        fill_at = order.get("paper_fill_at")
        parsed = local_datetime(fill_at)
        if parsed is None:
            continue
        trade_id = int(order["trade_id"])
        previous = entry_times_by_trade.get(trade_id)
        if previous is None or parsed < previous:
            entry_times_by_trade[trade_id] = parsed
            entry_dates_by_trade[trade_id] = str(parsed.date())

    events = []
    exit_trade_ids = set()
    for order in orders:
        if day(order.get("paper_fill_at") or order.get("created_on")) != selected_date:
            continue
        trade = by_trade.get(int(order["trade_id"]), {})
        leg = str(order.get("leg_type") or "").upper()
        qty = int(order.get("filled_qty") or 0)
        price = float(order.get("avg_price") or 0)
        pnl = 0.0
        if leg in ("EXIT", "PARTIAL_EXIT"):
            pnl = round((price - float(trade.get("entry") or 0)) * qty, 2)
            exit_trade_ids.add(int(order["trade_id"]))
        events.append({
            "time": display_time(
                order.get("paper_fill_at") or order.get("created_on")
            ),
            "symbol": trade.get("symbol", ""),
            "trade_id": order.get("trade_id"),
            "activity": "Entry execution" if leg == "ENTRY" else (
                "Final exit execution" if leg == "EXIT" else "Partial exit execution"
            ),
            "mode": order.get("order_mode"),
            "quantity": qty,
            "price": price,
            "realized_pnl": pnl,
            "status": trade.get("status", ""),
        })

    def completed_entry_date(row):
        if row.get("entry_day"):
            return row["entry_day"]
        source_trade_id = row.get("source_trade_id")
        if source_trade_id is None:
            return "Unknown"
        trade_id = int(source_trade_id)
        return (
            entry_dates_by_trade.get(trade_id)
            or day(by_trade.get(trade_id, {}).get("first_entry_time"))
            or "Unknown"
        )

    summaries = [
        {
            "symbol": row.get("symbol"),
            "trade_id": row.get("source_trade_id"),
            "entry_date": completed_entry_date(row),
            "exit_date": day(row.get("closed_on")),
            "status": row.get("status"),
            "realized_pnl": round(float(row.get("realized_pnl") or 0), 2),
        }
        for row in history if day(row.get("closed_on")) == selected_date
    ]
    daily_pnl = sum(float(row["realized_pnl"]) for row in events)
    daily_pnl += sum(
        float(row.get("realized_pnl") or 0) for row in history
        if day(row.get("closed_on")) == selected_date
        and row.get("source_trade_id") not in exit_trade_ids
    )

    return render(
        request, "daily_activity.html", "daily-activity",
        "Daily Trading Activity",
        "Read-only activity for one India trading date",
        selected_date=selected_date,
        available_dates=sorted(dates, reverse=True),
        events=sorted(events, key=lambda row: str(row.get("time") or "")),
        summaries=summaries,
        daily_pnl=round(daily_pnl, 2),
        entry_count=sum(1 for row in events if row["activity"] == "Entry execution"),
        exit_count=sum(1 for row in events if "exit" in row["activity"].lower()),
    )


# ---------------------------------------------------------
# STOCK MASTER
# ---------------------------------------------------------

@app.get("/stock-master", response_class=HTMLResponse)
async def stock_master(request: Request):
    rows = db_rows(
        "tradefriend_stocmaster.db",
        """
        SELECT id, symbol, symbol_name, symbolnameltp,
               is_active, last_ltp_check, created_on
        FROM tradefriend_stocmaster
        ORDER BY symbol
        LIMIT 1000
        """,
    )

    return render(
        request,
        "data_table.html",
        "stocks",
        "Stock Master",
        "Existing instrument master records",
        columns=[
            "id",
            "symbol",
            "symbol_name",
            "symbolnameltp",
            "is_active",
            "last_ltp_check",
            "created_on",
        ],
        rows=rows,
        empty="No stock master records found.",
    )


# ---------------------------------------------------------
# GENERAL SETTINGS
# ---------------------------------------------------------

@app.get("/settings", response_class=HTMLResponse)
async def settings(request: Request):
    row = db_one(
        "tradefriend_settings.db",
        """
        SELECT *
        FROM tradefriend_settings
        ORDER BY id DESC
        LIMIT 1
        """,
    )

    return render(
        request,
        "settings.html",
        "settings",
        "Settings",
        "Saved capital and risk settings",
        settings=row,
    )


# ---------------------------------------------------------
# TRADING CONFIGURATION
# ---------------------------------------------------------

@app.get("/settings/trading", response_class=HTMLResponse)
async def trading_configuration_page(request: Request):
    repository = SettingsRepository()

    try:
        row = repository.get_settings()
    finally:
        repository.close()

    return render(
        request,
        "trading_config.html",
        "trading",
        "Trading Configuration",
        "Manage capital, quantity and target settings",
        settings=row,
    )


# ---------------------------------------------------------
# ANGEL ONE CONFIGURATION
# ---------------------------------------------------------

# @app.get("/broker-config", response_class=HTMLResponse)
# async def broker_config(request: Request):
#     credentials = load_json_config("credentials.json")
#     indicators = load_json_config("indicator_helper.json")

#     angel = credentials.get("angel", {})
#     email_credentials = credentials.get("email_Credsettings", {})
#     email_settings = indicators.get("email_settings", {})

#     order_config = db_one(
#         "tradefriend_order_config.db",
#         """
#         SELECT *
#         FROM tradefriend_order_config
#         ORDER BY id DESC
#         LIMIT 1
#         """,
#     )

#     angel_view = {
#         "username": angel.get("USERNAME", ""),
#         "api_key_status": secret_status(angel.get("API_KEY")),
#         "pin_status": secret_status(angel.get("PIN")),
#         "totp_status": secret_status(angel.get("TOTP_QR")),
#         "enabled": angel.get("enabled", False),
#         "auto_order": angel.get("auto_order", False),
#     }

#     email_view = {
#         "sender_email": email_credentials.get("sender_email", ""),
#         "password_status": secret_status(
#             email_credentials.get("sender_password")
#         ),
#         "enabled": email_settings.get("emailenabeled", False),
#         "receiver_emails": email_settings.get("receiver_emails", []),
#         "subject_template": email_settings.get("subject_template", ""),
#         "body_template": email_settings.get("body_template", ""),
#     }

#     return render(
#         request,
#         "broker_config.html",
#         "broker-config",
#         "Angel One Configuration",
#         "Existing Angel One, indicator and email configuration",
#         angel=angel_view,
#         indicators=indicators,
#         email=email_view,
#         config=order_config,
#     )


# ---------------------------------------------------------
# SYSTEM STATUS
# ---------------------------------------------------------

@app.get("/system-status", response_class=HTMLResponse)
async def system_status(request: Request):
    databases = [
        "tradefriend_algo.db",
        "tradefriend_settings.db",
        "tradefriend_order_config.db",
        "tradefriend_trades.db",
        "tradefriend_trade_history.db",
        "tradefriend_orders.db",
        "tradefriend_broker_trades.db",
        "tradefriend_realized_pnl.db",
        "tradefriend_stocmaster.db",
        "tradefriend_order_audit.db",
    ]

    db_status = [
        {
            "database": name,
            "available": (DB_DIR / name).exists(),
        }
        for name in databases
    ]

    return render(
        request,
        "system_status.html",
        "status",
        "System Status",
        "Web application and local database status",
        db_status=db_status,
        db_directory_exists=DB_DIR.exists(),
    )


# ---------------------------------------------------------
# API STATUS
# ---------------------------------------------------------

@app.get("/api/status")
async def api_status():
    return {
        "status": "running",
        "trading_execution_enabled": bool(
            trading_config.PAPER_TRADE
        ),
        "paper_execution_enabled": bool(
            trading_config.PAPER_TRADE
        ),
        "live_execution_enabled": bool(
            trading_config.LIVE_TRADING_ENABLED
        ),
        "engine_started": ENGINE_STARTED,
        "broker_scope": "ANGEL_ONE_ONLY",
        "database_directory_exists": DB_DIR.exists(),
        "mode": (
            "PAPER"
            if trading_config.PAPER_TRADE
            else "DISABLED"
        ),
    }


# ---------------------------------------------------------
# SCHEDULER
# ---------------------------------------------------------

@app.get("/scheduler", response_class=HTMLResponse)
async def scheduler_page(request: Request):
    return render(
        request,
        "scheduler.html",
        "scheduler",
        "Scheduler",
        "Existing automated workflow",
        scheduler=scheduler_controller.status(),
    )


@app.get("/api/scheduler/status")
async def scheduler_status():
    return scheduler_controller.status()


@app.post("/api/scheduler/start")
async def scheduler_start():
    return scheduler_controller.start()


@app.post("/api/scheduler/stop")
async def scheduler_stop():
    return scheduler_controller.stop()


# ---------------------------------------------------------
# MANUAL DAILY SCAN
# ---------------------------------------------------------

@app.post("/api/scan/start")
async def start_initial_scan():
    logger.info("INITIAL SCAN API | Request received.")

    try:
        logger.info(
            "INITIAL SCAN API | Calling scan_controller.start()."
        )

        result = scan_controller.start()

        logger.info(
            "INITIAL SCAN API | Controller returned. Status=%s, Message=%s",
            result.get("status"),
            result.get("message"),
        )

        return result

    except Exception:
        logger.exception(
            "INITIAL SCAN API | Failed while starting initial scan."
        )
        raise


@app.get("/api/scan/status")
async def initial_scan_status():
    return scan_controller.status()


@app.post("/api/scan/retry-decisions")
async def retry_scan_decisions():
    """Run Stage 2 from persisted candidates without rerunning DailyScanner."""
    return scan_controller.retry_decisions()


# ---------------------------------------------------------
# MANUAL WATCHLIST ENTRY EVALUATION - PAPER ONLY
# ---------------------------------------------------------

@app.post("/api/watchlist/evaluate-entries")
def evaluate_watchlist_entries():
    logger.info(
        "WATCHLIST ENTRY API | Evaluation request received."
    )

    repositories = []

    try:
        watchlist_repo = WatchlistRepository()
        swing_plan_repo = SwingPlanRepository()
        trade_repo = TradeRepository()
        order_repo = OrderRepository()
        settings_repo = SettingsRepository()
        trade_history_repo = TradeHistoryRepository()

        repositories = [
            watchlist_repo,
            swing_plan_repo,
            trade_repo,
            order_repo,
            settings_repo,
            trade_history_repo,
        ]

        quote_provider = NSEQuoteProvider()

        entry_executor = EntryExecutor(
            trade_repo=trade_repo,
            order_repo=order_repo,
            angel_client=None,
        )

        trade_finalizer = TradeFinalizer(
            trade_repo,
            trade_history_repo,
        )

        def order_reconciler_factory(status_provider):
            return OrderReconciler(
                order_repo=order_repo,
                trade_repo=trade_repo,
                status_provider=status_provider,
                settings_repo=settings_repo,
                trade_finalizer=trade_finalizer,
            )

        service = WatchlistEntryService(
            watchlist_repo=watchlist_repo,
            swing_plan_repo=swing_plan_repo,
            trade_repo=trade_repo,
            quote_provider=quote_provider,
            entry_executor=entry_executor,
            order_repo=order_repo,
            order_reconciler_factory=order_reconciler_factory,
        )

        result = service.evaluate()

        logger.info(
            "WATCHLIST ENTRY API | Completed. Success=%s, Summary=%s",
            result.get("success"),
            result.get("summary"),
        )

        return result

    except Exception:
        logger.exception(
            "WATCHLIST ENTRY API | Evaluation failed."
        )

        raise HTTPException(
            status_code=500,
            detail=(
                "Watchlist entry evaluation failed. "
                "Check application logs."
            ),
        )

    finally:
        for repository in repositories:
            close_method = getattr(repository, "close", None)

            if callable(close_method):
                try:
                    close_method()
                except Exception:
                    logger.exception(
                        "WATCHLIST ENTRY API | Repository close failed: %s",
                        type(repository).__name__,
                    )


# ---------------------------------------------------------
# WATCHLIST CLEANUP SERVICE
# ---------------------------------------------------------

def _watchlist_cleanup_service():
    repositories = []

    try:
        for repository_type in (
            WatchlistRepository,
            SwingPlanRepository,
            TradeRepository,
            OrderRepository,
            StockRepository,
        ):
            repositories.append(repository_type())

        service = WatchlistCleanupService(
            watchlist_repo=repositories[0],
            swing_plan_repo=repositories[1],
            trade_repo=repositories[2],
            order_repo=repositories[3],
            stock_repo=repositories[4],
            quote_provider=NSEQuoteProvider(),
        )

        return service, repositories

    except Exception:
        for repository in repositories:
            close_method = getattr(repository, "close", None)

            if callable(close_method):
                try:
                    close_method()
                except Exception:
                    logger.exception(
                        "WATCHLIST CLEANUP API | Repository close failed: %s",
                        type(repository).__name__,
                    )

        raise


# ---------------------------------------------------------
# WATCHLIST CLEANUP PREVIEW
# ---------------------------------------------------------

@app.post("/api/watchlist/cleanup/preview")
def preview_watchlist_cleanup():
    repositories = []

    try:
        service, repositories = _watchlist_cleanup_service()
        return service.preview()

    except Exception:
        logger.exception(
            "WATCHLIST CLEANUP API | Preview failed."
        )

        raise HTTPException(
            status_code=500,
            detail=(
                "Watchlist cleanup preview failed. "
                "Check application logs."
            ),
        )

    finally:
        for repository in repositories:
            close_method = getattr(repository, "close", None)

            if callable(close_method):
                try:
                    close_method()
                except Exception:
                    logger.exception(
                        "WATCHLIST CLEANUP API | Repository close failed: %s",
                        type(repository).__name__,
                    )


# ---------------------------------------------------------
# WATCHLIST CLEANUP CONFIRM
# ---------------------------------------------------------

@app.post("/api/watchlist/cleanup/confirm")
async def confirm_watchlist_cleanup(request: Request):
    repositories = []

    try:
        payload = await request.json()

        candidates = (
            payload.get("candidates")
            if isinstance(payload, dict)
            else None
        )

        if not isinstance(candidates, list):
            raise HTTPException(
                status_code=400,
                detail="A preview candidate list is required.",
            )

        service, repositories = _watchlist_cleanup_service()

        return service.confirm(candidates)

    except HTTPException:
        raise

    except Exception:
        logger.exception(
            "WATCHLIST CLEANUP API | Confirmation failed."
        )

        raise HTTPException(
            status_code=500,
            detail=(
                "Watchlist cleanup confirmation failed. "
                "Check application logs."
            ),
        )

    finally:
        for repository in repositories:
            close_method = getattr(repository, "close", None)

            if callable(close_method):
                try:
                    close_method()
                except Exception:
                    logger.exception(
                        "WATCHLIST CLEANUP API | Repository close failed: %s",
                        type(repository).__name__,
                    )



# ---------------------------------------------------------
# ANGEL ONE CONFIGURATION
# ---------------------------------------------------------

@app.get("/broker-config", response_class=HTMLResponse)
async def broker_config(request: Request):
    credentials = load_json_config("credentials.json")
    indicators = load_json_config("indicator_helper.json")

    angel = credentials.get("angel", {})
    email_credentials = credentials.get("email_Credsettings", {})
    email_settings = indicators.get("email_settings", {})

    order_config = db_one(
        "tradefriend_order_config.db",
        """
        SELECT *
        FROM tradefriend_order_config
        ORDER BY id DESC
        LIMIT 1
        """,
    )

    angel_view = {
        "username": angel.get("USERNAME") or angel.get("username") or "",
        "api_key_status": secret_status(
            angel.get("API_KEY") or angel.get("api_key")
        ),
        "pin_status": secret_status(
            angel.get("PIN") or angel.get("pin")
        ),
        "totp_status": secret_status(
            angel.get("TOTP_QR") or angel.get("totp_secret")
        ),
        "enabled": angel.get("enabled", False),
        "auto_order": angel.get("auto_order", False),
    }

    email_view = {
        "sender_email": email_credentials.get("sender_email", ""),
        "password_status": secret_status(
            email_credentials.get("sender_password")
        ),
        "enabled": email_settings.get("emailenabeled", False),
        "receiver_emails": email_settings.get("receiver_emails", []),
        "subject_template": email_settings.get("subject_template", ""),
        "body_template": email_settings.get("body_template", ""),
    }

    return render(
        request,
        "broker_config.html",
        "broker-config",
        "Angel One Configuration",
        "Manage broker, indicator and email configuration",
        angel=angel_view,
        indicators=indicators,
        email=email_view,
        config=order_config or {},
    )


# ---------------------------------------------------------
# CONFIGURATION HELPERS
# ---------------------------------------------------------

def _save_config_json(filename, data):
    """
    Save a JSON configuration file safely.
    Existing file content is preserved except for supplied changes.
    """
    import json
    import os
    import tempfile

    from config.paths import CONFIG_DIR

    CONFIG_DIR.mkdir(parents=True, exist_ok=True)

    destination = CONFIG_DIR / filename

    fd, temporary_path = tempfile.mkstemp(
        prefix=filename + ".",
        suffix=".tmp",
        dir=str(CONFIG_DIR),
    )

    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            json.dump(data, file, indent=4, ensure_ascii=False)
            file.write("\n")

        os.replace(temporary_path, destination)

    except Exception:
        try:
            os.unlink(temporary_path)
        except OSError:
            pass
        raise


def _read_config_json(filename):
    import json

    from config.paths import CONFIG_DIR

    path = CONFIG_DIR / filename

    if not path.exists():
        return {}

    with path.open("r", encoding="utf-8") as file:
        data = json.load(file)

    if not isinstance(data, dict):
        raise ValueError(f"{filename} must contain a JSON object.")

    return data


def _form_checkbox(form, name):
    return str(form.get(name, "")).strip().lower() in {
        "1", "true", "yes", "on"
    }


# ---------------------------------------------------------
# SAVE ANGEL ONE SETTINGS
# ---------------------------------------------------------

@app.post("/broker-config/angel")
async def save_angel_configuration(request: Request):
    from fastapi import HTTPException
    from fastapi.responses import RedirectResponse

    try:
        form = await request.form()
        credentials = _read_config_json("credentials.json")

        angel = credentials.get("angel")

        if not isinstance(angel, dict):
            angel = {}

        username = str(form.get("username", "")).strip()

        if not username:
            raise ValueError("Angel One client code is required.")

        angel["USERNAME"] = username

        # Blank secret fields preserve existing credentials.
        secret_fields = {
            "api_key": "API_KEY",
            "pin": "PIN",
            "totp_secret": "TOTP_QR",
        }

        for form_key, json_key in secret_fields.items():
            value = str(form.get(form_key, "")).strip()

            if value:
                angel[json_key] = value

        angel["enabled"] = _form_checkbox(form, "enabled")
        angel["auto_order"] = _form_checkbox(form, "auto_order")

        credentials["angel"] = angel

        _save_config_json("credentials.json", credentials)

        logger.info("Angel One configuration updated through web UI")

        return RedirectResponse(
            "/broker-config#brokers",
            status_code=303,
        )

    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    except Exception:
        logger.exception("Could not save Angel One configuration")
        raise HTTPException(
            status_code=500,
            detail="Could not save Angel One configuration.",
        )


# ---------------------------------------------------------
# SAVE ORDER CONFIGURATION
# ---------------------------------------------------------

@app.post("/broker-config/order")
async def save_order_configuration(request: Request):
    import sqlite3
    from datetime import datetime, timezone

    from fastapi import HTTPException
    from fastapi.responses import RedirectResponse
    from config.paths import DATABASE_DIR

    try:
        form = await request.form()

        order_mode = str(
            form.get("order_mode", "PAPER")
        ).strip().upper()

        if order_mode not in {"PAPER", "LIVE"}:
            raise ValueError("Order mode must be PAPER or LIVE.")

        def positive_quantity(field):
            try:
                value = int(form.get(field, 1))
            except (TypeError, ValueError):
                raise ValueError(f"{field} must be a whole number.")

            if value < 1:
                raise ValueError(f"{field} must be at least 1.")

            return value

        values = {
            "order_mode": order_mode,
            "allow_multi_broker": int(
                _form_checkbox(form, "allow_multi_broker")
            ),
            "dhan_enabled": int(
                _form_checkbox(form, "dhan_enabled")
            ),
            "dhan_auto_order": int(
                _form_checkbox(form, "dhan_auto_order")
            ),
            "dhan_max_qty": positive_quantity("dhan_max_qty"),
            "angel_enabled": int(
                _form_checkbox(form, "angel_enabled")
            ),
            "angel_auto_order": int(
                _form_checkbox(form, "angel_auto_order")
            ),
            "angel_max_qty": positive_quantity("angel_max_qty"),
            "updated_on": datetime.now(timezone.utc).isoformat(),
        }

        database_path = (
            DATABASE_DIR / "tradefriend_order_config.db"
        )

        if not database_path.exists():
            raise ValueError("Order configuration database was not found.")

        with sqlite3.connect(str(database_path), timeout=15) as connection:
            connection.execute("PRAGMA busy_timeout = 15000")

            existing = connection.execute(
                """
                SELECT id
                FROM tradefriend_order_config
                ORDER BY id DESC
                LIMIT 1
                """
            ).fetchone()

            if existing:
                connection.execute(
                    """
                    UPDATE tradefriend_order_config
                    SET
                        order_mode = :order_mode,
                        allow_multi_broker = :allow_multi_broker,
                        dhan_enabled = :dhan_enabled,
                        dhan_auto_order = :dhan_auto_order,
                        dhan_max_qty = :dhan_max_qty,
                        angel_enabled = :angel_enabled,
                        angel_auto_order = :angel_auto_order,
                        angel_max_qty = :angel_max_qty,
                        updated_on = :updated_on
                    WHERE id = :id
                    """,
                    {**values, "id": existing[0]},
                )
            else:
                connection.execute(
                    """
                    INSERT INTO tradefriend_order_config (
                        order_mode,
                        allow_multi_broker,
                        dhan_enabled,
                        dhan_auto_order,
                        dhan_max_qty,
                        angel_enabled,
                        angel_auto_order,
                        angel_max_qty,
                        updated_on
                    )
                    VALUES (
                        :order_mode,
                        :allow_multi_broker,
                        :dhan_enabled,
                        :dhan_auto_order,
                        :dhan_max_qty,
                        :angel_enabled,
                        :angel_auto_order,
                        :angel_max_qty,
                        :updated_on
                    )
                    """,
                    values,
                )

        logger.info("Order configuration updated through web UI")

        return RedirectResponse(
            "/broker-config#brokers",
            status_code=303,
        )

    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    except Exception:
        logger.exception("Could not save order configuration")
        raise HTTPException(
            status_code=500,
            detail="Could not save order configuration.",
        )


# ---------------------------------------------------------
# SAVE INDICATOR SETTINGS
# ---------------------------------------------------------

@app.post("/broker-config/indicators")
async def save_indicator_configuration(request: Request):
    from fastapi import HTTPException
    from fastapi.responses import RedirectResponse

    try:
        form = await request.form()
        indicators = _read_config_json("indicator_helper.json")

        for key, old_value in list(indicators.items()):
            if key == "email_settings":
                continue

            field_name = f"indicator_{key}"

            if field_name not in form:
                continue

            raw_value = str(form.get(field_name, "")).strip()

            if not raw_value:
                raise ValueError(f"{key} cannot be blank.")

            if isinstance(old_value, bool):
                indicators[key] = raw_value.lower() in {
                    "1", "true", "yes", "on"
                }

            elif isinstance(old_value, int):
                indicators[key] = int(raw_value)

            elif isinstance(old_value, float):
                indicators[key] = float(raw_value)

            else:
                indicators[key] = raw_value

        _save_config_json("indicator_helper.json", indicators)

        logger.info("Indicator configuration updated through web UI")

        return RedirectResponse(
            "/broker-config#indicators",
            status_code=303,
        )

    except (ValueError, TypeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    except Exception:
        logger.exception("Could not save indicator configuration")
        raise HTTPException(
            status_code=500,
            detail="Could not save indicator configuration.",
        )


# ---------------------------------------------------------
# SAVE EMAIL SETTINGS
# ---------------------------------------------------------

@app.post("/broker-config/email")
async def save_email_configuration(request: Request):
    from fastapi import HTTPException
    from fastapi.responses import RedirectResponse

    try:
        form = await request.form()

        credentials = _read_config_json("credentials.json")
        indicators = _read_config_json("indicator_helper.json")

        email_credentials = credentials.get("email_Credsettings")

        if not isinstance(email_credentials, dict):
            email_credentials = {}

        email_settings = indicators.get("email_settings")

        if not isinstance(email_settings, dict):
            email_settings = {}

        sender_email = str(
            form.get("sender_email", "")
        ).strip()

        if sender_email:
            email_credentials["sender_email"] = sender_email

        # Blank password preserves the existing password.
        sender_password = str(
            form.get("sender_password", "")
        ).strip()

        if sender_password:
            email_credentials["sender_password"] = sender_password

        receiver_text = str(
            form.get("receiver_emails", "")
        ).strip()

        receivers = [
            address.strip()
            for address in receiver_text.split(",")
            if address.strip()
        ]

        for address in receivers:
            if "@" not in address or "." not in address.split("@")[-1]:
                raise ValueError(
                    f"Invalid receiver email address: {address}"
                )

        email_settings["emailenabeled"] = _form_checkbox(
            form, "email_enabled"
        )
        email_settings["receiver_emails"] = receivers
        email_settings["subject_template"] = str(
            form.get("subject_template", "")
        )
        email_settings["body_template"] = str(
            form.get("body_template", "")
        )

        credentials["email_Credsettings"] = email_credentials
        indicators["email_settings"] = email_settings

        _save_config_json("credentials.json", credentials)
        _save_config_json("indicator_helper.json", indicators)

        logger.info("Email configuration updated through web UI")

        return RedirectResponse(
            "/broker-config#email",
            status_code=303,
        )

    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    except Exception:
        logger.exception("Could not save email configuration")
        raise HTTPException(
            status_code=500,
            detail="Could not save email configuration.",
        )
