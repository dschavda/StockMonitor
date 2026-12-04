"""NSE market calendar, NIFTY 500 universe, Yahoo charts and indicators.

The NIFTY 500 file is published by NSE Indices. Calendar updates are read from
the NSE trading-holiday API and can be cached locally with refresh_calendar.
"""

import csv
import datetime
import io
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request

IST = datetime.timezone(datetime.timedelta(hours=5, minutes=30), "IST")
UTC = datetime.timezone.utc
MARKET_OPEN = datetime.time(9, 15)
MARKET_CLOSE = datetime.time(15, 30)
NIFTY50_YAHOO = "^NSEI"
NIFTY500_URL = "https://www.niftyindices.com/IndexConstituent/ind_nifty500list.csv"
NSE_HOLIDAYS_URL = "https://www.nseindia.in/api/holiday-master?type=trading"
NSE_HOLIDAYS_FALLBACK_URL = "https://www.nseindia.com/api/holiday-master?type=trading"
YAHOO_HOSTS = ("query2.finance.yahoo.com", "query1.finance.yahoo.com")
USER_AGENT = "Mozilla/5.0 (compatible; StockMonitor/1.0)"
BACKOFF_SECONDS = 2
SYMBOL_RE = re.compile(r"^[A-Z0-9&-]{1,30}$")

# NSE CM holidays returned by the official holiday API on 2026-12-02.
DEFAULT_HOLIDAYS = {
    2026: {
        "2026-01-15": "Municipal Corporation Election - Maharashtra",
        "2026-01-26": "Republic Day",
        "2026-02-15": "Mahashivratri",
        "2026-03-03": "Holi",
        "2026-03-21": "Id-Ul-Fitr (Ramadan Eid)",
        "2026-03-26": "Shri Ram Navami",
        "2026-03-31": "Shri Mahavir Jayanti",
        "2026-04-03": "Good Friday",
        "2026-04-14": "Dr. Baba Saheb Ambedkar Jayanti",
        "2026-05-01": "Maharashtra Day",
        "2026-05-28": "Bakri Id",
        "2026-06-26": "Muharram",
        "2026-08-15": "Independence Day",
        "2026-09-14": "Ganesh Chaturthi",
        "2026-10-02": "Mahatma Gandhi Jayanti",
        "2026-10-20": "Dussehra",
        "2026-11-08": "Diwali Laxmi Pujan",
        "2026-11-10": "Diwali-Balipratipada",
        "2026-11-24": "Prakash Gurpurb Sri Guru Nanak Dev",
        "2026-12-25": "Christmas",
    }
}


class MarketDataError(Exception):
    pass


def to_ist(value):
    """Convert an aware or naive-UTC datetime to naive IST."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(IST).replace(tzinfo=None)


def ist_to_utc(value):
    """Convert an IST wall-clock datetime to naive UTC."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=IST)
    return value.astimezone(UTC).replace(tzinfo=None)


def parse_now(text=None):
    """Parse an ISO timestamp; offset-free values are interpreted as IST."""
    if not text:
        return datetime.datetime.now(UTC).replace(microsecond=0, tzinfo=None)
    value = str(text).strip().replace("Z", "+00:00")
    try:
        parsed = datetime.datetime.fromisoformat(value)
    except ValueError:
        raise MarketDataError('time wants an ISO value like "2026-12-02 15:30" IST or ...Z')
    return ist_to_utc(parsed)


def epoch_to_ist(timestamp):
    return datetime.datetime.fromtimestamp(int(timestamp), UTC).astimezone(IST).replace(tzinfo=None)


def load_holidays(path=None):
    """Load cached NSE CM holidays, falling back to the checked-in 2026 schedule."""
    holidays = {year: dict(days) for year, days in DEFAULT_HOLIDAYS.items()}
    if not path or not os.path.exists(path):
        return holidays
    try:
        with open(path, encoding="utf-8") as fh:
            doc = json.load(fh)
    except (OSError, ValueError) as exc:
        raise MarketDataError("cannot read NSE calendar %s: %s" % (path, exc))
    for year, days in (doc.get("holidays") or {}).items():
        try:
            holidays[int(year)] = dict(days)
        except (TypeError, ValueError):
            raise MarketDataError("invalid holiday data for year %s in %s" % (year, path))
    return holidays


