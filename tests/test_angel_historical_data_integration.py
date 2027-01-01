"""Application data-layer integration tests for Angel One historical candles."""

import sqlite3
import tempfile
import unittest
from datetime import date
from pathlib import Path

from core.market_data_processor import MarketDataProcessor
from providers.angel_historical_data_provider import (
    AngelOneHistoricalDataProvider,
)
from providers.symbol_resolver import SymbolResolver
from repositories.stock_repository import StockRepository


class _FakeSmartApi:
    def __init__(self, rows):
        self.rows = rows
        self.requests = []

    def getCandleData(self, request):
        self.requests.append(dict(request))
        return {"status": True, "data": self.rows}


class _FakeAngelClient:
    def __init__(self, api):
        self.api = api

    def is_connected(self):
        return True

    def get_client(self):
        return self.api


class AngelHistoricalApplicationIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.database_path = Path(self.temp_dir.name) / "stocks.db"
        connection = sqlite3.connect(self.database_path)
        connection.execute(
            """
            CREATE TABLE tradefriend_stocmaster (
                symbol TEXT PRIMARY KEY,
                symbol_name TEXT,
                symbolnameltp TEXT,
                token TEXT,
                is_active INTEGER,
                is_nifty500 INTEGER
            )
            """
        )
        connection.executemany(
            """
            INSERT INTO tradefriend_stocmaster (
                symbol, symbol_name, symbolnameltp, token,
                is_active, is_nifty500
            )
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                ("RELIANCE-EQ", "Reliance", "RELIANCE_EQ", "2885", 1, 1),
                ("NOT-NIFTY-EQ", "Other", "OTHER_EQ", "999", 1, 0),
                ("INACTIVE-EQ", "Inactive", "INACTIVE_EQ", "998", 0, 1),
            ),
        )
        connection.commit()
        connection.close()

        self.stock_repository = StockRepository(
            self.database_path,
            read_only=True,
        )
        self.symbol_resolver = SymbolResolver(self.stock_repository)

    def tearDown(self):
        self.symbol_resolver.close()
        self.stock_repository.close()
        self.temp_dir.cleanup()

    def test_nifty500_records_flow_through_resolver_provider_and_data_layer(self):
        stocks = self.stock_repository.get_active_nifty500_symbols()
        self.assertEqual(
            [stock["symbol"] for stock in stocks],
            ["RELIANCE-EQ"],
        )
        stock = stocks[0]

        api = _FakeSmartApi([
            [
                "2026-12-30T09:15:00+05:30",
                100,
                103,
                99,
                102,
                800,
            ],
        ])
        provider = AngelOneHistoricalDataProvider(
            angel_client=_FakeAngelClient(api),
            symbol_resolver=self.symbol_resolver,
        )
        processor = MarketDataProcessor(provider, self.symbol_resolver)

        candles = processor.fetch_historical_candles(
            stock,
            "FIVE_MINUTE",
            date(2026, 12, 30),
            date(2026, 12, 30),
        )

        self.assertEqual(
            api.requests[0],
            {
                "exchange": "NSE",
                "symboltoken": "2885",
                "interval": "FIVE_MINUTE",
                "fromdate": "2026-12-30 00:00",
                "todate": "2026-12-30 23:59",
            },
        )
        self.assertEqual(
            candles,
            [{
                "timestamp": "2026-12-30T09:15:00+05:30",
                "open": 100.0,
                "high": 103.0,
                "low": 99.0,
                "close": 102.0,
                "volume": 800.0,
            }],
        )

    def test_daily_candles_use_same_repository_and_normalization_path(self):
        stock = self.stock_repository.get_active_nifty500_symbols()[0]
        api = _FakeSmartApi([
            [
                "2026-12-30T00:00:00+05:30",
                100,
                103,
                99,
                102,
                800,
            ],
        ])
        provider = AngelOneHistoricalDataProvider(
            angel_client=_FakeAngelClient(api),
            symbol_resolver=self.symbol_resolver,
        )
        processor = MarketDataProcessor(provider, self.symbol_resolver)

        candles = processor.fetch_historical_candles(
            stock,
            "ONE_DAY",
            date(2026, 12, 30),
            date(2026, 12, 30),
        )

        self.assertEqual(api.requests[0]["symboltoken"], stock["token"])
        self.assertEqual(api.requests[0]["interval"], "ONE_DAY")
        self.assertEqual(candles[0]["timestamp"], "2026-12-30")

    def test_nifty500_record_with_invalid_token_fails_before_api_call(self):
        stock = self.stock_repository.get_active_nifty500_symbols()[0]
        stock["token"] = ""
        api = _FakeSmartApi([])
        provider = AngelOneHistoricalDataProvider(
            angel_client=_FakeAngelClient(api),
            symbol_resolver=self.symbol_resolver,
        )
        processor = MarketDataProcessor(provider, self.symbol_resolver)

        with self.assertRaisesRegex(RuntimeError, "stock token"):
            processor.fetch_historical_candles(
                stock,
                "ONE_DAY",
                date(2026, 12, 30),
                date(2026, 12, 30),
            )
        self.assertEqual(api.requests, [])


if __name__ == "__main__":
    unittest.main()
