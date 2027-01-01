
import os
import json

from config.paths import CONFIG_DIR


def _load_email_json():
    path = CONFIG_DIR / "indicator_helper.json"

    if not path.exists():
        return {}

    try:
        with path.open("r", encoding="utf-8") as file:
            data = json.load(file)

        if not isinstance(data, dict):
            return {}

        settings = data.get("email_settings", {})
        return settings if isinstance(settings, dict) else {}

    except (OSError, json.JSONDecodeError):
        return {}


def _load_email_credentials():
    path = CONFIG_DIR / "credentials.json"

    if not path.exists():
        return {}

    try:
        with path.open("r", encoding="utf-8") as file:
            data = json.load(file)

        if not isinstance(data, dict):
            return {}

        credentials = data.get("email_Credsettings", {})
        return credentials if isinstance(credentials, dict) else {}

    except (OSError, json.JSONDecodeError):
        return {}


def _enabled(value):
    return str(value).strip().lower() in {
        "1", "true", "yes", "on"
    }


_email_settings = _load_email_json()
_email_credentials = _load_email_credentials()


# Email enablement and account credentials come from the configuration page.
EMAIL_ENABLED = _enabled(
    _email_settings.get(
        "emailenabeled",
        os.getenv("EMAIL_ENABLED", "false"),
    )
)

EMAIL_HOST = os.getenv("EMAIL_HOST", "smtp.gmail.com")
EMAIL_PORT = int(os.getenv("EMAIL_PORT", "587"))

EMAIL_USERNAME = (
    _email_credentials.get("sender_email")
    or os.getenv("EMAIL_USERNAME", "")
)

EMAIL_PASSWORD = (
    _email_credentials.get("sender_password")
    or os.getenv("EMAIL_PASSWORD", "")
)

EMAIL_SENDER = (
    EMAIL_USERNAME
    or os.getenv("EMAIL_SENDER", "")
)

_json_receivers = _email_settings.get("receiver_emails", [])

if isinstance(_json_receivers, list) and _json_receivers:
    EMAIL_RECEIVERS = [
        str(address).strip()
        for address in _json_receivers
        if str(address).strip()
    ]
else:
    EMAIL_RECEIVERS = [
        address.strip()
        for address in os.getenv("EMAIL_RECEIVERS", "").split(",")
        if address.strip()
    ]

EMAIL_USE_TLS = _enabled(
    os.getenv("EMAIL_USE_TLS", "true")
)

EMAIL_SUBJECT_PREFIX = "[TradeMadeEasy]"


def validate_email_config():
    if not EMAIL_ENABLED:
        return False

    required = {
        "EMAIL_HOST": EMAIL_HOST,
        "EMAIL_PORT": EMAIL_PORT,
        "EMAIL_USERNAME": EMAIL_USERNAME,
        "EMAIL_PASSWORD": EMAIL_PASSWORD,
        "EMAIL_SENDER": EMAIL_SENDER,
        "EMAIL_RECEIVERS": EMAIL_RECEIVERS,
    }

    missing = [
        key for key, value in required.items()
        if not value
    ]

    if missing:
        raise ValueError(
            "Missing email configuration: "
            + ", ".join(missing)
        )

    return True
