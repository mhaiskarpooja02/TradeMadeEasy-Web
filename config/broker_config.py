
import json
import os
from dataclasses import dataclass
from pathlib import Path

from config.paths import CONFIG_DIR


BROKER_NAME = "ANGEL_ONE"
BROKER_MODE = "PAPER"

# Actual credentials location inside the Web project.
CREDENTIALS_FILE = CONFIG_DIR / "credentials.json"


@dataclass(frozen=True)
class AngelOneCredentials:
    api_key: str = ""
    client_id: str = ""
    pin: str = ""
    totp_secret: str = ""
    access_token: str = ""

    def validate_for_login(self):
        missing = []

        if not self.api_key:
            missing.append("api_key")
        if not self.client_id:
            missing.append("client_id")
        if not self.pin:
            missing.append("pin")
        if not self.totp_secret:
            missing.append("totp_secret")

        if missing:
            raise ValueError(
                "Missing Angel One credentials: " + ", ".join(missing)
            )


def load_angel_one_credentials(
    credentials_file: Path = CREDENTIALS_FILE,
) -> AngelOneCredentials:
    """
    Load Angel One credentials from environment variables or
    the nested angel section of config/credentials.json.

    Environment variables take priority.
    This function does not perform broker login.
    """

    file_data = {}

    if credentials_file.exists():
        with credentials_file.open("r", encoding="utf-8") as file:
            file_data = json.load(file)

        if not isinstance(file_data, dict):
            raise ValueError(
                "credentials.json must contain a JSON object."
            )

    angel_data = file_data.get("angel", {})

    if not isinstance(angel_data, dict):
        raise ValueError(
            "The angel section in credentials.json must be an object."
        )

    def get_value(env_name, *json_keys):
        value = os.getenv(env_name)

        if value and value.strip():
            return value.strip()

        for key in json_keys:
            value = angel_data.get(key)

            if value is not None and str(value).strip():
                return str(value).strip()

        return ""

    return AngelOneCredentials(
        api_key=get_value(
            "ANGEL_ONE_API_KEY",
            "API_KEY",
            "api_key",
        ),
        client_id=get_value(
            "ANGEL_ONE_CLIENT_ID",
            "USERNAME",
            "client_id",
            "client_code",
        ),
        pin=get_value(
            "ANGEL_ONE_PIN",
            "PIN",
            "pin",
            "password",
        ),
        totp_secret=get_value(
            "ANGEL_ONE_TOTP_SECRET",
            "TOTP_QR",
            "totp_secret",
            "totp",
        ),
        access_token=get_value(
            "ANGEL_ONE_ACCESS_TOKEN",
            "ACCESS_TOKEN",
            "access_token",
        ),
    )
