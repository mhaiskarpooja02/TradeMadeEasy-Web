
import asyncio
import math
import threading
from datetime import datetime
from urllib.parse import quote

from niftyterminal.api.stocks import QUOTE_SYMBOL_DATA_URL, afetch

from utils.logger import get_logger


logger = get_logger(__name__)


class QuoteIdentityError(RuntimeError):
    def __init__(self, message, requested_symbol, response_symbol=None):
        super().__init__(message)
        self.requested_symbol = requested_symbol
        self.response_symbol = response_symbol


class NSEQuoteProvider:
    """NSE quote provider using a persistent event loop."""

    _loop = None
    _thread = None
    _ready = threading.Event()
    _startup_lock = threading.Lock()

    def __init__(self):
        self.source = "NIFTYTERMINAL_NSE"

    @staticmethod
    def _normalize_symbol(symbol):
        normalized = str(symbol or "").strip().upper()

        for suffix in ("-EQ", "_EQ"):
            if normalized.endswith(suffix):
                normalized = normalized[:-len(suffix)].strip()
                break

        return normalized

    @classmethod
    def _start_event_loop(cls):
        """Create one background event loop shared by all instances."""

        with cls._startup_lock:

            if cls._loop is not None and cls._loop.is_running():
                return cls._loop

            cls._ready.clear()

            def run_loop():
                loop = asyncio.new_event_loop()
                asyncio.set_event_loop(loop)

                cls._loop = loop
                cls._ready.set()

                loop.run_forever()

            cls._thread = threading.Thread(
                target=run_loop,
                name="NSEQuoteEventLoop",
                daemon=True,
            )

            cls._thread.start()

        if not cls._ready.wait(timeout=10):
            raise RuntimeError(
                "NSE quote event loop failed to start."
            )

        if cls._loop is None or not cls._loop.is_running():
            raise RuntimeError(
                "NSE quote event loop is not running."
            )

        return cls._loop

    @classmethod
    async def _fetch_quote_payload(cls, symbol):
        """Return the raw NSE symbol-data response without symbol fallback."""

        url = (
            f"{QUOTE_SYMBOL_DATA_URL}?functionName=getSymbolData"
            f"&marketType=N&series=EQ&symbol={quote(symbol)}"
        )
        return await afetch(url)

    @classmethod
    def _fetch_quote(cls, symbol):
        """Execute raw quote requests on the persistent event loop."""

        loop = cls._start_event_loop()

        future = asyncio.run_coroutine_threadsafe(
            cls._fetch_quote_payload(symbol),
            loop,
        )

        return future.result()

    def get_ltp(self, exchange, trading_symbol, symbol_token=None):
        if str(exchange).upper() != "NSE":
            raise ValueError(
                f"Unsupported exchange for NSE quote provider: {exchange}"
            )

        symbol = str(trading_symbol).strip().upper()

        if not symbol:
            raise ValueError("Trading symbol cannot be empty.")

        quote_symbol = self._normalize_symbol(symbol)

        if not quote_symbol or quote_symbol == "UNKNOWN":
            raise ValueError("Trading symbol cannot be verified.")

        try:
            response = self._fetch_quote(quote_symbol)

            if not isinstance(response, dict):
                raise RuntimeError("Invalid NSE quote response.")

            equity_data = response.get("equityResponse") or []
            if not isinstance(equity_data, list) or not equity_data:
                raise RuntimeError("NSE quote response has no equity data.")

            quote_data = equity_data[0]
            if not isinstance(quote_data, dict):
                raise RuntimeError("Invalid NSE equity quote data.")

            meta_data = quote_data.get("metaData")
            if not isinstance(meta_data, dict) or "symbol" not in meta_data:
                raise QuoteIdentityError(
                    "NSE quote response has no explicit upstream symbol.",
                    quote_symbol,
                )

            response_symbol = str(meta_data.get("symbol") or "").strip().upper()
            normalized_response_symbol = self._normalize_symbol(
                response_symbol
            )

            if (
                not normalized_response_symbol
                or normalized_response_symbol == "UNKNOWN"
                or normalized_response_symbol != quote_symbol
            ):
                raise QuoteIdentityError(
                    f"Quote symbol mismatch: requested {quote_symbol}, "
                    f"received {response_symbol or 'EMPTY'}.",
                    quote_symbol,
                    response_symbol or None,
                )

            order_book = quote_data.get("orderBook") or {}
            if not isinstance(order_book, dict):
                raise RuntimeError("Invalid NSE quote order-book data.")

            ltp = float(
                order_book.get("lastPrice", meta_data.get("closePrice", 0))
                or 0
            )

            if not math.isfinite(ltp) or ltp <= 0:
                raise RuntimeError(
                    f"Invalid LTP received for {quote_symbol}: {ltp}"
                )

            result = {
                "ltp": ltp,
                "symbol": symbol,
                "response_symbol": response_symbol,
                "source": self.source,
                "retrieved_at": datetime.now().astimezone().isoformat(),
                "exchange_timestamp": (
                    response.get("lastUpdateTime")
                    or response.get("timestamp")
                    or order_book.get("lastUpdateTime")
                ),
            }

            logger.info(
                "NSE quote received: %s | Quote symbol: %s | LTP: %.2f",
                symbol,
                response_symbol,
                ltp,
            )

            return result

        except Exception:
            logger.exception(
                "NSE quote request failed for %s",
                symbol,
            )
            raise
