"""Mocked regression tests for the read-only Angel One history provider."""

import unittest
import sqlite3
import tempfile
from pathlib import Path

from providers.angel_historical_data_provider import (
    AngelOneAuthenticationError,
    AngelOneHistoricalDataError,
    AngelOneHistoricalDataProvider,
    AngelOneRateLimitError,
    InvalidHistoricalResponseError,
    InvalidInstrumentMappingError,
)
from repositories.stock_repository import StockRepository


class _FakeSmartApi:
    def __init__(self, response=None, error=None):
        self.response = response
        self.error = error
        self.requests = []
        self.order_calls = 0

    def getCandleData(self, request):
        self.requests.append(dict(request))
        if self.error:
            raise self.error
        return self.response

    def placeOrderFullResponse(self, _request):
        self.order_calls += 1
        raise AssertionError("Historical retrieval must not place orders.")


class _HttpStatusError(RuntimeError):
    def __init__(self, status_code):
        super().__init__("upstream rejected request")
        self.status_code = status_code


class _FakeAngelClient:
    def __init__(self, api, connected=True):
        self.api = api
        self.connected = connected
        self.login_calls = 0

    def is_connected(self):
        return self.connected

    def login(self):
        self.login_calls += 1
        self.connected = True

    def get_client(self):
        if not self.connected:
            raise RuntimeError("Fake session is not connected.")
        return self.api


class _FakeSymbolResolver:
    def __init__(self, mapping=None):
        self.mapping = mapping or {
            "symbol": "RELIANCE-EQ",
            "trading_symbol": "RELIANCE-EQ",
            "symbol_token": "2885",
            "exchange": "NSE",
        }
        self.calls = []

    def resolve(self, symbol):
        self.calls.append(symbol)
        return dict(self.mapping) if self.mapping is not None else None


def _provider(response=None, error=None, mapping=None, connected=True):
    api = _FakeSmartApi(response=response, error=error)
    angel_client = _FakeAngelClient(api, connected=connected)
    resolver = _FakeSymbolResolver(mapping)
    provider = AngelOneHistoricalDataProvider(
        angel_client=angel_client,
        symbol_resolver=resolver,
    )
    return provider, api, angel_client, resolver


