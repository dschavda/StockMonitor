#!/usr/bin/env python3
"""BSE end-of-day bhavcopy swing scanner.

Downloads official BSE CM bhavcopies, keeps daily OHLCV in SQLite, and
uses the existing explainable swing rules. Run with --backfill-days 260 once
to seed enough history for the indicators.
"""

import argparse
import csv
import datetime
from contextlib import closing
import io
import json
import math
import os
import sqlite3
import sys
import time
import urllib.error
import urllib.request
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HERE = os.path.dirname(os.path.abspath(__file__))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import scan
from trader_market import MarketDataError, UTC, latest_completed_session, read_nifty500

BHAVCOPY_URL = (
    "https://www.bseindia.com/download/BhavCopy/Equity/"
    "BhavCopy_BSE_CM_0_0_0_{date}_F_0000.CSV"
)
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
COLUMN_ALIASES = {
    "date": ("TradDt", "TIMESTAMP"),
    "isin": ("ISIN",),
    "series": ("SctySrs", "SERIES"),
    "open": ("OpnPric", "OPEN"),
    "high": ("HghPric", "HIGH"),
    "low": ("LwPric", "LOW"),
    "close": ("ClsPric", "CLOSE"),
    "volume": ("TtlTradgVol", "TOTTRDQTY"),
}
DEFAULT_DATABASE = os.path.join(ROOT, "trader", "bse_swing.sqlite3")
DEFAULT_OUTPUT = os.path.join(ROOT, "trader", "watchlist.json")
DEFAULT_UNIVERSE = os.path.join(ROOT, "trader", "universe.csv")
MIN_HISTORY_DAYS = scan.MIN_DAILY_BARS
MAX_BACKFILL_DAYS = 500


class SwingError(Exception):
    pass


def archive_url(day):
    return BHAVCOPY_URL.format(date=day.strftime("%Y%m%d"))


def fetch_bhavcopy(day, timeout=30, opener=None):
    """Download the official BSE UDiFF cash-market CSV for a session."""
    url = archive_url(day)
    request = urllib.request.Request(
        url,
        headers={"User-Agent": USER_AGENT, "Accept": "text/csv,application/octet-stream,*/*"},
    )
    try:
        response_context = opener.open(request, timeout=timeout) if opener else urllib.request.urlopen(request, timeout=timeout)
        with response_context as response:
            return response.read()
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            exc.close()
            return None
        code = exc.code
        exc.close()
        raise SwingError("BSE returned HTTP %d for %s" % (code, url))
    except (urllib.error.URLError, OSError) as exc:
        raise SwingError("BSE request failed for %s: %s" % (url, exc))


def _csv_text(payload):
    stream = io.BytesIO(payload)
    if zipfile.is_zipfile(stream):
        try:
            with zipfile.ZipFile(stream) as archive:
                members = [name for name in archive.namelist() if name.lower().endswith(".csv")]
                if len(members) != 1:
                    raise SwingError("BSE bhavcopy archive must contain exactly one CSV")
                return archive.read(members[0]).decode("utf-8-sig")
        except (OSError, zipfile.BadZipFile, UnicodeDecodeError) as exc:
                raise SwingError("could not read BSE bhavcopy ZIP: %s" % exc)
    try:
        text = payload.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise SwingError("BSE bhavcopy is not UTF-8 CSV: %s" % exc)
    if text.lstrip().lower().startswith(("<!doctype html", "<html")):
        raise SwingError("BSE returned an HTML page instead of a bhavcopy CSV")
    return text


def _column_map(fieldnames):
    normalized = {name.strip().lower(): name for name in fieldnames or [] if name}
    columns = {}
    for key, aliases in COLUMN_ALIASES.items():
        for alias in aliases:
            actual = normalized.get(alias.lower())
            if actual:
                columns[key] = actual
                break
    missing = set(COLUMN_ALIASES) - set(columns)
    return columns, missing


def _session_date(value, symbol):
    value = (value or "").strip()
    for pattern in (
        "%Y-%m-%d", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S",
        "%d-%b-%Y", "%d-%B-%Y", "%d/%m/%Y", "%d-%m-%Y",
    ):
        try:
            return datetime.datetime.strptime(value, pattern).date().isoformat()
        except ValueError:
            continue
    raise SwingError("invalid trading date %r in BSE bhavcopy for %s" % (value, symbol))


