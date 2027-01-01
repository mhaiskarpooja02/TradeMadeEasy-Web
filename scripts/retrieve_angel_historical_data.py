"""Retrieve and validate a small read-only set of Angel One NSE candles."""

import json
import logging
import math
import os
import re
import sys
import time
from contextlib import redirect_stderr, redirect_stdout
from datetime import date, datetime, timedelta, timezone
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

logging.disable(logging.CRITICAL)

from config import trading_config
from providers.angel_client import AngelOneClient
from providers.angel_historical_data_provider import (
    AngelOneHistoricalDataProvider,
)
from providers.symbol_resolver import SymbolResolver
from core.market_data_processor import MarketDataProcessor
from repositories.stock_repository import StockRepository


IST = timezone(timedelta(hours=5, minutes=30))
SYMBOLS = (
    "RELIANCE-EQ",
    "TCS-EQ",
    "INFY-EQ",
    "ICICIBANK-EQ",
    "SBIN-EQ",
)
REQUEST_DELAY_SECONDS = 1.0


def _date_windows():
    now = datetime.now(IST)
    end_date = now.date() - timedelta(days=1)
    while end_date.weekday() >= 5:
        end_date -= timedelta(days=1)
    return {
        "ONE_DAY": (
            end_date - timedelta(days=30),
            end_date,
        ),
        "FIVE_MINUTE": (
            end_date - timedelta(days=5),
            end_date,
        ),
    }


def _safe_error(error, credentials=None):
    message = str(error or "").strip()
    if credentials is not None:
        for name in (
            "api_key",
            "client_id",
            "pin",
            "totp_secret",
            "access_token",
        ):
            value = getattr(credentials, name, None)
            if isinstance(value, str) and value:
                message = message.replace(value, "<redacted>")
    message = re.sub(
        r"(?i)((?:jwt|refresh|feed|access)[-_ ]?)?token\s*[:=]\s*[^,\s;]+",
        r"\1=<redacted>",
        message,
    )
    message = re.sub(
        r"(?i)(api[_ -]?key|client[_ -]?(?:code|id)|password|pin|totp|session)\s*[:=]\s*[^,\s;]+",
        r"\1=<redacted>",
        message,
    )
    return message[:300]


def _validate_candles(candles, start_date, end_date):
    timestamps = [
        datetime.fromisoformat(candle["timestamp"])
        for candle in candles
    ]
    required_fields = ("open", "high", "low", "close", "volume")
    missing_values = sum(
        any(candle.get(field) is None for field in required_fields)
        for candle in candles
    )
    invalid_ohlc = sum(
        not (
            candle["high"] >= candle["open"]
            and candle["high"] >= candle["close"]
            and candle["low"] <= candle["open"]
            and candle["low"] <= candle["close"]
            and candle["high"] >= candle["low"]
        )
        for candle in candles
        if not any(
            candle.get(field) is None
            for field in ("open", "high", "low", "close")
        )
    )
    invalid_volume = sum(
        isinstance(candle.get("volume"), bool)
        or not isinstance(candle.get("volume"), (int, float))
        or not math.isfinite(candle["volume"])
        or candle["volume"] < 0
        or not float(candle["volume"]).is_integer()
        for candle in candles
    )
    out_of_range = sum(
        not (start_date <= timestamp.date() <= end_date)
        for timestamp in timestamps
    )

    return {
        "ordered": all(
            left <= right
            for left, right in zip(timestamps, timestamps[1:])
        ),
        "duplicate_timestamps": len(timestamps) - len(set(timestamps)),
        "missing_values": missing_values,
        "invalid_ohlc": invalid_ohlc,
        "invalid_volume": invalid_volume,
        "out_of_range": out_of_range,
        "first_timestamp": candles[0]["timestamp"] if candles else None,
        "last_timestamp": candles[-1]["timestamp"] if candles else None,
    }


def _format_result(result):
    summary = (
        f"{result['symbol']} {result['interval']}: {result['status']}; "
        f"candles={len(result['candles'])}"
    )
    if result.get("error"):
        return f"{summary}; error={result['error']}"
    quality = result.get("quality") or {}
    return (
        f"{summary}; first={quality.get('first_timestamp') or 'N/A'}; "
        f"last={quality.get('last_timestamp') or 'N/A'}; "
        f"ordered={quality.get('ordered')}; "
        f"duplicates={quality.get('duplicate_timestamps')}; "
        f"missing={quality.get('missing_values')}; "
        f"invalid_ohlc={quality.get('invalid_ohlc')}; "
        f"invalid_volume={quality.get('invalid_volume')}; "
        f"out_of_range={quality.get('out_of_range')}"
    )


