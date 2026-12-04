#!/usr/bin/env python3
"""NSE end-of-day bhavcopy swing scanner.

Downloads official NSE CM UDiFF bhavcopies, keeps daily OHLCV in SQLite, and
uses the existing explainable swing rules. Run with --backfill-days 260 once
to seed enough NSE history for the indicators.
"""

import argparse
import csv
import datetime
from contextlib import closing
import http.cookiejar
import io
import json
import math
import os
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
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
    "https://nsearchives.nseindia.com/content/cm/"
    "BhavCopy_NSE_CM_0_0_0_{date}_F_0000.csv.zip"
)
NSE_HOME = "https://www.nseindia.com/"
NSE_REPORTS_URL = "https://www.nseindia.com/api/daily-reports?key=CM"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
COLUMN_ALIASES = {
    "date": ("TradDt", "TIMESTAMP"),
    "symbol": ("TckrSymb", "SYMBOL"),
    "series": ("SctySrs", "SERIES"),
    "open": ("OpnPric", "OPEN"),
    "high": ("HghPric", "HIGH"),
    "low": ("LwPric", "LOW"),
    "close": ("ClsPric", "CLOSE"),
    "volume": ("TtlTradgVol", "TOTTRDQTY"),
}
SERIES = {"EQ", "BE"}
DEFAULT_DATABASE = os.path.join(ROOT, "trader", "swing.sqlite3")
DEFAULT_OUTPUT = os.path.join(ROOT, "trader", "watchlist.json")
DEFAULT_UNIVERSE = os.path.join(ROOT, "trader", "universe.csv")
MIN_HISTORY_DAYS = scan.MIN_DAILY_BARS
MAX_BACKFILL_DAYS = 500


class SwingError(Exception):
    pass


def archive_url(day):
    return BHAVCOPY_URL.format(date=day.strftime("%Y%m%d"))


def _nse_opener(timeout):
    cookies = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cookies))
    request = urllib.request.Request(
        NSE_HOME,
        headers={"User-Agent": USER_AGENT, "Accept": "text/html,application/xhtml+xml"},
    )
    try:
        with opener.open(request, timeout=timeout) as response:
            response.read(1024)
    except (urllib.error.URLError, OSError) as exc:
        raise SwingError("could not initialize NSE session: %s" % exc)
    return opener


def _read_nse(opener, url, accept, referer, timeout):
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT, "Accept": accept,
            "Referer": referer, "X-Requested-With": "XMLHttpRequest",
        },
    )
    try:
        with opener.open(request, timeout=timeout) as response:
            return response.read()
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            exc.close()
            return None
        code = exc.code
        exc.close()
        raise SwingError("NSE returned HTTP %d for %s" % (code, url))
    except (urllib.error.URLError, OSError) as exc:
        raise SwingError("NSE request failed for %s: %s" % (url, exc))


