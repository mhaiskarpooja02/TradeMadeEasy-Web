
from pathlib import Path
import sqlite3
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from web.scheduler_control import scheduler_controller
from web.scan_control import scan_controller
import json
from utils.logger import get_logger

BASE_DIR = Path(__file__).resolve().parents[1]
DB_DIR = BASE_DIR / "dbdata"
TEMPLATE_DIR = BASE_DIR / "web" / "templates"

logger = get_logger(__name__)

app = FastAPI(
    title="TradeMadeEasy Web",
    description="Local-first web migration. Trading execution is disabled."
)

app.mount(
    "/static",
    StaticFiles(directory=str(BASE_DIR / "web" / "static")),
    name="static"
)

templates = Jinja2Templates(directory=str(TEMPLATE_DIR))

TRADING_EXECUTION_ENABLED = False
ENGINE_STARTED = False

NAV_GROUPS = [
    {
        "label": "TRADING",
        "keys": ["home", "dashboard", "active-trades", "trade-history", "order-history"],
        "items": [
            {"key": "home", "label": "Home", "url": "/", "icon": "⌂"},
            {"key": "dashboard", "label": "Dashboard", "url": "/dashboard", "icon": "▦"},
            {"key": "active-trades", "label": "Active Trades", "url": "/active-trades", "icon": "◈"},
            {"key": "trade-history", "label": "Trade History", "url": "/trade-history", "icon": "↶"},
            {"key": "order-history", "label": "Order History", "url": "/order-history", "icon": "☷"},
        ],
    },
    {
        "label": "OPERATIONS",
        "keys": ["scheduler"],
        "items": [
            {"key": "scheduler", "label": "Scheduler", "url": "/scheduler", "icon": "◷"},
        ],
    },
    {
        "label": "CONFIGURATION",
        "keys": ["stock-master", "settings", "broker-config", "system-status"],
        "items": [
            {"key": "stock-master", "label": "Stock Master", "url": "/stock-master", "icon": "▤"},
            {"key": "settings", "label": "General Settings", "url": "/settings", "icon": "⚙"},
            {"key": "broker-config", "label": "Angel One Config", "url": "/broker-config", "icon": "◇"},
            {"key": "system-status", "label": "System Status", "url": "/system-status", "icon": "●"},
        ],
    },
]


# ---------------------------------------------------------
# READ-ONLY DATABASE ACCESS
# ---------------------------------------------------------

def db_rows(database: str, query: str, params: tuple = ()) -> list[dict]:
    path = DB_DIR / database

    if not path.exists():
        return []

    try:
        uri = path.resolve().as_uri() + "?mode=ro"

        with sqlite3.connect(uri, uri=True, timeout=5) as connection:
            connection.row_factory = sqlite3.Row
            return [
                dict(row)
                for row in connection.execute(query, params).fetchall()
            ]

    except sqlite3.Error:
        return []


def db_one(database: str, query: str, params: tuple = ()) -> dict:
    rows = db_rows(database, query, params)
    return rows[0] if rows else {}


CONFIG_DIR = BASE_DIR / "config"

def load_json_config(filename: str) -> dict:
    path = CONFIG_DIR / filename

    if not path.exists():
        return {}

    try:
        with path.open("r", encoding="utf-8") as file:
            data = json.load(file)
            return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def secret_status(value) -> str:
    return "Configured (hidden)" if value else "Not configured"



def money(value: Any) -> str:
    try:
        return f"₹{float(value or 0):,.2f}"
    except (TypeError, ValueError):
        return "₹0.00"


def render(request: Request, template: str, key: str,
           title: str, description: str, **data):
    context = {
        "request": request,
        "nav_groups": NAV_GROUPS,
        "active": key,
        "title": title,
        "description": description,
        **data
    }

    return templates.TemplateResponse(
        request=request,
        name=template,
        context=context
    )


# ---------------------------------------------------------
# HOME
# ---------------------------------------------------------

@app.get("/", response_class=HTMLResponse)
async def home(request: Request):
    settings = db_one(
        "tradefriend_settings.db",
        "SELECT * FROM tradefriend_settings ORDER BY id DESC LIMIT 1"
    )

    stocks = db_rows(
        "tradefriend_stocmaster.db",
        """
        SELECT symbol, symbol_name, is_active, last_ltp_check
        FROM tradefriend_stocmaster
        ORDER BY symbol
        LIMIT 20
        """
    )

    stock_count = db_one(
        "tradefriend_stocmaster.db",
        "SELECT COUNT(*) AS total FROM tradefriend_stocmaster WHERE is_active=1"
    )

    return render(
        request, "home.html", "home",
        "Home", "TradeMadeEasy overview",
        settings=settings,
        stocks=stocks,
        stock_count=stock_count.get("total", 0)
    )


# ---------------------------------------------------------
# DASHBOARD
# ---------------------------------------------------------

