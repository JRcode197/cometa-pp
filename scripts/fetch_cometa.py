#!/usr/bin/env python3
"""Export public Cometa Crescita monthly unit prices to Portfolio Performance.

Read-only access to the official public website: no credentials or investor data.
A failed download or validation never replaces a previously published feed.
"""
from __future__ import annotations

import argparse
import calendar
import csv
import io
import json
import re
import time
import sys
import tempfile
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import urlparse
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from bs4 import BeautifulSoup

SOURCES = {"crescita":{"url":"https://www.cometafondo.it/andamenti/crescita/","start":(2005,4),"anchors":{(2005,4):Decimal("11.965"),(2025,12):Decimal("25.686"),(2026,8):Decimal("27.400"),(2026,9):Decimal("27.209")}},"reddito":{"url":"https://www.cometafondo.it/andamenti/reddito/","start":(1998,12),"anchors":{(1998,12):Decimal("10.329"),(2025,12):Decimal("21.686"),(2026,11):Decimal("22.197")}}}
SOURCE_URL=SOURCES["crescita"]["url"]
START_MONTH=SOURCES["crescita"]["start"]
MONTH_RE = re.compile(r"^\s*(0?[1-9]|1[0-2])\s*/\s*((?:19|20)\d{2})\s*$")
VALUE_RE = re.compile(r"^\d{1,3}(?:\.\d{3})*(?:,\d{1,4})?$|^\d+(?:[,.]\d{1,4})?$", re.ASCII)
MAX_PAGE_BYTES = 3_000_000
# Historical observations to validate against the official source.
ANCHORS=SOURCES["crescita"]["anchors"]


def parse_price(raw: str) -> Decimal | None:
    """Parse an Italian NAV value; reject percentages, scientific notation, negatives."""
    s = raw.replace("\u00a0", "").replace("€", "").replace(" ", "").strip()
    if not VALUE_RE.fullmatch(s):
        return None
    if "," in s:
        s = s.replace(".", "").replace(",", ".")
    try:
        d = Decimal(s)
        return d if Decimal("1") < d < Decimal("1000") else None
    except InvalidOperation:
        return None


def month_end(year: int, month: int) -> str:
    return f"{year:04d}-{month:02d}-{calendar.monthrange(year, month)[1]:02d}"


def extract_monthly_quotes(html: str, today: date | None = None, *, start_month=START_MONTH, anchors=ANCHORS, compartment="Crescita") -> list[dict[str, object]]:
    """Find the unique DATA/QUOTA table; check coverage, freshness and anchors."""
    today = today or date.today()
    soup = BeautifulSoup(html, "html.parser")
    candidates: list[dict[tuple[int, int], Decimal]] = []
    for table in soup.find_all("table"):
        rows = table.find_all("tr")
        header = " ".join(c.get_text(" ", strip=True).upper() for row in rows[:3] for c in row.find_all(["th", "td"]))
        if not re.search(r"\bDATA\b", header) or not re.search(r"\bQUOTA\b", header):
            continue
        quotes: dict[tuple[int, int], Decimal] = {}
        for row in rows:
            cells = row.find_all(["td", "th"], recursive=False)
            if len(cells) < 2:
                continue
            matched = MONTH_RE.fullmatch(cells[0].get_text(" ", strip=True))
            if not matched:
                continue
            month, year = map(int, matched.groups())
            price = parse_price(cells[1].get_text(" ", strip=True))
            if price is None:
                raise ValueError(f"Invalid quote for {year:04d}-{month:02d}")
            key = (year, month)
            if key in quotes:
                raise ValueError(f"Duplicate monthly quote for {year:04d}-{month:02d}")
            quotes[key] = price
        if quotes:
            candidates.append(quotes)
    if len(candidates) != 1:
        raise ValueError(f"Expected one official DATA/QUOTA table; found {len(candidates)}")
    quotes = candidates[0]
    if min(quotes) != start_month:
        raise ValueError(f"{compartment}: historical series has wrong start: {min(quotes)}")
    keys = sorted(quotes)
    for (y1, m1), (y2, m2) in zip(keys, keys[1:]):
        if (y2 * 12 + m2) - (y1 * 12 + m1) != 1:
            raise ValueError(f"Historical gap between {y1}-{m1:02d} and {y2}-{m2:02d}")
    for key, expected in anchors.items():
        if quotes.get(key) != expected:
            raise ValueError(f"{compartment}: official integrity check failed for {key[0]}-{key[1]:02d}: {quotes.get(key)}")
    newest_year, newest_month = keys[-1]
    newest_end = date.fromisoformat(month_end(newest_year, newest_month))
    if newest_end > today:
        raise ValueError("Future-dated quote, refusing to publish")
    if (today - newest_end).days > 150:
        raise ValueError(f"Official quote is unexpectedly stale ({newest_end})")
    return [{"date": month_end(y, m), "close": float(quotes[(y, m)])} for y, m in keys]


