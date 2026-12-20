
import os

from config.paths import PROJECT_ROOT


# Application identity
APP_NAME = "TradeMadeEasy"
APP_ENV = os.getenv("APP_ENV", "local").strip().lower()

# Web application
HOST = os.getenv("APP_HOST", "127.0.0.1")
PORT = int(os.getenv("APP_PORT", "8000"))
DEBUG = os.getenv("APP_DEBUG", "false").strip().lower() in {
    "1", "true", "yes"
}

# Timezone
TIMEZONE = "Asia/Kolkata"

# Security
SECRET_KEY = os.getenv("APP_SECRET_KEY", "")

# Application paths
PROJECT_DIRECTORY = PROJECT_ROOT

# Logging
LOG_LEVEL = os.getenv("APP_LOG_LEVEL", "INFO").upper()
