"""Scrape Agrofy's livestock price page.

Pulls the three headline KPIs from https://news.agrofy.com.ar/mercado-ganadero
and appends new observations to data/hacienda.json.

KPIs scraped:
- INMAG (Mercado Agroganadero de Canuelas) — fed-steer price, daily
- Indice Ternero ROSGAN — backgrounder calf index, monthly
- PIRI ROSGAN — backgrounder reference index, monthly

The output JSON has one time series per KPI, each with (date, price_ars_kg,
pct_change). We dedup by (kpi, date) so running the scraper multiple times
per day is idempotent.

Usage:
    python scrape_hacienda.py [--output data/hacienda.json]
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from urllib.request import Request, urlopen

try:
    from bs4 import BeautifulSoup
except ImportError:
    print("ERROR: beautifulsoup4 no está instalado. pip install beautifulsoup4",
          file=sys.stderr)
    sys.exit(2)

SOURCE_URL = "https://news.agrofy.com.ar/mercado-ganadero"
USER_AGENT = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
              "AppleWebKit/537.36 (KHTML, like Gecko) "
              "Chrome/130.0.0.0 Safari/537.36")

# Each KPI is identified by the exact title text in the DOM.
KPIS = [
    {"id": "inmag",   "title": "INMAG",           "label": "INMAG — Novillo Cañuelas",     "source": "Mercado Agroganadero"},
    {"id": "ternero", "title": "Índice Ternero",  "label": "Índice Ternero ROSGAN",         "source": "ROSGAN"},
    {"id": "piri",    "title": "PIRI (Invernada)","label": "PIRI Invernada ROSGAN",         "source": "ROSGAN"},
]


def fetch_html(url: str, timeout: int = 30) -> str:
    """Fetch the page with a real browser User-Agent."""
    req = Request(url, headers={"User-Agent": USER_AGENT})
    with urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="replace")


def parse_price(text: str) -> float | None:
    """Parse a price string like '6.135,40' or '4.091,35' into a float."""
    if not text:
        return None
    s = text.strip().replace("$", "").replace(" ", "")
    # Spanish format: dot = thousands, comma = decimal
    s = s.replace(".", "").replace(",", ".")
    try:
        v = float(s)
        return v if v > 0 else None
    except ValueError:
        return None


def parse_pct(text: str) -> float | None:
    """Parse a percent string like '-0.84' or '3.6' into a float."""
    if not text:
        return None
    s = text.strip().replace("%", "").replace(" ", "")
    # Agrofy uses '.' as decimal in pct (unlike prices); be defensive
    if "," in s and "." not in s:
        s = s.replace(",", ".")
    try:
        return float(s)
    except ValueError:
        return None


def parse_date(text: str) -> str | None:
    """Parse a date like '24/11/2026' into ISO 'YYYY-MM-DD'."""
    if not text:
        return None
    m = re.match(r"^\s*(\d{1,2})/(\d{1,2})/(\d{4})\s*$", text)
    if not m:
        return None
    d, mo, y = m.groups()
    try:
        return datetime(int(y), int(mo), int(d)).strftime("%Y-%m-%d")
    except ValueError:
        return None


def extract_kpi(lines: list[str], kpi_title: str) -> dict | None:
    """Find the KPI block in the text lines and return its parsed data.

    Agrofy's DOM renders each KPI as a sequence of text lines:
        <title>, '$', <price>, <pct>, '%', <unit/label>, <dd/mm/yyyy>
    We locate the title and scan the next ~10 lines for the pieces.
    """
    for i, line in enumerate(lines):
        if line.strip() == kpi_title:
            window = lines[i:i + 10]
            price = None
            pct = None
            date = None
            for j, w in enumerate(window):
                w = w.strip()
                if price is None and w == "$" and j + 1 < len(window):
                    price = parse_price(window[j + 1])
                if pct is None and j + 1 < len(window) and window[j + 1].strip() == "%":
                    pct_candidate = parse_pct(w)
                    if pct_candidate is not None:
                        pct = pct_candidate
                if date is None:
                    date_candidate = parse_date(w)
                    if date_candidate:
                        date = date_candidate
            if price is not None and date is not None:
                return {"date": date, "price": price, "pct": pct}
            return None
    return None


def scrape() -> dict:
    """Return {kpi_id: {date, price, pct}} for each KPI found."""
    html = fetch_html(SOURCE_URL)
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup.find_all(["script", "style", "svg"]):
        tag.decompose()
    text = soup.get_text("\n", strip=True)
    lines = text.split("\n")
    out = {}
    for kpi in KPIS:
        row = extract_kpi(lines, kpi["title"])
        if row:
            out[kpi["id"]] = row
    return out


def load_existing(path: Path) -> dict:
    """Load the existing JSON or return an empty skeleton."""
    if not path.exists():
        return {
            "source": "news.agrofy.com.ar/mercado-ganadero",
            "source_url": SOURCE_URL,
            "series": {kpi["id"]: {"label": kpi["label"],
                                   "source": kpi["source"],
                                   "observations": []} for kpi in KPIS},
            "generated_at": None,
        }
    with path.open("r", encoding="utf-8") as f:
        return json.load(f)


def merge(existing: dict, fresh: dict) -> tuple[dict, list[str]]:
    """Append new observations, dedup by date. Returns (updated, changes)."""
    changes = []
    # Ensure all KPIs exist in series (migration-friendly)
    for kpi in KPIS:
        if kpi["id"] not in existing["series"]:
            existing["series"][kpi["id"]] = {
                "label": kpi["label"],
                "source": kpi["source"],
                "observations": [],
            }
        # Update label/source in case they changed
        existing["series"][kpi["id"]]["label"] = kpi["label"]
        existing["series"][kpi["id"]]["source"] = kpi["source"]

    for kid, row in fresh.items():
        if kid not in existing["series"]:
            continue
        obs = existing["series"][kid]["observations"]
        existing_dates = {o["date"] for o in obs}
        if row["date"] in existing_dates:
            # Already have this date — skip silently (idempotent).
            continue
        obs.append({"date": row["date"],
                    "price": row["price"],
                    "pct": row.get("pct")})
        obs.sort(key=lambda o: o["date"])
        changes.append(f'{kid}: + {row["date"]} = {row["price"]}')
    existing["generated_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return existing, changes


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Scrape hacienda prices from Agrofy")
    parser.add_argument("--output", type=Path,
                        default=Path(__file__).resolve().parent.parent / "data" / "hacienda.json",
                        help="Output JSON path")
    args = parser.parse_args(argv)

    print(f"Fetching {SOURCE_URL} ...")
    try:
        fresh = scrape()
    except Exception as e:
        print(f"ERROR al scrapear: {e}", file=sys.stderr)
        return 1
    if not fresh:
        print("WARN: no se encontró ningún KPI. ¿Cambió el HTML de agrofy?",
              file=sys.stderr)
        return 1
    print(f"KPIs encontrados: {len(fresh)}")
    for kid, row in fresh.items():
        print(f'  {kid}: {row["date"]} = ${row["price"]:.2f} ({row.get("pct")}%)')

    existing = load_existing(args.output)
    updated, changes = merge(existing, fresh)

    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("w", encoding="utf-8") as f:
        json.dump(updated, f, ensure_ascii=False, indent=2)

    if changes:
        print(f"Cambios ({len(changes)}):")
        for c in changes:
            print(f"  {c}")
    else:
        print("Sin cambios (todas las fechas ya estaban).")
    print(f"Escrito: {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
