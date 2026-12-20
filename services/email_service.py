import logging
import smtplib
from email.message import EmailMessage
from pathlib import Path

from config.email_config import (
    EMAIL_ENABLED,
    EMAIL_HOST,
    EMAIL_PORT,
    EMAIL_USERNAME,
    EMAIL_PASSWORD,
    EMAIL_SENDER,
    EMAIL_RECEIVERS,
    EMAIL_USE_TLS,
    EMAIL_SUBJECT_PREFIX,
    validate_email_config,
)

logger = logging.getLogger(__name__)


class EmailService:

    @staticmethod
    def send(subject, body, attachments=None):
        if not EMAIL_ENABLED:
            logger.info("Email disabled; report not sent")
            return False

        validate_email_config()

        message = EmailMessage()
        message["Subject"] = f"{EMAIL_SUBJECT_PREFIX} {subject}"
        message["From"] = EMAIL_SENDER
        message["To"] = ", ".join(EMAIL_RECEIVERS)
        message.set_content(str(body))

        for attachment in attachments or []:
            path = Path(attachment)

            if not path.is_file():
                logger.warning("Email attachment not found: %s", path)
                continue

            message.add_attachment(
                path.read_bytes(),
                maintype="application",
                subtype="pdf" if path.suffix.lower() == ".pdf" else "octet-stream",
                filename=path.name,
            )

        try:
            with smtplib.SMTP(EMAIL_HOST, EMAIL_PORT, timeout=30) as server:
                if EMAIL_USE_TLS:
                    server.starttls()

                server.login(EMAIL_USERNAME, EMAIL_PASSWORD)
                server.send_message(message)

            logger.info("Email sent: %s", subject)
            return True

        except Exception:
            logger.exception("Email delivery failed: %s", subject)
            return False