class AngelOneHistoricalDataProviderTests(unittest.TestCase):
    def test_success_resolves_symbol_and_normalizes_candle(self):
        provider, api, client, resolver = _provider(
            response={
                "status": True,
                "data": [[
                    "2026-12-30T09:15:00+05:30",
                    "100.0",
                    "103.0",
                    "99.5",
                    "102.0",
                    "1200",
                ]],
            },
            connected=False,
        )

        candles = provider.get_historical_data(
            "RELIANCE",
            "ONE_DAY",
            "2026-12-30",
            "2026-12-30",
        )

        self.assertEqual(resolver.calls, ["RELIANCE"])
        self.assertEqual(client.login_calls, 1)
        self.assertEqual(
            candles,
            [{
                "symbol": "RELIANCE-EQ",
                "exchange": "NSE",
                "timestamp": "2026-12-30T09:15:00+05:30",
                "open": 100.0,
                "high": 103.0,
                "low": 99.5,
                "close": 102.0,
                "volume": 1200,
            }],
        )
        self.assertEqual(api.requests[0]["symboltoken"], "2885")
        self.assertEqual(api.requests[0]["exchange"], "NSE")
        self.assertEqual(api.order_calls, 0)

    def test_daily_and_five_minute_interval_mapping(self):
        for interval, expected in (
            ("daily", "ONE_DAY"),
            ("5-minute", "FIVE_MINUTE"),
        ):
            with self.subTest(interval=interval):
                provider, api, _, _ = _provider(
                    response={"status": True, "data": []}
                )
                self.assertEqual(
                    provider.get_historical_data(
                        "RELIANCE-EQ",
                        interval,
                        "2026-12-30",
                        "2026-12-31",
                    ),
                    [],
                )
                self.assertEqual(api.requests[0]["interval"], expected)
                self.assertEqual(
                    api.requests[0]["fromdate"],
                    "2026-12-30 00:00",
                )
                self.assertEqual(
                    api.requests[0]["todate"],
                    "2026-12-31 23:59",
                )

    def test_successful_empty_response_is_distinct_from_api_failure(self):
        provider, _, _, _ = _provider(
            response={"status": True, "data": []}
        )
        self.assertEqual(
            provider.get_historical_data(
                "RELIANCE-EQ",
                "ONE_DAY",
                "2026-12-30",
                "2026-12-31",
            ),
            [],
        )

    def test_invalid_response_structures_are_rejected(self):
        invalid_responses = (
            None,
            {"status": True, "data": None},
            {"status": True, "data": [{"timestamp": "2026-12-30"}]},
        )
        for response in invalid_responses:
            with self.subTest(response=response):
                provider, _, _, _ = _provider(response=response)
                with self.assertRaises(InvalidHistoricalResponseError):
                    provider.get_historical_data(
                        "RELIANCE-EQ",
                        "ONE_DAY",
                        "2026-12-30",
                        "2026-12-31",
                    )

    def test_duplicate_candles_are_removed_and_results_are_ordered(self):
        later = [
            "2026-12-30T09:20:00+05:30",
            101,
            104,
            100,
            103,
            900,
        ]
        earlier = [
            "2026-12-30T09:15:00+05:30",
            100,
            103,
            99,
            102,
            800,
        ]
        equivalent_utc = list(earlier)
        equivalent_utc[0] = "2026-12-30T03:45:00Z"
        provider, _, _, _ = _provider(
            response={
                "status": True,
                "data": [later, earlier, list(earlier), equivalent_utc],
            }
        )

        candles = provider.get_historical_data(
            "RELIANCE-EQ",
            "FIVE_MINUTE",
            "2026-12-30",
            "2026-12-30",
        )

        self.assertEqual(len(candles), 2)
        self.assertLess(candles[0]["timestamp"], candles[1]["timestamp"])

    def test_conflicting_duplicate_candles_are_rejected(self):
        row = [
            "2026-12-30T09:15:00+05:30",
            100,
            103,
            99,
            102,
            800,
        ]
        conflicting = list(row)
        conflicting[1] = 101
        provider, _, _, _ = _provider(
            response={"status": True, "data": [row, conflicting]}
        )

        with self.assertRaises(InvalidHistoricalResponseError):
            provider.get_historical_data(
                "RELIANCE-EQ",
                "FIVE_MINUTE",
                "2026-12-30",
                "2026-12-30",
            )

    def test_invalid_ohlc_volume_and_out_of_range_candles_are_rejected(self):
        invalid_rows = (
            [
                "2026-12-30T09:15:00+05:30",
                100,
                101,
                99,
                102,
                800,
            ],
            [
                "2026-12-30T09:15:00+05:30",
                100,
                103,
                99,
                102,
                -1,
            ],
            [
                "2027-01-01T09:15:00+05:30",
                100,
                103,
                99,
                102,
                800,
            ],
        )
        for row in invalid_rows:
            with self.subTest(row=row):
                provider, _, _, _ = _provider(
                    response={"status": True, "data": [row]}
                )
                with self.assertRaises(InvalidHistoricalResponseError):
                    provider.get_historical_data(
                        "RELIANCE-EQ",
                        "ONE_DAY",
                        "2026-12-30",
                        "2026-12-30",
                    )

    def test_invalid_symbol_mapping_stops_before_api_request(self):
        mapping = {
            "symbol": "TCS-EQ",
            "trading_symbol": "TCS-EQ",
            "symbol_token": "11536",
            "exchange": "NSE",
        }
        provider, api, _, _ = _provider(
            response={"status": True, "data": []},
            mapping=mapping,
        )

        with self.assertRaises(InvalidInstrumentMappingError):
            provider.get_historical_data(
                "RELIANCE-EQ",
                "ONE_DAY",
                "2026-12-30",
                "2026-12-31",
            )
        self.assertEqual(api.requests, [])

    def test_api_rate_limit_exceptions_and_auth_expiry_are_explicit(self):
        for response, error, expected in (
            (
                {"status": False, "message": "Rate limit exceeded"},
                None,
                AngelOneRateLimitError,
            ),
            (
                None,
                RuntimeError("Too many requests"),
                AngelOneRateLimitError,
            ),
            (
                None,
                _HttpStatusError(429),
                AngelOneRateLimitError,
            ),
            (
                {"status": False, "message": "Invalid Token"},
                None,
                AngelOneAuthenticationError,
            ),
            (
                None,
                _HttpStatusError(401),
                AngelOneAuthenticationError,
            ),
            (
                None,
                ConnectionError("temporary upstream failure"),
                AngelOneHistoricalDataError,
            ),
        ):
            with self.subTest(expected=expected.__name__):
                provider, _, _, _ = _provider(
                    response=response,
                    error=error,
                )
                with self.assertRaises(expected):
                    provider.get_historical_data(
                        "RELIANCE-EQ",
                        "ONE_DAY",
                        "2026-12-30",
                        "2026-12-31",
                    )

    def test_api_error_detail_is_useful_without_exposing_tokens(self):
        provider, _, _, _ = _provider(
            response={
                "status": False,
                "message": "Invalid Token; access_token=never-report-this",
            }
        )

        with self.assertRaises(AngelOneAuthenticationError) as raised:
            provider.get_historical_data(
                "RELIANCE-EQ",
                "ONE_DAY",
                "2026-12-30",
                "2026-12-31",
            )

        self.assertIn("Invalid Token", str(raised.exception))
        self.assertNotIn("never-report-this", str(raised.exception))

    def test_invalid_request_dates_and_intervals_are_rejected(self):
        provider, api, _, _ = _provider(
            response={"status": True, "data": []}
        )

        with self.assertRaises(ValueError):
            provider.get_historical_data(
                "RELIANCE-EQ",
                "ONE_DAY",
                "2026-12-31",
                "2026-12-30",
            )
        with self.assertRaises(ValueError):
            provider.get_historical_data(
                "RELIANCE-EQ",
                "ONE_HOUR",
                "2026-12-30",
                "2026-12-31",
            )
        self.assertEqual(api.requests, [])

    def test_read_only_stock_repository_does_not_migrate_schema(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "stock_master.db"
            connection = sqlite3.connect(db_path)
            connection.execute(
                """
                CREATE TABLE tradefriend_stocmaster (
                    symbol TEXT,
                    symbol_name TEXT,
                    symbolnameltp TEXT,
                    token TEXT,
                    is_active INTEGER
                )
                """
            )
            connection.commit()
            connection.close()

            repository = StockRepository(db_path, read_only=True)
            try:
                columns = {
                    row[1]
                    for row in repository.connection.execute(
                        "PRAGMA table_info(tradefriend_stocmaster)"
                    )
                }
                self.assertNotIn("is_nifty500", columns)
                with self.assertRaises(sqlite3.OperationalError):
                    repository.connection.execute(
                        "ALTER TABLE tradefriend_stocmaster "
                        "ADD COLUMN unexpected INTEGER"
                    )
            finally:
                repository.close()


if __name__ == "__main__":
    unittest.main()