def parse_nse_calendar(text):
    try:
        doc = json.loads(text)
        records = doc["CM"]
    except (ValueError, KeyError, TypeError):
        raise MarketDataError("NSE holiday response is not a CM trading-calendar document")
    holidays = {}
    for row in records:
        if row.get("morning_session") or row.get("evening_session"):
            continue
        try:
            day = datetime.datetime.strptime(row["tradingDate"], "%d-%b-%Y").date()
        except (KeyError, TypeError, ValueError):
            raise MarketDataError("NSE holiday response contains an invalid tradingDate")
        holidays.setdefault(str(day.year), {})[day.isoformat()] = row.get("description") or "NSE holiday"
    if not holidays:
        raise MarketDataError("NSE holiday response contained no CM holidays")
    return holidays


def refresh_calendar(path="trader/nse_calendar.json", timeout=20):
    last_error = None
    source = None
    holidays = None
    for url in (NSE_HOLIDAYS_URL, NSE_HOLIDAYS_FALLBACK_URL):
        referer = url.split("/api/", 1)[0] + "/"
        request = urllib.request.Request(
            url,
            headers={"User-Agent": USER_AGENT, "Accept": "application/json", "Referer": referer},
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                text = response.read().decode("utf-8", "replace")
            holidays = parse_nse_calendar(text)
            source = url
            break
        except (urllib.error.URLError, OSError, MarketDataError) as exc:
            last_error = exc
    if holidays is None:
        raise MarketDataError("could not download NSE holiday calendar: %s" % last_error)
    doc = {"source": source, "updated_at": datetime.datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
           "holidays": holidays}
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(doc, fh, indent=2, ensure_ascii=False)
        fh.write("\n")
    return doc


def trading_day(day, holidays=None):
    """Return whether the date is an NSE session; unknown calendars fail closed."""
    if day.weekday() >= 5:
        return False, "weekend"
    holidays = holidays if holidays is not None else load_holidays()
    year_holidays = holidays.get(day.year)
    if year_holidays is None:
        return False, "NSE holiday calendar for %s is unknown; refresh it first" % day.year
    reason = year_holidays.get(day.isoformat())
    return (False, "NSE holiday: " + reason) if reason else (True, "")


def latest_completed_session(now_utc=None, holidays=None):
    """Return the latest NSE session expected to have a completed daily bar.

    ``now_utc`` follows ``to_ist``: aware values keep their zone and naive
    values are interpreted as UTC. The current session is expected only once
    the IST market close has passed.
    """
    now_ist = to_ist(now_utc or datetime.datetime.now(UTC))
    calendar = holidays if holidays is not None else load_holidays()
    candidate = now_ist.date()
    if now_ist.time() < MARKET_CLOSE:
        candidate -= datetime.timedelta(days=1)

    while True:
        is_session, reason = trading_day(candidate, calendar)
        if is_session:
            return candidate
        if "unknown" in reason:
            raise MarketDataError(reason)
        candidate -= datetime.timedelta(days=1)


def latest_intraday_session(now_utc=None, holidays=None):
    """Choose today's completed candles while open, otherwise the latest closed session."""
    now_utc = now_utc or datetime.datetime.now(UTC)
    now_ist = to_ist(now_utc)
    calendar = holidays if holidays is not None else load_holidays()
    is_session, _ = trading_day(now_ist.date(), calendar)
    if is_session and MARKET_OPEN <= now_ist.time() < MARKET_CLOSE:
        return now_ist.date()
    return latest_completed_session(now_utc, calendar)


def session(day, holidays=None):
    if not trading_day(day, holidays)[0]:
        return None
    return MARKET_OPEN, MARKET_CLOSE


def yahoo_ticker(symbol, nse_symbols=None):
    """Resolve an NSE symbol without silently treating an arbitrary ticker as NSE."""
    value = str(symbol or "").strip().upper()
    if value == NIFTY50_YAHOO:
        return NIFTY50_YAHOO
    if value.endswith(".NS"):
        base = value[:-3]
        if not SYMBOL_RE.match(base):
            raise MarketDataError("invalid Yahoo NSE ticker %r" % symbol)
        if nse_symbols is not None and base not in nse_symbols:
            raise MarketDataError("%s is not in the supplied NSE universe" % base)
        return value
    if not SYMBOL_RE.match(value):
        raise MarketDataError("invalid NSE symbol %r" % symbol)
    if nse_symbols is None or value not in nse_symbols:
        raise MarketDataError("%s is not a known NSE symbol; refusing to append .NS" % value)
    return value + ".NS"


def parse_nifty500_csv(text):
    reader = csv.DictReader(io.StringIO(text.lstrip("\ufeff")))
    fields = set(reader.fieldnames or [])
    if not {"Company Name", "Symbol", "Series"}.issubset(fields):
        raise MarketDataError("NIFTY 500 CSV is missing Company Name, Symbol or Series columns")
    rows, seen = [], set()
    for raw in reader:
        symbol = (raw.get("Symbol") or "").strip().upper()
        if (raw.get("Series") or "").strip().upper() not in ("EQ", "BE", "RR"):
            continue
        if not SYMBOL_RE.match(symbol):
            raise MarketDataError("invalid NSE equity symbol %r in NIFTY 500 CSV" % symbol)
        if symbol in seen:
            raise MarketDataError("duplicate NSE symbol %s in NIFTY 500 CSV" % symbol)
        seen.add(symbol)
        rows.append({"symbol": symbol, "company_name": (raw.get("Company Name") or "").strip(),
                     "industry": (raw.get("Industry") or "").strip(),
                     "series": (raw.get("Series") or "").strip(),
                     "isin": (raw.get("ISIN Code") or "").strip(),
                     "yahoo_symbol": symbol + ".NS"})
    if not 490 <= len(rows) <= 510:
        raise MarketDataError("official NIFTY 500 CSV contained %d constituent rows; refusing an incomplete universe"
                              % len(rows))
    return sorted(rows, key=lambda row: row["symbol"])


def fetch_nifty500(timeout=30):
    request = urllib.request.Request(
        NIFTY500_URL,
        headers={"User-Agent": USER_AGENT, "Accept": "text/csv,*/*", "Referer": "https://www.niftyindices.com/"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            text = response.read().decode("utf-8-sig", "replace")
    except (urllib.error.URLError, OSError) as exc:
        raise MarketDataError("could not download NIFTY 500 constituents: %s" % exc)
    return parse_nifty500_csv(text)


def write_nifty500(rows, path="trader/universe.csv"):
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    fields = ("symbol", "company_name", "industry", "series", "isin", "yahoo_symbol")
    with open(path, "w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


def read_nifty500(path):
    try:
        with open(path, encoding="utf-8-sig", newline="") as fh:
            reader = csv.DictReader(fh)
            rows = []
            seen = set()
            for raw in reader:
                symbol = (raw.get("symbol") or raw.get("Symbol") or "").strip().upper()
                name = (raw.get("company_name") or raw.get("Company Name") or "").strip()
                if not SYMBOL_RE.match(symbol) or not name or symbol in seen:
                    raise MarketDataError("invalid or duplicate row in %s" % path)
                seen.add(symbol)
                rows.append({"symbol": symbol, "company_name": name,
                             "industry": (raw.get("industry") or raw.get("Industry") or "").strip(),
                             "series": (raw.get("series") or raw.get("Series") or "EQ").strip(),
                             "isin": (raw.get("isin") or raw.get("ISIN Code") or "").strip(),
                             "yahoo_symbol": yahoo_ticker(symbol, seen | {symbol})})
    except OSError as exc:
        raise MarketDataError("cannot read NSE universe %s: %s" % (path, exc))
    if not rows:
        raise MarketDataError("NSE universe %s is empty" % path)
    return rows


def chart_url(symbol, interval="1d", period="2y", nse_symbols=None, host=None):
    if interval not in ("1d", "1wk"):
        raise MarketDataError("Yahoo history interval must be 1d or 1wk")
    ticker = symbol if symbol == NIFTY50_YAHOO else yahoo_ticker(symbol, nse_symbols)
    hostname = host or YAHOO_HOSTS[0]
    return "https://%s/v8/finance/chart/%s?range=%s&interval=%s" % (
        hostname, urllib.parse.quote(ticker, safe=".^-"), urllib.parse.quote(period, safe=""), interval)


def parse_yahoo_chart(text, symbol, nse_symbols=None):
    expected = symbol if symbol == NIFTY50_YAHOO else yahoo_ticker(symbol, nse_symbols)
    try:
        doc = json.loads(text)
        chart = doc["chart"]
    except (ValueError, KeyError, TypeError):
        raise MarketDataError("Yahoo returned an invalid chart response for %s" % symbol)
    result = chart.get("result")
    if not result:
        error = chart.get("error") or {}
        raise MarketDataError("Yahoo has no data for %s: %s" %
                              (symbol, error.get("description") or "unknown ticker"))
    result = result[0]
    meta = result.get("meta") or {}
    actual = str(meta.get("symbol") or "").upper()
    if actual and actual != expected.upper():
        raise MarketDataError("Yahoo returned %s while %s was requested" % (actual, expected))
    quote = ((result.get("indicators") or {}).get("quote") or [{}])[0] or {}
    timestamps = result.get("timestamp") or []
    bars = []
    for i, stamp in enumerate(timestamps):
        values = {}
        for key in ("open", "high", "low", "close", "volume"):
            series = quote.get(key) or []
            values[key] = series[i] if i < len(series) else None
        if stamp is None or any(values[key] is None for key in ("open", "high", "low", "close")):
            continue
        local = epoch_to_ist(stamp)
        bars.append({"timestamp": int(stamp), "date": local.date().isoformat(),
                     "open": float(values["open"]), "high": float(values["high"]),
                     "low": float(values["low"]), "close": float(values["close"]),
                     "volume": None if values["volume"] is None else int(values["volume"])})
    if not bars:
        raise MarketDataError("Yahoo returned no complete OHLC bars for %s" % symbol)
    quote_time = meta.get("regularMarketTime")
    latest = meta.get("regularMarketPrice")
    previous_close = meta.get("chartPreviousClose", meta.get("previousClose"))
    return {"symbol": symbol.upper(), "yahoo_symbol": expected, "currency": meta.get("currency"),
            "latest_price": float(latest) if latest is not None else None,
            "latest_at": epoch_to_ist(quote_time).isoformat(sep=" ") if quote_time else None,
            "previous_close": float(previous_close) if previous_close is not None else None,
            "bars": bars}


def fetch_history(symbol, interval="1d", period="2y", nse_symbols=None, timeout=20,
                  pause=0.25, host_offset=0):
    last_error = None
    offset = host_offset % len(YAHOO_HOSTS)
    hosts = YAHOO_HOSTS[offset:] + YAHOO_HOSTS[:offset]
    for host_index, host in enumerate(hosts):
        if host_index and pause:
            time.sleep(pause)
        url = chart_url(symbol, interval, period, nse_symbols, host)
        request = urllib.request.Request(url, headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/json",
            "Cache-Control": "no-cache",
            "Pragma": "no-cache",
        })
        for attempt in range(2):
            try:
                with urllib.request.urlopen(request, timeout=timeout) as response:
                    text = response.read().decode("utf-8", "replace")
                return parse_yahoo_chart(text, symbol, nse_symbols)
            except urllib.error.HTTPError as exc:
                last_error = "HTTP %d" % exc.code
                if exc.code == 429 and attempt == 0:
                    time.sleep(BACKOFF_SECONDS)
                    continue
                if exc.code >= 500 or exc.code == 429:
                    break
                raise MarketDataError("Yahoo returned %s for %s" % (last_error, symbol))
            except urllib.error.URLError as exc:
                last_error = "network error: %s" % exc.reason
                break
            except OSError as exc:
                last_error = "network error: %s" % exc
                break
    raise MarketDataError("Yahoo history unavailable for %s (%s)" % (symbol, last_error or "no response"))


def completed_bars(bars, now_utc=None, interval="1d", holidays=None):
    """Return confirmed daily/weekly bars only; keep all dates timezone-aware by IST date."""
    if interval not in ("1d", "1wk"):
        raise MarketDataError("completed_bars interval must be 1d or 1wk")
    now_ist = to_ist(now_utc or datetime.datetime.now(UTC))
    calendar = holidays if holidays is not None else load_holidays()
    today = now_ist.date()
    current_week = today.isocalendar()[:2]
    daily = []
    for bar in bars:
        day = datetime.date.fromisoformat(bar["date"])
        if day > today:
            continue
        if day.weekday() >= 5:
            continue
        if day == today:
            is_session, reason = trading_day(day, calendar)
            if not is_session:
                if "unknown" in reason:
                    raise MarketDataError(reason)
                continue
            if now_ist.time() < MARKET_CLOSE:
                continue
        elif day.year in calendar and day.isoformat() in calendar[day.year]:
            continue
        daily.append(bar)
    if interval == "1d":
        return daily
    weekly = {}
    for bar in daily:
        day = datetime.date.fromisoformat(bar["date"])
        key = day.isocalendar()[:2]
        item = weekly.setdefault(key, {"date": bar["date"], "week_start": day - datetime.timedelta(days=day.weekday()),
                                      "open": bar["open"], "high": bar["high"], "low": bar["low"],
                                      "close": bar["close"], "volume": bar.get("volume") or 0})
        item["date"] = bar["date"]
        item["high"] = max(item["high"], bar["high"])
        item["low"] = min(item["low"], bar["low"])
        item["close"] = bar["close"]
        item["volume"] += bar.get("volume") or 0
    out = []
    final_session = None
    for offset in range(5):
        day = today - datetime.timedelta(days=today.weekday()) + datetime.timedelta(days=offset)
        if day.year not in calendar:
            if day <= today and day.weekday() < 5:
                raise MarketDataError("NSE holiday calendar for %s is unknown; refresh it first" % day.year)
            continue
        if trading_day(day, calendar)[0]:
            final_session = day
    week_complete = final_session is not None and (
        today > final_session or (today == final_session and now_ist.time() >= MARKET_CLOSE))
    for key in sorted(weekly):
        if key == current_week and not week_complete:
            continue
        item = weekly[key]
        item["week_start"] = item["week_start"].isoformat()
        out.append(item)
    return out


def ema(values, period):
    if period < 1:
        raise ValueError("EMA period must be positive")
    result = [None] * len(values)
    if len(values) < period:
        return result
    seed = sum(float(value) for value in values[:period]) / period
    result[period - 1] = seed
    multiplier = 2.0 / (period + 1)
    previous = seed
    for i in range(period, len(values)):
        previous = (float(values[i]) - previous) * multiplier + previous
        result[i] = previous
    return result


def rsi(values, period=14):
    if period < 1:
        raise ValueError("RSI period must be positive")
    result = [None] * len(values)
    if len(values) <= period:
        return result
    changes = [float(values[i]) - float(values[i - 1]) for i in range(1, len(values))]
    gain = sum(max(0.0, value) for value in changes[:period]) / period
    loss = sum(max(0.0, -value) for value in changes[:period]) / period
    result[period] = 50.0 if gain == loss == 0 else (100.0 if loss == 0 else 100 - 100 / (1 + gain / loss))
    for i in range(period + 1, len(values)):
        change = changes[i - 1]
        gain = (gain * (period - 1) + max(0.0, change)) / period
        loss = (loss * (period - 1) + max(0.0, -change)) / period
        result[i] = 50.0 if gain == loss == 0 else (100.0 if loss == 0 else 100 - 100 / (1 + gain / loss))
    return result


def macd(values, fast=12, slow=26, signal=9):
    if not 0 < fast < slow or signal < 1:
        raise ValueError("MACD periods must satisfy 0 < fast < slow and signal > 0")
    fast_line, slow_line = ema(values, fast), ema(values, slow)
    line = [None if a is None or b is None else a - b for a, b in zip(fast_line, slow_line)]
    start = next((i for i, value in enumerate(line) if value is not None), len(line))
    signal_values = ema([value for value in line if value is not None], signal)
    signal_line = [None] * len(line)
    for i, value in enumerate(signal_values):
        signal_line[start + i] = value
    histogram = [None if a is None or b is None else a - b for a, b in zip(line, signal_line)]
    return line, signal_line, histogram


def atr(bars, period=14):
    if period < 1:
        raise ValueError("ATR period must be positive")
    result = [None] * len(bars)
    if len(bars) < period:
        return result
    true_ranges = []
    previous_close = None
    for bar in bars:
        high, low, close = float(bar["high"]), float(bar["low"]), float(bar["close"])
        true_ranges.append(max(high - low,
                               abs(high - previous_close) if previous_close is not None else 0.0,
                               abs(low - previous_close) if previous_close is not None else 0.0))
        previous_close = close
    average = sum(true_ranges[:period]) / period
    result[period - 1] = average
    for i in range(period, len(bars)):
        average = (average * (period - 1) + true_ranges[i]) / period
        result[i] = average
    return result