def _number(value, field, symbol):
    try:
        number = float((value or "").strip())
    except (TypeError, ValueError):
        raise SwingError("invalid %s in BSE bhavcopy for %s" % (field, symbol))
    if not math.isfinite(number) or number < 0:
        raise SwingError("invalid or negative %s in BSE bhavcopy for %s" % (field, symbol))
    return number


def parse_bhavcopy(payload, session_date, universe_rows):
    """Parse BSE UDiFF rows and map listings to NIFTY 500 constituents by ISIN."""
    try:
        reader = csv.DictReader(io.StringIO(_csv_text(payload)))
    except csv.Error as exc:
        raise SwingError("BSE bhavcopy CSV is invalid: %s" % exc)
    columns, missing = _column_map(reader.fieldnames)
    if missing:
        header = ", ".join((name or "").strip() for name in reader.fieldnames or [])
        raise SwingError(
            "BSE bhavcopy has an unsupported schema; missing %s (received: %s)"
            % (", ".join(sorted(missing)), header or "no CSV header")
        )
    headers = {name.strip().lower(): name for name in reader.fieldnames or [] if name}
    segment_column = headers.get("sgmt")
    source_column = headers.get("src")
    instrument_type_column = headers.get("fininstrmtp")
    try:
        rows = list(reader)
    except csv.Error as exc:
        raise SwingError("BSE bhavcopy CSV is invalid: %s" % exc)

    expected = session_date.isoformat()
    by_isin = {}
    for row in universe_rows:
        isin = (row.get("isin") or "").strip().upper()
        if isin:
            if isin in by_isin:
                raise SwingError("duplicate ISIN %s in the NIFTY 500 universe" % isin)
            by_isin[isin] = row["symbol"]
    if not by_isin:
        raise SwingError("NIFTY 500 universe has no ISIN values for BSE mapping")
    bars = {}
    series_priority = {}
    for row in rows:
        if segment_column and row.get(segment_column, "").strip().upper() != "CM":
            continue
        if source_column and row.get(source_column, "").strip().upper() != "BSE":
            continue
        if instrument_type_column and row.get(instrument_type_column, "").strip().upper() not in ("STK", "STOCK"):
            continue
        isin = row.get(columns["isin"], "").strip().upper()
        symbol = by_isin.get(isin)
        if symbol is None:
            continue
        actual_date = _session_date(row.get(columns["date"]), symbol)
        if actual_date != expected:
            raise SwingError(
                "BSE bhavcopy date mismatch for %s: expected %s, got %s"
                % (symbol, expected, actual_date)
            )
        opening = _number(row.get(columns["open"]), "open", symbol)
        high = _number(row.get(columns["high"]), "high", symbol)
        low = _number(row.get(columns["low"]), "low", symbol)
        close = _number(row.get(columns["close"]), "close", symbol)
        volume = int(_number(row.get(columns["volume"]), "volume", symbol))
        if min(opening, high, low, close) <= 0 or high < max(opening, low, close) or low > min(opening, high, close):
            continue
        row_series = row.get(columns["series"], "").strip().upper()
        priority = {"A": 3, "EQ": 2, "B": 1, "BE": 1}.get(row_series, 0)
        if priority <= series_priority.get(symbol, -1):
            continue
        bars[symbol] = {
            "date": expected, "open": opening, "high": high, "low": low,
            "close": close, "volume": volume,
        }
        series_priority[symbol] = priority
    if not bars:
        raise SwingError("BSE bhavcopy for %s contained no mapped NIFTY 500 equity rows" % expected)
    return bars


def initialize_database(path):
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with closing(sqlite3.connect(path)) as connection:
        with connection:
            connection.execute(
                """CREATE TABLE IF NOT EXISTS daily_bars (
                    symbol TEXT NOT NULL,
                    session_date TEXT NOT NULL,
                    open REAL NOT NULL,
                    high REAL NOT NULL,
                    low REAL NOT NULL,
                    close REAL NOT NULL,
                    volume INTEGER NOT NULL,
                    PRIMARY KEY (symbol, session_date)
                )"""
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS daily_bars_date ON daily_bars(session_date)"
            )


