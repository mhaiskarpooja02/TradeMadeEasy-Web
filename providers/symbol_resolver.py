
from repositories.stock_repository import StockRepository
from utils.logger import get_logger


logger = get_logger(__name__)


class SymbolResolver:

    def __init__(self, stock_repo=None):
        self.stock_repo = stock_repo or StockRepository()
        self._owns_repository = stock_repo is None

    def resolve(self, symbol):
        if not symbol:
            return None

        symbol = str(symbol).strip().upper()

        if not symbol:
            return None

        candidates = [symbol]

        if not symbol.endswith("-EQ"):
            candidates.append(f"{symbol}-EQ")

        for candidate in candidates:
            record = self.stock_repo.get_active_symbol(candidate)

            if record:
                return {
                    "symbol": record["symbol"],
                    "trading_symbol": record["symbol"],
                    "symbol_name": record["symbol_name"],
                    "symbol_token": str(record["token"]),
                    "exchange": "NSE",
                    "segment": "NSE",
                }

        logger.warning("Active stock symbol not found: %s", symbol)
        return None

    def resolve_many(self, symbols):
        results = {}

        for symbol in symbols:
            resolved = self.resolve(symbol)

            if resolved:
                results[symbol] = resolved

        return results

    def close(self):
        if self._owns_repository:
            self.stock_repo.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.close()
