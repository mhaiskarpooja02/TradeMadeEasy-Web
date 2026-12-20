
from pathlib import Path

# Project directories
PROJECT_ROOT = Path(__file__).resolve().parents[1]

CONFIG_DIR = PROJECT_ROOT / "config"
CORE_DIR = PROJECT_ROOT / "core"
DATABASE_DIR = PROJECT_ROOT / "dbdata"
MASTERDATA_DIR = PROJECT_ROOT / "Masterdata"
LOG_DIR = PROJECT_ROOT / "logs"
REPORT_DIR = PROJECT_ROOT / "reports"
REPORT_OUTPUT_DIR = REPORT_DIR / "output"

# Existing SQLite databases
ALGO_DB = DATABASE_DIR / "tradefriend_algo.db"
BROKER_TRADES_DB = DATABASE_DIR / "tradefriend_broker_trades.db"
DHAN_INSTRUMENT_DB = DATABASE_DIR / "tradefriend_dhan_instrument.db"
ORDERS_DB = DATABASE_DIR / "tradefriend_orders.db"
ORDER_AUDIT_DB = DATABASE_DIR / "tradefriend_order_audit.db"
ORDER_CONFIG_DB = DATABASE_DIR / "tradefriend_order_config.db"
REALIZED_PNL_DB = DATABASE_DIR / "tradefriend_realized_pnl.db"
SETTINGS_DB = DATABASE_DIR / "tradefriend_settings.db"
STOCK_MASTER_DB = DATABASE_DIR / "tradefriend_stocmaster.db"
TRADES_DB = DATABASE_DIR / "tradefriend_trades.db"
TRADE_HISTORY_DB = DATABASE_DIR / "tradefriend_trade_history.db"

# Master data files
SCRIP_MASTER_CSV = MASTERDATA_DIR / "api-scrip-master-detailed.csv"
NSE_EQUITY_JSON = MASTERDATA_DIR / "NSEEQTYdata.json"
SYMBOL_NAME_MASTER_JSON = MASTERDATA_DIR / "symbolnamemaster.json"

# Runtime output paths
LOG_FILE = LOG_DIR / "trade_made_easy.log"