def stored_session_count(path):
    with closing(sqlite3.connect(path)) as connection:
        return connection.execute(
            "SELECT COUNT(DISTINCT session_date) FROM daily_bars"
        ).fetchone()[0]


def stored_symbol_count(path, day):
    with closing(sqlite3.connect(path)) as connection:
        return connection.execute(
            "SELECT COUNT(*) FROM daily_bars WHERE session_date = ?", (day.isoformat(),)
        ).fetchone()[0]


def save_bars(path, bars):
    with closing(sqlite3.connect(path)) as connection:
        with connection:
            connection.executemany(
                """INSERT INTO daily_bars
                   (symbol, session_date, open, high, low, close, volume)
                   VALUES (?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(symbol, session_date) DO UPDATE SET
                       open=excluded.open, high=excluded.high, low=excluded.low,
                       close=excluded.close, volume=excluded.volume""",
                [
                    (symbol, bar["date"], bar["open"], bar["high"], bar["low"],
                     bar["close"], bar["volume"])
                    for symbol, bar in bars.items()
                ],
            )


def load_histories(path, universe_rows):
    symbols = {row["symbol"]: row for row in universe_rows}
    histories = {symbol: [] for symbol in symbols}
    with closing(sqlite3.connect(path)) as connection:
        for symbol, day, opening, high, low, close, volume in connection.execute(
            """SELECT symbol, session_date, open, high, low, close, volume
               FROM daily_bars ORDER BY symbol, session_date"""
        ):
            if symbol in histories:
                histories[symbol].append({
                    "date": day, "open": opening, "high": high, "low": low,
                    "close": close, "volume": volume,
                })
    return {
        symbol: {"bars": bars, "company_name": symbols[symbol]["company_name"]}
        for symbol, bars in histories.items() if bars
    }


def refresh_bhavcopies(path, universe_rows, expected_date, backfill_days=0, pause=0.25, progress=None):
    """Fetch the expected session, then backfill missing archives if requested."""
    if not 0 <= backfill_days <= MAX_BACKFILL_DAYS:
        raise SwingError("--backfill-days must be between 0 and %d" % MAX_BACKFILL_DAYS)
    initialize_database(path)
    attempted = set()
    request_count = [0]

    def fetch_day(day):
        if day in attempted:
            return
        attempted.add(day)
        count = stored_symbol_count(path, day)
        if count >= max(1, int(len(universe_rows) * 0.95)):
            return
        if request_count[0] and pause:
            time.sleep(pause)
        request_count[0] += 1
        payload = fetch_bhavcopy(day)
        if payload is None:
            if progress:
                progress("  BSE bhavcopy not published for %s" % day.isoformat())
            return
        bars = parse_bhavcopy(payload, day, universe_rows)
        save_bars(path, bars)
        if progress:
            progress("  saved BSE bhavcopy for %s (%d mapped symbols)" % (day.isoformat(), len(bars)))

    fetch_day(expected_date)

    if backfill_days:
        session_count = stored_session_count(path)
        day = expected_date - datetime.timedelta(days=1)
        max_calendar_days = backfill_days * 2 + 14
        for _ in range(max_calendar_days):
            if session_count >= backfill_days:
                break
            if day.weekday() < 5:
                before = stored_session_count(path)
                fetch_day(day)
                after = stored_session_count(path)
                if after > before:
                    session_count = after
            day -= datetime.timedelta(days=1)
        if session_count < backfill_days:
            raise SwingError(
                "BSE archive backfill reached %d sessions; %d were requested"
                % (session_count, backfill_days)
            )
    return request_count[0]


