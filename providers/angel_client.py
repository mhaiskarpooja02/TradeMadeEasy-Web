
import pyotp

from config.broker_config import load_angel_one_credentials
from utils.logger import get_logger

logger = get_logger(__name__)


class AngelOneClient:

    def __init__(self, credentials=None):
        self.credentials = credentials or load_angel_one_credentials()
        self.client = None
        self.profile = None
        self.connected = False

    def login(self):
        if self.connected:
            return self.profile

        self.credentials.validate_for_login()
        # SmartApi imports SmartConnect and may perform environment/network
        # discovery during import. Keep that broker dependency lazy so PAPER
        # modules and scheduler imports remain completely offline.
        from SmartApi import SmartConnect

        self.client = SmartConnect(api_key=self.credentials.api_key)

        try:
            totp = pyotp.TOTP(self.credentials.totp_secret).now()

            response = self.client.generateSession(
                self.credentials.client_id,
                self.credentials.pin,
                totp,
            )

            if not isinstance(response, dict) or not response.get("status"):
                message = (
                    response.get("message", "Angel One login failed")
                    if isinstance(response, dict)
                    else "Invalid Angel One login response"
                )
                raise RuntimeError(message)

            data = response.get("data") or {}

            if not data.get("jwtToken"):
                raise RuntimeError(
                    "Angel One login succeeded without an access token."
                )

            self.profile = {
                key: value
                for key, value in data.items()
                if key not in ("jwtToken", "refreshToken", "feedToken")
            }

            self.connected = True
            logger.info("Angel One login successful")
            return self.profile

        except Exception:
            self.client = None
            self.profile = None
            self.connected = False
            logger.exception("Angel One login failed")
            raise

    def is_connected(self):
        return self.connected and self.client is not None

    def get_client(self):
        if not self.is_connected():
            raise RuntimeError("Angel One session is not connected.")

        return self.client

    def place_order(self, order_params):
        if not isinstance(order_params, dict) or not order_params:
            raise ValueError("Valid Angel One order parameters are required.")

        client = self.get_client()

        response = client.placeOrderFullResponse(dict(order_params))

        if not isinstance(response, dict) or not response.get("status"):
            message = (
                response.get("message", "Angel One order placement failed")
                if isinstance(response, dict)
                else "Invalid Angel One order response"
            )
            raise RuntimeError(message)

        data = response.get("data") or {}

        if not data.get("orderid"):
            raise RuntimeError(
                "Angel One response did not contain a broker order ID."
            )

        logger.info(
            "Angel One accepted order. Broker order ID: %s",
            data["orderid"],
        )

        return response

    def logout(self):
        if not self.is_connected():
            return False

        try:
            response = self.client.terminateSession(
                self.credentials.client_id
            )

            if not response or not response.get("status"):
                raise RuntimeError("Angel One logout was not confirmed.")

            logger.info("Angel One logout successful")
            return True

        finally:
            self.client = None
            self.profile = None
            self.connected = False
