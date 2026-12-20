
import os


EMAIL_ENABLED = (
    os.getenv("EMAIL_ENABLED", "false").strip().lower()
    in {"1", "true", "yes"}
)

EMAIL_HOST = os.getenv("EMAIL_HOST", "smtp.gmail.com")
EMAIL_PORT = int(os.getenv("EMAIL_PORT", "587"))

EMAIL_USERNAME = os.getenv("EMAIL_USERNAME", "")
EMAIL_PASSWORD = os.getenv("EMAIL_PASSWORD", "")

EMAIL_SENDER = os.getenv(
    "EMAIL_SENDER",
    EMAIL_USERNAME,
)

EMAIL_RECEIVERS = [
    address.strip()
    for address in os.getenv("EMAIL_RECEIVERS", "").split(",")
    if address.strip()
]

EMAIL_USE_TLS = (
    os.getenv("EMAIL_USE_TLS", "true").strip().lower()
    in {"1", "true", "yes"}
)

EMAIL_SUBJECT_PREFIX = "[TradeMadeEasy]"


def validate_email_config():
    """Validate SMTP configuration when email delivery is enabled."""
    if not EMAIL_ENABLED:
        return False

    missing = []

    if not EMAIL_HOST:
        missing.append("EMAIL_HOST")
    if not EMAIL_USERNAME:
        missing.append("EMAIL_USERNAME")
    if not EMAIL_PASSWORD:
        missing.append("EMAIL_PASSWORD")
    if not EMAIL_SENDER:
        missing.append("EMAIL_SENDER")
    if not EMAIL_RECEIVERS:
        missing.append("EMAIL_RECEIVERS")

    if missing:
        raise ValueError(
            "Missing email configuration: " + ", ".join(missing)
        )

    return True