def download_html(source_url: str = SOURCE_URL) -> str:
    """Fetch public HTML, retrying only transient network/server failures."""
    req = Request(source_url, headers={
        "User-Agent": "Mozilla/5.0 (compatible; public-cometa-crescita-feed/1.0)",
        "Accept": "text/html,application/xhtml+xml",
    })
    for attempt in range(3):
        try:
            with urlopen(req, timeout=25) as response:
                final_url = urlparse(response.geturl())
                if final_url.scheme != "https" or final_url.netloc != "www.cometafondo.it":
                    raise ValueError("Unexpected redirect away from official Cometa website")
                raw = response.read(MAX_PAGE_BYTES + 1)
                if len(raw) > MAX_PAGE_BYTES:
                    raise ValueError("Source HTML unexpectedly large")
                if "html" not in response.headers.get("Content-Type", "text/html").lower():
                    raise ValueError("Source returned something other than HTML")
                return raw.decode("utf-8", errors="strict")
        except HTTPError as exc:
            if not (exc.code == 429 or 500 <= exc.code < 600) or attempt == 2:
                raise
        except (URLError, TimeoutError):
            if attempt == 2:
                raise
        time.sleep(2 ** attempt)
    raise RuntimeError("unreachable")


def write_outputs(all_quotes: dict[str, list[dict[str, object]]], outdir: Path) -> None:
    outdir.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    outputs, compartments = {}, {}
    for name, quotes in all_quotes.items():
        slug = f"cometa-{name}"
        outputs[f"{slug}.json"] = json.dumps(quotes, ensure_ascii=False, indent=2) + "\n"
        buf = io.StringIO(newline="")
        writer = csv.writer(buf, delimiter=";")
        writer.writerow(["Date", "Quote"])
        for item in quotes:
            writer.writerow([item["date"], f'{item["close"]:.3f}'.replace(".", ",")])
        outputs[f"{slug}.csv"] = buf.getvalue()
        latest = quotes[-1]
        compartments[name] = {"source": SOURCES[name]["url"], "number_of_months": len(quotes),
            "last_quote_date": latest["date"], "last_quote_eur": latest["close"],
            "prices_frequency": "monthly", "position_data_included": False}
    status = {"source": SOURCE_URL, "generated_at_utc": timestamp,
              **compartments["crescita"], "compartments": compartments}
    outputs["status.json"] = json.dumps(status, indent=2) + "\n"
    links = "".join(f'<li><a href="cometa-{n}.json">Feed {n.title()} JSON</a> · <a href="cometa-{n}.csv">CSV</a> — ultima quota {q[-1]["close"]:.3f} EUR ({q[-1]["date"]})</li>' for n,q in all_quotes.items())
    outputs["index.html"] = '<!doctype html><html lang="it"><head><meta charset="utf-8"><title>Fondo Cometa</title></head><body><h1>Fondo Cometa</h1><ul>' + links + '<li><a href="status.json">Metadati</a></li></ul><p>Generato ' + timestamp + '</p></body></html>\n'
    with tempfile.TemporaryDirectory(prefix=".cometa-nav-", dir=outdir) as tmp:
        for filename, content in outputs.items():
            Path(tmp, filename).write_text(content, encoding="utf-8")
        for filename in outputs:
            Path(tmp, filename).replace(outdir / filename)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--outdir", type=Path, default=Path("site"))
    ap.add_argument("--html-fixture", type=Path, help="Legacy Crescita fixture")
    ap.add_argument("--crescita-html-fixture", type=Path)
    ap.add_argument("--reddito-html-fixture", type=Path)
    args = ap.parse_args()
    fixtures = {"crescita": args.crescita_html_fixture or args.html_fixture, "reddito": args.reddito_html_fixture}
    all_quotes = {}
    for name, cfg in SOURCES.items():
        html = fixtures[name].read_text(encoding="utf-8") if fixtures[name] else download_html(cfg["url"])
        all_quotes[name] = extract_monthly_quotes(html, start_month=cfg["start"], anchors=cfg["anchors"], compartment=name.title())
    write_outputs(all_quotes, args.outdir)
    for name, quotes in all_quotes.items():
        latest = quotes[-1]
        print(f"OK {name}: {len(quotes)} months; {latest['date']} = {latest['close']:.3f} EUR")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, UnicodeError, URLError, TimeoutError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)
