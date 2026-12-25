import asyncio
import json
from datetime import datetime
from niftyterminal import get_stock_quote


async def main():
    symbols = ["RELIANCE", "TCS"]

    for attempt in range(1, 4):
        print(f"\n========== ATTEMPT {attempt} ==========")

        for symbol in symbols:
            try:
                quote = await get_stock_quote(symbol)

                result = {
                    "attempt": attempt,
                    "symbol": symbol,
                    "fetched_at": datetime.now().astimezone().isoformat(),
                    "ltp": quote.get("ltp"),
                    "open": quote.get("open"),
                    "high": quote.get("high"),
                    "low": quote.get("low"),
                    "prev_close": quote.get("prevClose"),
                    "exchange_timestamp": quote.get("lastUpdateTime"),
                }

                print(json.dumps(result, indent=2))

            except Exception as exc:
                print(f"{symbol}: {type(exc).__name__}: {exc}")

        if attempt < 3:
            await asyncio.sleep(5)


if __name__ == "__main__":
    asyncio.run(main())