def _write_outputs(payload, output_dir):
    output_dir.mkdir(parents=True, exist_ok=True)
    run_stamp = datetime.now(IST).strftime("%Y%m%d_%H%M%S")
    data_path = output_dir / f"angel_one_historical_data_{run_stamp}.json"
    report_path = output_dir / "angel_one_historical_data_validation.txt"

    data_path.write_text(
        json.dumps(payload, indent=2, ensure_ascii=True) + "\n",
        encoding="utf-8",
    )
    report_lines = [
        "Angel One Historical Data Validation",
        f"Run time (IST): {payload['retrieved_at']}",
        f"Data file: {data_path}",
        f"Authentication: {payload['authentication']}",
        "Active Nifty 500 records: "
        f"{payload['nifty500_universe_count']}",
        f"Session cleanup: {payload['session_cleanup']}",
        "",
        "Symbol mapping (instrument tokens withheld):",
    ]
    for symbol, mapping in payload["symbol_mappings"].items():
        report_lines.append(
            f"- {symbol}: {mapping['status']}"
            + (
                f" as {mapping['trading_symbol']} on {mapping['exchange']}"
                if mapping.get("trading_symbol")
                else f" ({mapping.get('error')})"
            )
        )
    report_lines.extend(("", "Retrieval results:"))
    report_lines.extend(
        f"- {_format_result(result)}"
        for result in payload["results"]
    )
    report_lines.extend(
        (
            "",
            "No order operations or trading workflows were invoked.",
            "Trading flags: "
            f"PAPER_TRADE={payload['trading_flags']['PAPER_TRADE']}, "
            "LIVE_TRADING_ENABLED="
            f"{payload['trading_flags']['LIVE_TRADING_ENABLED']}, "
            "ENABLE_ADVANCED_POSITION_MANAGEMENT="
            f"{payload['trading_flags']['ENABLE_ADVANCED_POSITION_MANAGEMENT']}",
        )
    )
    report_path.write_text(
        "\n".join(report_lines) + "\n",
        encoding="utf-8",
    )
    return data_path, report_path