def make_result(universe_rows, histories, now_utc, expected_date):
    latest_dates = {
        symbol: history["bars"][-1]["date"]
        for symbol, history in histories.items() if history.get("bars")
    }
    fresh_symbols = [
        row["symbol"] for row in universe_rows
        if latest_dates.get(row["symbol"]) == expected_date.isoformat()
    ]
    fresh_histories = {symbol: histories[symbol] for symbol in fresh_symbols}
    hits, counts, _ = scan.scan_daily(
        fresh_histories, fresh_symbols, now_utc, min_volume=100000,
    )
    for hit in hits:
        history = fresh_histories[hit["symbol"]]
        latest = history["bars"][-1]
        hit["latest_price"] = latest["close"]
        hit["latest_at"] = latest["date"]
        hit["daily_change_source"] = "bse_bhavcopy"
        hit["signal_explanation"] += "; BSE bhavcopy EOD data; NIFTY 50 relative strength unavailable"

    ticker_dates = {
        row["symbol"]: latest_dates.get(row["symbol"])
        for row in universe_rows
    }
    actual_dates = [value for value in ticker_dates.values() if value]
    actual_date = min(actual_dates) if actual_dates else None
    stale_tickers = sum(
        1 for row in universe_rows
        if ticker_dates[row["symbol"]] != expected_date.isoformat()
    )
    freshness = {
        "status": "fresh" if stale_tickers == 0 else "stale",
        "expected_date": expected_date.isoformat(),
        "actual_date": actual_date,
        "stale_ticker_count": stale_tickers,
        "fresh_ticker_count": len(universe_rows) - stale_tickers,
        "stale_hit_count": 0,
    }
    document = {
        "created_by": "StockMonitor BSE Swing",
        "created_at": datetime.datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "mode": "swing",
        "timezone": "Asia/Kolkata",
        "currency": "INR",
        "as_of": "%s close IST" % actual_date if actual_date else None,
        "freshness": freshness,
        "universe": len(universe_rows),
        "scanned": counts["scanned"],
        "failed": len(universe_rows) - len(fresh_symbols),
        "source": "BSE official CM bhavcopy (UDiFF archive)",
        "benchmark": None,
        "filters": {"min_price_inr": 0, "min_daily_volume": 100000},
        "note": scan.NOTE,
        "hits": hits,
        "counts": dict(counts, requested=len(universe_rows), fresh=len(fresh_symbols)),
    }
    return document


def write_json(path, document):
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    temporary = path + ".tmp"
    with open(temporary, "w", encoding="utf-8") as handle:
        json.dump(document, handle, indent=2, ensure_ascii=False)
        handle.write("\n")
    os.replace(temporary, path)


def run(args):
    try:
        universe_rows = read_nifty500(args.universe)
        now_utc = datetime.datetime.now(UTC)
        expected = latest_completed_session(now_utc, scan.MARKET_HOLIDAYS)
        print("Expected BSE close: %s. Fetching official bhavcopy..." % expected.isoformat())
        refresh_bhavcopies(
            args.database, universe_rows, expected, args.backfill_days, args.pause,
            progress=lambda message: print(message, file=sys.stderr),
        )
        histories = load_histories(args.database, universe_rows)
        document = make_result(universe_rows, histories, now_utc, expected)
        write_json(args.out, document)
    except (SwingError, MarketDataError, OSError, sqlite3.Error) as exc:
        print("Swing.py: %s" % exc, file=sys.stderr)
        return 1

    print(
        "Scanned %s fresh BSE-mapped symbols; found %s setups. Data through %s."
        % (document["scanned"], len(document["hits"]), document["as_of"] or "unavailable")
    )
    if document["freshness"]["status"] != "fresh":
        print(
            "WARNING: expected %s; %s symbols have no BSE bhavcopy close for that session."
            % (document["freshness"]["expected_date"], document["freshness"]["stale_ticker_count"])
        )
    if document["scanned"] == 0:
        print(
            "No signals until at least %d completed sessions are stored."
            % MIN_HISTORY_DAYS
        )
    print("Wrote %s." % args.out)
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description="NIFTY 500 swing scan using official BSE EOD bhavcopies.")
    parser.add_argument("--universe", default=DEFAULT_UNIVERSE, help="NIFTY 500 CSV")
    parser.add_argument("--database", default=DEFAULT_DATABASE, help="SQLite history database")
    parser.add_argument("--out", default=DEFAULT_OUTPUT, help="scanner results JSON")
    parser.add_argument(
        "--backfill-days", type=int, default=0,
        help="download enough recent BSE archive sessions to reach this many stored dates",
    )
    parser.add_argument("--pause", type=float, default=0.25, help="seconds between BSE archive requests")
    return run(parser.parse_args(argv))


if __name__ == "__main__":
    raise SystemExit(main())
