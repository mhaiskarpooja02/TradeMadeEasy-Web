
import logging
import mimetypes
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

    @staticmethod
    def send(subject, body, attachments=None):

        if not EMAIL_ENABLED:
            logger.info("Email disabled; report not sent.")
            return False

        try:
            validate_email_config()

            receivers = [
                str(email).strip()
                for email in (EMAIL_RECEIVERS or [])
                if str(email).strip()
            ]

            if not receivers:
                raise ValueError(
                    "Email receiver list is empty."
                )

            attachment_paths = [
                Path(item) for item in (attachments or [])
            ]

            for path in attachment_paths:
                if not path.is_file():
                    raise FileNotFoundError(
                        f"Email attachment not found: {path}"
                    )

                if path.stat().st_size == 0:
                    raise ValueError(
                        f"Email attachment is empty: {path}"
                    )

            message = EmailMessage()
            message["Subject"] = (
                f"{EMAIL_SUBJECT_PREFIX} {subject}"
            )
            message["From"] = EMAIL_SENDER
            message["To"] = ", ".join(receivers)
            message.set_content(str(body))

            for path in attachment_paths:

                content_type, _ = mimetypes.guess_type(path.name)

                if content_type:
                    maintype, subtype = content_type.split("/", 1)
                else:
                    maintype, subtype = "application", "octet-stream"

                message.add_attachment(
                    path.read_bytes(),
                    maintype=maintype,
                    subtype=subtype,
                    filename=path.name,
                )

            with smtplib.SMTP(
                EMAIL_HOST,
                EMAIL_PORT,
                timeout=30,
            ) as server:

                if EMAIL_USE_TLS:
                    server.starttls()

                server.login(
                    EMAIL_USERNAME,
                    EMAIL_PASSWORD,
                )

                server.send_message(message)

            logger.info(
                "Email delivered successfully | Subject: %s",
                subject,
            )

            return True

        except Exception:
            logger.exception(
                "Email delivery failed | Subject: %s",
                subject,
            )
            return False