def fetch_daily_reports(opener, timeout=30):
    """Resolve NSE's published CM bhavcopy links and their official session dates."""
    payload = _read_nse(
        opener, NSE_REPORTS_URL, "application/json,*/*",
        NSE_HOME, timeout,
    )
    if payload is None:
        raise SwingError("NSE daily-reports API returned 404")
    try:
        document = json.loads(payload.decode("utf-8-sig"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise SwingError("NSE daily-reports API did not return JSON: %s" % exc)
    if not isinstance(document, dict):
        raise SwingError("NSE daily-reports API returned an unexpected response")
    files = {}
    for day_type in ("CurrentDay", "PreviousDay"):
        for item in document.get(day_type) or []:
            if item.get("fileKey") != "CM-UDIFF-BHAVCOPY-CSV":
                continue
            try:
                day = datetime.datetime.strptime(
                    item["tradingDate"], "%d-%b-%Y"
                ).date()
                path = item["filePath"]
                name = item["fileActlName"]
            except (KeyError, TypeError, ValueError):
                raise SwingError("NSE daily-reports API returned incomplete bhavcopy metadata")
            files[day] = urllib.parse.urljoin(path.rstrip("/") + "/", name)
    return files


def fetch_bhavcopy(day, timeout=30, opener=None, reports=None):
    """Download a dated archive, preferring the link published by NSE."""
    opener = opener or _nse_opener(timeout)
    reports = reports or {}
    url = reports.get(day) or archive_url(day)
    referer = NSE_REPORTS_URL if day in reports else NSE_HOME
    return _read_nse(
        opener, url, "application/zip,application/octet-stream,*/*",
        referer, timeout,
    )


def _csv_text(payload):
    stream = io.BytesIO(payload)
    if zipfile.is_zipfile(stream):
        try:
            with zipfile.ZipFile(stream) as archive:
                members = [name for name in archive.namelist() if name.lower().endswith(".csv")]
                if len(members) != 1:
                    raise SwingError("NSE bhavcopy archive must contain exactly one CSV")
                return archive.read(members[0]).decode("utf-8-sig")
        except (OSError, zipfile.BadZipFile, UnicodeDecodeError) as exc:
            raise SwingError("could not read NSE bhavcopy ZIP: %s" % exc)
    try:
        text = payload.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise SwingError("NSE bhavcopy is not UTF-8 CSV: %s" % exc)
    if text.lstrip().lower().startswith(("<!doctype html", "<html")):
        raise SwingError("NSE returned an HTML page instead of a bhavcopy CSV/ZIP")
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
    raise SwingError("invalid trading date %r in NSE bhavcopy for %s" % (value, symbol))


def _number(value, field, symbol):
    try:
        number = float((value or "").strip())
    except (TypeError, ValueError):
        raise SwingError("invalid %s in NSE bhavcopy for %s" % (field, symbol))
    if not math.isfinite(number) or number < 0:
        raise SwingError("invalid or negative %s in NSE bhavcopy for %s" % (field, symbol))
    return number


def parse_bhavcopy(payload, session_date, symbols):
    """Parse NSE UDiFF ZIP/CSV rows into normalized daily bars."""
    try:
        reader = csv.DictReader(io.StringIO(_csv_text(payload)))
    except csv.Error as exc:
        raise SwingError("NSE bhavcopy CSV is invalid: %s" % exc)
    columns, missing = _column_map(reader.fieldnames)
    if missing:
        header = ", ".join((name or "").strip() for name in reader.fieldnames or [])
        raise SwingError(
            "NSE bhavcopy has an unsupported schema; missing %s (received: %s)"
            % (", ".join(sorted(missing)), header or "no CSV header")
        )
    headers = {name.strip().lower(): name for name in reader.fieldnames or [] if name}
    segment_column = headers.get("sgmt")
    instrument_type_column = headers.get("fininstrmtp")
    try:
        rows = list(reader)
    except csv.Error as exc:
        raise SwingError("NSE bhavcopy CSV is invalid: %s" % exc)

    expected = session_date.isoformat()
    wanted = set(symbols)
    bars = {}
    for row in rows:
        if segment_column and row.get(segment_column, "").strip().upper() not in ("CM", "C"):
            continue
        if instrument_type_column and row.get(instrument_type_column, "").strip().upper() not in ("STK", "STOCK"):
            continue
        if row.get(columns["series"], "").strip().upper() not in SERIES:
            continue
        symbol = row.get(columns["symbol"], "").strip().upper()
        if symbol not in wanted:
            continue
        actual_date = _session_date(row.get(columns["date"]), symbol)
        if actual_date != expected:
            raise SwingError(
                "bhavcopy date mismatch for %s: expected %s, got %s"
                % (symbol, expected, actual_date)
            )
        opening = _number(row.get(columns["open"]), "open", symbol)
        high = _number(row.get(columns["high"]), "high", symbol)
        low = _number(row.get(columns["low"]), "low", symbol)
        close = _number(row.get(columns["close"]), "close", symbol)
        volume = int(_number(row.get(columns["volume"]), "volume", symbol))
        if min(opening, high, low, close) <= 0 or high < max(opening, low, close) or low > min(opening, high, close):
            continue
        bars[symbol] = {
            "date": expected, "open": opening, "high": high, "low": low,
            "close": close, "volume": volume,
        }
    if not bars:
        raise SwingError("NSE bhavcopy for %s contained no NIFTY 500 equity rows" % expected)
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


def refresh_bhavcopies(path, symbols, expected_date, backfill_days=0, pause=0.25, progress=None):
    """Fetch the expected session, then backfill missing archives if requested."""
    if not 0 <= backfill_days <= MAX_BACKFILL_DAYS:
        raise SwingError("--backfill-days must be between 0 and %d" % MAX_BACKFILL_DAYS)
    initialize_database(path)
    attempted = set()
    request_count = [0]
    opener = _nse_opener(30)
    try:
        reports = fetch_daily_reports(opener)
    except SwingError as exc:
        reports = {}
        if progress:
            progress("  NSE daily-reports API unavailable; using dated archive URLs: %s" % exc)

    def fetch_day(day):
        if day in attempted:
            return
        attempted.add(day)
        count = stored_symbol_count(path, day)
        if count >= max(1, int(len(symbols) * 0.95)):
            return
        if request_count[0] and pause:
            time.sleep(pause)
        request_count[0] += 1
        payload = fetch_bhavcopy(day, opener=opener, reports=reports)
        if payload is None:
            if progress:
                progress("  NSE bhavcopy not published for %s" % day.isoformat())
            return
        bars = parse_bhavcopy(payload, day, symbols)
        save_bars(path, bars)
        if progress:
            progress("  saved NSE bhavcopy for %s (%d symbols)" % (day.isoformat(), len(bars)))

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
                "NSE archive backfill reached %d sessions; %d were requested"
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
        hit["daily_change_source"] = "nse_bhavcopy"
        hit["signal_explanation"] += "; NSE bhavcopy EOD data; NIFTY 50 relative strength unavailable"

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
        "created_by": "StockMonitor NSE Swing",
        "created_at": datetime.datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "mode": "swing",
        "timezone": "Asia/Kolkata",
        "currency": "INR",
        "as_of": "%s close IST" % actual_date if actual_date else None,
        "freshness": freshness,
        "universe": len(universe_rows),
        "scanned": counts["scanned"],
        "failed": len(universe_rows) - len(fresh_symbols),
        "source": "NSE official CM bhavcopy (UDiFF archive)",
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
        symbols = [row["symbol"] for row in universe_rows]
        now_utc = datetime.datetime.now(UTC)
        expected = latest_completed_session(now_utc, scan.MARKET_HOLIDAYS)
        print("Expected NSE close: %s. Fetching official bhavcopy..." % expected.isoformat())
        refresh_bhavcopies(
            args.database, symbols, expected, args.backfill_days, args.pause,
            progress=lambda message: print(message, file=sys.stderr),
        )
        histories = load_histories(args.database, universe_rows)
        document = make_result(universe_rows, histories, now_utc, expected)
        write_json(args.out, document)
    except (SwingError, MarketDataError, OSError, sqlite3.Error) as exc:
        print("Swing.py: %s" % exc, file=sys.stderr)
        return 1

    print(
        "Scanned %s fresh NSE symbols; found %s setups. Data through %s."
        % (document["scanned"], len(document["hits"]), document["as_of"] or "unavailable")
    )
    if document["freshness"]["status"] != "fresh":
        print(
            "WARNING: expected %s; %s symbols have no bhavcopy close for that session."
            % (document["freshness"]["expected_date"], document["freshness"]["stale_ticker_count"])
        )
    if document["scanned"] == 0:
        print(
            "No signals until at least %d completed NSE sessions are stored."
            % MIN_HISTORY_DAYS
        )
    print("Wrote %s." % args.out)
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description="NSE 500 swing scan using official NSE EOD bhavcopies.")
    parser.add_argument("--universe", default=DEFAULT_UNIVERSE, help="NIFTY 500 CSV")
    parser.add_argument("--database", default=DEFAULT_DATABASE, help="SQLite history database")
    parser.add_argument("--out", default=DEFAULT_OUTPUT, help="scanner results JSON")
    parser.add_argument(
        "--backfill-days", type=int, default=0,
        help="download enough recent NSE archive sessions to reach this many stored dates",
    )
    parser.add_argument("--pause", type=float, default=0.25, help="seconds between NSE archive requests")
    return run(parser.parse_args(argv))


if __name__ == "__main__":
    raise SystemExit(main())