@app.get("/dashboard", response_class=HTMLResponse)
async def dashboard(request: Request):
    settings = db_one(
        "tradefriend_settings.db",
        "SELECT * FROM tradefriend_settings ORDER BY id DESC LIMIT 1"
    )

    active_trades = db_rows(
        "tradefriend_trades.db",
        """
        SELECT *
        FROM tradefriend_trades
        WHERE UPPER(status) IN ('OPEN', 'PARTIAL')
        ORDER BY id DESC
        """
    )

    history = db_rows(
        "tradefriend_trade_history.db",
        """
        SELECT *
        FROM tradefriend_trade_history
        ORDER BY id DESC
        LIMIT 15
        """
    )

    pnl = db_one(
        "tradefriend_realized_pnl.db",
        """
        SELECT
            COALESCE(SUM(pnl_amount), 0) AS total_pnl,
            COALESCE(SUM(CASE WHEN pnl_amount > 0 THEN 1 ELSE 0 END), 0) AS wins,
            COALESCE(SUM(CASE WHEN pnl_amount < 0 THEN 1 ELSE 0 END), 0) AS losses
        FROM tradefriend_realized_pnl
        """
    )

    used_capital = (
        float(settings.get("max_swing_capital") or 0)
        - float(settings.get("available_swing_capital") or 0)
    )

    return render(
        request, "dashboard.html", "dashboard",
        "Dashboard", "Portfolio overview from your existing databases",
        settings=settings,
        active_trades=active_trades,
        history=history,
        summary=pnl,
        used_capital=used_capital,
        money=money
    )


# ---------------------------------------------------------
# ACTIVE TRADES
# ---------------------------------------------------------

@app.get("/active-trades", response_class=HTMLResponse)
async def active_trades(request: Request):
    rows = db_rows(
        "tradefriend_trades.db",
        """
        SELECT id, symbol, side, entry, sl, trailing_sl,
               target, qty, remaining_qty, status, created_on
        FROM tradefriend_trades
        WHERE UPPER(status) IN ('OPEN', 'PARTIAL')
        ORDER BY id DESC
        """
    )

    return render(
        request, "data_table.html", "active",
        "Active Trades", "Trade records currently marked OPEN or PARTIAL",
        columns=[
            "id", "symbol", "side", "entry", "sl",
            "trailing_sl", "target", "qty",
            "remaining_qty", "status", "created_on"
        ],
        rows=rows,
        empty="No active trade records found."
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
               exit_reason, status, entry_day, created_on, closed_on
        FROM tradefriend_trade_history
        ORDER BY id DESC
        LIMIT 500
        """
    )

    return render(
        request, "data_table.html", "history",
        "Trade History", "Historical trade records",
        columns=[
            "id", "symbol", "entry", "exit_price", "qty",
            "initial_qty", "exit_reason", "status",
            "entry_day", "created_on", "closed_on"
        ],
        rows=rows,
        empty="No trade history records found."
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
        """
    )

    return render(
        request, "data_table.html", "orders",
        "Order History", "Historical application order records",
        columns=[
            "id", "trade_id", "broker", "broker_order_id",
            "leg_type", "order_mode", "side", "qty",
            "filled_qty", "avg_price", "status",
            "rejection_reason", "created_on"
        ],
        rows=rows,
        empty="No order records found."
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
        """
    )

    return render(
        request, "data_table.html", "stocks",
        "Stock Master", "Existing instrument master records",
        columns=[
            "id", "symbol", "symbol_name", "symbolnameltp",
            "is_active", "last_ltp_check", "created_on"
        ],
        rows=rows,
        empty="No stock master records found."
    )


# ---------------------------------------------------------
# SETTINGS
# ---------------------------------------------------------

@app.get("/settings", response_class=HTMLResponse)
async def settings(request: Request):
    row = db_one(
        "tradefriend_settings.db",
        "SELECT * FROM tradefriend_settings ORDER BY id DESC LIMIT 1"
    )

    return render(
        request, "settings.html", "settings",
        "Settings", "Saved capital and risk settings",
        settings=row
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
        "SELECT * FROM tradefriend_order_config ORDER BY id DESC LIMIT 1"
    )

    # Never pass API secrets, PIN, TOTP or email password to the browser.
    angel_view = {
        "username": angel.get("USERNAME", ""),
        "api_key_status": secret_status(angel.get("API_KEY")),
        "pin_status": secret_status(angel.get("PIN")),
        "totp_status": secret_status(angel.get("TOTP_QR")),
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
        "Existing Angel One, indicator and email configuration",
        angel=angel_view,
        indicators=indicators,
        email=email_view,
        config=order_config,
    )



# ---------------------------------------------------------
# SYSTEM STATUS
# ---------------------------------------------------------

@app.get("/system-status", response_class=HTMLResponse)
async def system_status(request: Request):
    databases = [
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
        {"database": name, "available": (DB_DIR / name).exists()}
        for name in databases
    ]

    return render(
        request, "system_status.html", "status",
        "System Status", "Web application and local database status",
        db_status=db_status,
        db_directory_exists=DB_DIR.exists()
    )


# ---------------------------------------------------------
# API STATUS
# ---------------------------------------------------------

@app.get("/api/status")
async def api_status():
    return {
        "status": "running",
        "trading_execution_enabled": False,
        "engine_started": False,
        "broker_scope": "ANGEL_ONE_ONLY",
        "database_directory_exists": DB_DIR.exists(),
        "mode": "READ_ONLY"
    }

@app.get("/scheduler", response_class=HTMLResponse)
async def scheduler_page(request: Request):
    return render(
        request,
        "scheduler.html",
        "scheduler",
        "Scheduler",
        "Existing automated workflow",
        scheduler=scheduler_controller.status()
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
        logger.info("INITIAL SCAN API | Calling scan_controller.start().")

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