def run():
    output_dir = ROOT / "reports" / "output"
    windows = _date_windows()
    client = AngelOneClient()
    stock_repository = StockRepository(read_only=True)
    resolver = SymbolResolver(stock_repository)
    provider = AngelOneHistoricalDataProvider(
        angel_client=client,
        symbol_resolver=resolver,
    )
    market_data_processor = MarketDataProcessor(provider, resolver)

    payload = {
        "retrieved_at": datetime.now(IST).isoformat(),
        "request_windows": {
            interval: {
                "start_date": start.isoformat(),
                "end_date": end.isoformat(),
            }
            for interval, (start, end) in windows.items()
        },
        "authentication": "NOT_ATTEMPTED",
        "session_cleanup": "NOT_REQUIRED",
        "nifty500_universe_count": None,
        "symbol_mappings": {},
        "results": [],
        "trading_flags": {
            "PAPER_TRADE": trading_config.PAPER_TRADE,
            "LIVE_TRADING_ENABLED": trading_config.LIVE_TRADING_ENABLED,
            "ENABLE_ADVANCED_POSITION_MANAGEMENT":
                trading_config.ENABLE_ADVANCED_POSITION_MANAGEMENT,
        },
    }

    try:
        nifty500_records = (
            stock_repository.get_active_nifty500_symbols()
        )
        payload["nifty500_universe_count"] = len(nifty500_records)
        records_by_symbol = {
            str(record.get("symbol") or "").strip().upper(): record
            for record in nifty500_records
            if record.get("symbol")
        }

        for symbol in SYMBOLS:
            try:
                stock_record = records_by_symbol.get(symbol)
                if stock_record is None:
                    raise RuntimeError(
                        "Symbol is not an active Nifty 500 stock."
                    )
                resolved = resolver.resolve(symbol)
                if not resolved:
                    raise RuntimeError(
                        "No active stock-master mapping was found."
                    )
                database_token = str(
                    stock_record.get("token") or ""
                ).strip()
                if (
                    not database_token.isdigit()
                    or resolved["symbol_token"] != database_token
                ):
                    raise RuntimeError(
                        "Nifty 500 stock token does not match the "
                        "symbol resolver mapping."
                    )
                payload["symbol_mappings"][symbol] = {
                    "status": "RESOLVED",
                    "source": "active Nifty 500 stock-master record",
                    "trading_symbol": (
                        resolved.get("trading_symbol")
                        or resolved.get("symbol")
                    ),
                    "exchange": resolved.get("exchange"),
                }
                payload["symbol_mappings"][symbol]["_stock_record"] = (
                    stock_record
                )
            except Exception as exc:
                payload["symbol_mappings"][symbol] = {
                    "status": "FAILED",
                    "error": _safe_error(exc, client.credentials),
                }

        if any(
            mapping["status"] == "RESOLVED"
            for mapping in payload["symbol_mappings"].values()
        ):
            try:
                with open(os.devnull, "w", encoding="utf-8") as sink:
                    with redirect_stdout(sink), redirect_stderr(sink):
                        client.login()
            except Exception as exc:
                payload["authentication"] = (
                    f"FAILED ({type(exc).__name__}: "
                    f"{_safe_error(exc, client.credentials)})"
                )
            else:
                payload["authentication"] = (
                    "SUCCEEDED; session details withheld"
                )

        request_number = 0
        for symbol in SYMBOLS:
            for interval, (start_date, end_date) in windows.items():
                mapping = payload["symbol_mappings"][symbol]
                result = {
                    "symbol": symbol,
                    "exchange": "NSE",
                    "interval": interval,
                    "start_date": start_date.isoformat(),
                    "end_date": end_date.isoformat(),
                    "status": "NOT_ATTEMPTED",
                    "error": None,
                    "quality": None,
                    "candles": [],
                }
                if mapping["status"] != "RESOLVED":
                    result["status"] = "FAILED_MAPPING"
                    result["error"] = mapping["error"]
                elif not client.is_connected():
                    result["status"] = "NOT_ATTEMPTED"
                    result["error"] = (
                        "Angel One login did not establish a connected session."
                    )
                else:
                    if request_number:
                        time.sleep(REQUEST_DELAY_SECONDS)
                    request_number += 1
                    try:
                        with open(os.devnull, "w", encoding="utf-8") as sink:
                            with redirect_stdout(sink), redirect_stderr(sink):
                                candles = market_data_processor.fetch_historical_candles(
                                    mapping["_stock_record"],
                                    interval=interval,
                                    from_date=start_date,
                                    to_date=end_date,
                                )
                        result["candles"] = candles
                        result["quality"] = _validate_candles(
                            candles,
                            start_date,
                            end_date,
                        )
                        if not candles:
                            result["status"] = "SUCCESS_EMPTY_NO_TRADING_CANDLES"
                        else:
                            quality = result["quality"]
                            result["status"] = (
                                "SUCCESS"
                                if quality["ordered"]
                                and quality["duplicate_timestamps"] == 0
                                and quality["missing_values"] == 0
                                and quality["invalid_ohlc"] == 0
                                and quality["invalid_volume"] == 0
                                and quality["out_of_range"] == 0
                                else "SUCCESS_INVALID_DATA_QUALITY"
                            )
                    except Exception as exc:
                        result["status"] = "FAILED_API"
                        result["error"] = (
                            f"{type(exc).__name__}: "
                            f"{_safe_error(exc, client.credentials)}"
                        )
                payload["results"].append(result)

        for mapping in payload["symbol_mappings"].values():
            mapping.pop("_stock_record", None)

        if client.is_connected():
            try:
                with open(os.devnull, "w", encoding="utf-8") as sink:
                    with redirect_stdout(sink), redirect_stderr(sink):
                        client.logout()
            except Exception as exc:
                payload["session_cleanup"] = (
                    f"NOT_CONFIRMED ({type(exc).__name__})"
                )
            else:
                payload["session_cleanup"] = "LOGOUT_CONFIRMED"
    finally:
        provider.close()
        resolver.close()

    data_path, report_path = _write_outputs(payload, output_dir)
    print(f"Saved actual candle data/results: {data_path}")
    print(f"Saved validation report: {report_path}")
    print(f"Authentication: {payload['authentication']}")
    print(
        "Active Nifty 500 records:",
        payload["nifty500_universe_count"],
    )
    for mapping_symbol, mapping in payload["symbol_mappings"].items():
        print(
            f"MAPPING {mapping_symbol}: {mapping['status']}"
            + (
                f" as {mapping['trading_symbol']} on {mapping['exchange']}"
                if mapping.get("trading_symbol")
                else f" ({mapping.get('error')})"
            )
        )
    for result in payload["results"]:
        print(_format_result(result))
        if result["candles"]:
            print(
                json.dumps(
                    result["candles"],
                    indent=2,
                    ensure_ascii=True,
                )
            )
    print(f"Session cleanup: {payload['session_cleanup']}")
    print(
        "Trading flags: "
        f"PAPER_TRADE={payload['trading_flags']['PAPER_TRADE']}, "
        f"LIVE_TRADING_ENABLED="
        f"{payload['trading_flags']['LIVE_TRADING_ENABLED']}, "
        "ENABLE_ADVANCED_POSITION_MANAGEMENT="
        f"{payload['trading_flags']['ENABLE_ADVANCED_POSITION_MANAGEMENT']}"
    )
    successful = sum(
        result["status"] in (
            "SUCCESS",
            "SUCCESS_EMPTY_NO_TRADING_CANDLES",
        )
        for result in payload["results"]
    )
    failures = len(payload["results"]) - successful
    print(
        f"SUMMARY requested={len(payload['results'])} "
        f"succeeded={successful} failed={failures}"
    )
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(run())
