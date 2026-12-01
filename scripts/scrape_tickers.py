"""Scrape daily prices for US-listed tickers (ETFs, stocks).

The dashboard needs current prices for tickers like EWZ, SPY, AAPL etc. so it
can show them in ARS once converted via CCL. Yahoo blocks anonymous CORS calls
from browsers, but it responds fine to server-side requests, so we fetch here
on a daily schedule and commit a small JSON that the dashboard reads directly.

Output:
    data/tickers.json
        {
          "generated_at": "...",
          "tickers": {
            "EWZ":  {"date": "YYYY-MM-DD", "close": 31.73},
            "SPY":  {...},
            ...
          }
        }

Tickers are configured in TICKERS below. Add any ticker Martin holds as a CEDEAR
or tracks internationally.

Usage:
    python scrape_tickers.py [--output data/tickers.json]
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.request import Request, urlopen
from urllib.error import URLError, HTTPError

# Tickers we care about. Extend here as Martin adds CEDEARs to his portfolio.
TICKERS = [
    "EWZ",   # iShares MSCI Brazil ETF
    "SPY",   # S&P 500
    "QQQ",   # Nasdaq 100
    "AAPL", "MSFT", "GOOGL", "META", "AMZN", "NVDA", "TSLA",
    "KO", "DIS", "JPM", "WMT", "BRKB",
    "MELI",  # Mercado Libre
    "NU",    # Nubank
]

USER_AGENT = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
              "AppleWebKit/537.36 (KHTML, like Gecko) "
              "Chrome/130.0.0.0 Safari/537.36")

# Yahoo Finance chart endpoint — no API key, devuelve JSON con meta.regularMarketPrice
YF_URL_TMPL = (
    "https://query2.finance.yahoo.com/v8/finance/chart/{tk}"
    "?range=5d&interval=1d"
)


def fetch_last_close(ticker: str, timeout: int = 20) -> dict | None:
    """Return {"date": "YYYY-MM-DD", "close": float} for ticker, or None.

    Uses Yahoo Finance. Prefers meta.regularMarketPrice (fresh intraday),
    falls back to last non-null close in the chart.
    """
    url = YF_URL_TMPL.format(tk=ticker.upper())
    req = Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8", errors="replace"))
    except (HTTPError, URLError, TimeoutError, json.JSONDecodeError) as e:
        print(f"  {ticker}: fallo HTTP ({e})", file=sys.stderr)
        return None

    chart = payload.get("chart") or {}
    if chart.get("error"):
        err = chart["error"]
        print(f"  {ticker}: error de Yahoo ({err.get('code')} - {err.get('description')})", file=sys.stderr)
        return None
    results = chart.get("result") or []
    if not results:
        print(f"  {ticker}: Yahoo no devolvió resultados", file=sys.stderr)
        return None

    result = results[0]
    meta = result.get("meta") or {}
    close = meta.get("regularMarketPrice")

    # Date: usar regularMarketTime del meta (epoch) convertido
    ts = meta.get("regularMarketTime")
    date_str = None
    if ts:
        date_str = datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d")

    if close is None:
        # Fallback al último close del indicators.quote
        closes = ((result.get("indicators") or {}).get("quote") or [{}])[0].get("close") or []
        timestamps = result.get("timestamp") or []
        for i in range(len(closes) - 1, -1, -1):
            if closes[i] is not None:
                close = closes[i]
                if i < len(timestamps):
                    date_str = datetime.fromtimestamp(timestamps[i], tz=timezone.utc).strftime("%Y-%m-%d")
                break

    if close is None or date_str is None:
        print(f"  {ticker}: Yahoo no tiene precio utilizable", file=sys.stderr)
        return None

    try:
        close = float(close)
    except (TypeError, ValueError):
        print(f"  {ticker}: precio no numérico: {close!r}", file=sys.stderr)
        return None

    return {"date": date_str, "close": close}


def load_existing(path: Path) -> dict:
    if not path.exists():
        return {"generated_at": None, "tickers": {}}
    try:
        with path.open("r", encoding="utf-8") as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError):
        return {"generated_at": None, "tickers": {}}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Scrape US ticker prices")
    parser.add_argument(
        "--output", type=Path,
        default=Path(__file__).resolve().parent.parent / "data" / "tickers.json",
        help="Output JSON path",
    )
    args = parser.parse_args(argv)

    print(f"Fetching {len(TICKERS)} tickers from Yahoo Finance ...")
    existing = load_existing(args.output)
    tickers_data = existing.get("tickers", {})

    updated = 0
    failed: list[str] = []
    for i, tk in enumerate(TICKERS):
        # Delay entre tickers para no gatillar rate limit de Yahoo
        if i > 0:
            time.sleep(1.5)
        # Un retry con pausa larga si 429
        row = fetch_last_close(tk)
        if row is None:
            print(f"  {tk}: reintentando tras pausa...", file=sys.stderr)
            time.sleep(10)
            row = fetch_last_close(tk)
        if row is None:
            failed.append(tk)
            continue
        prev = tickers_data.get(tk, {})
        if prev.get("date") == row["date"] and prev.get("close") == row["close"]:
            print(f"  {tk}: sin cambios ({row['date']} = {row['close']})")
        else:
            print(f"  {tk}: {row['date']} = {row['close']}")
            updated += 1
        tickers_data[tk] = row

    out = {
        "source": "query2.finance.yahoo.com",
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "tickers": tickers_data,
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=2)

    print()
    print(f"OK: {len(TICKERS) - len(failed)}/{len(TICKERS)} tickers")
    print(f"Actualizados: {updated}")
    if failed:
        print(f"Fallaron: {', '.join(failed)}")
    print(f"Escrito: {args.output}")
    # Soft fail: no romper el workflow si algunos fallaron pero muchos salieron bien.
    return 0 if (len(TICKERS) - len(failed)) > 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
