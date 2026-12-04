#!/usr/bin/env python3
"""Independent NSE short-side research scanner.

Run from the StockMonitor root:
    python day-trader-skill/trader-scanner/shorts.py day
    python day-trader-skill/trader-scanner/shorts.py swing

The scanner uses completed candles only. It reports research setups, not orders.
"""

import argparse
import csv
import datetime
import io
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from trader_market import (  # noqa: E402
    IST, MARKET_CLOSE, MARKET_OPEN, MarketDataError, completed_bars, ema, epoch_to_ist,
    fetch_history, latest_completed_session, latest_intraday_session, load_holidays,
    SYMBOL_RE, trading_day,
)

# NSE publishes this contract reference file directly. It includes both stock
# and index underlyings, so parse the symbol/name columns and exclude indices.
NSE_FO_UNIVERSE_URL = "https://nsearchives.nseindia.com/content/fo/fo_mktlots.csv"
NSE_FO_INDEX_SYMBOLS = {
    "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "NIFTY", "NIFTYNXT50",
    "NIFTY50", "NIFTYIT", "NIFTYCPSE", "NIFTYPSE", "NIFTYINFRA",
    "NIFTYENERGY", "NIFTYFMCG", "NIFTYAUTO", "NIFTYMETAL", "NIFTYPHARMA",
    "NIFTYREALTY", "NIFTYMEDIA", "NIFTYCOMMODITIES", "NIFTYCONSUMPTION",
    "NIFTY100", "NIFTY200", "NIFTY500", "NIFTY100LOWVOL30",
    "NIFTYALPHA50", "NIFTYALPHA", "NIFTY MID SELECT",
}
MIN_FO_STOCKS = 50
DEFAULT_CALENDAR = os.path.join(ROOT, "trader", "nse_calendar.json")
DEFAULT_DAY_OUTPUT = os.path.join(ROOT, "trader", "dayshorts.json")
DEFAULT_SWING_OUTPUT = os.path.join(ROOT, "trader", "swingshorts.json")
YAHOO_HOSTS = ("query2.finance.yahoo.com", "query1.finance.yahoo.com")
USER_AGENT = "Mozilla/5.0 (compatible; StockMonitor/1.0)"
INTRADAY_INTERVAL_MINUTES = 5
DEFAULT_PAUSE = 0.25
SWING_LOOKBACK = 20
SWING_STALE_RETRY_BACKOFF = (1.0, 3.0)


class ShortsError(Exception):
    pass


def now_ist(value=None):
    value = value or datetime.datetime.now(IST)
    if value.tzinfo is None:
        value = value.replace(tzinfo=IST)
    return value.astimezone(IST)


def parse_nse_fo_universe(text):
    # Keep accepting the former API payload for callers/tests that still pass
    # it, while the live fetch below uses NSE's published lot-size CSV.
    if str(text).lstrip().startswith("{"):
        return _parse_nse_fo_api_universe(text)
    try:
        reader = csv.DictReader(io.StringIO(text))
        if not reader.fieldnames:
            raise ShortsError("NSE F&O lot-size file has no header")
        fields = {name.strip().upper(): name for name in reader.fieldnames if name}
        symbol_field = fields.get("SYMBOL")
        name_field = fields.get("UNDERLYING")
        if not symbol_field or not name_field:
            raise ShortsError("NSE F&O lot-size file is missing SYMBOL or UNDERLYING")
        rows, seen = [], set()
        for raw in reader:
            symbol = str(raw.get(symbol_field) or "").strip().upper()
            company_name = str(raw.get(name_field) or "").strip()
            if symbol == "SYMBOL":
                continue
            if not symbol and not company_name:
                continue
            if (symbol in NSE_FO_INDEX_SYMBOLS or " " in symbol
                    or company_name.upper().startswith("NIFTY ")):
                continue
            if not SYMBOL_RE.fullmatch(symbol) or not company_name or symbol in seen:
                raise ShortsError("NSE F&O lot-size file contains an invalid or duplicate stock")
            seen.add(symbol)
            rows.append({
                "symbol": symbol,
                "company_name": company_name,
                "yahoo_symbol": symbol + ".NS",
            })
    except csv.Error as exc:
        raise ShortsError("NSE F&O lot-size file is not valid CSV: %s" % exc)
    if len(rows) < MIN_FO_STOCKS:
        raise ShortsError(
            "NSE returned only %d F&O stock underlyings; refusing an incomplete universe"
            % len(rows)
        )
    return sorted(rows, key=lambda row: row["symbol"])


def _parse_nse_fo_api_universe(text):
    try:
        document = json.loads(text)
        raw_rows = document["data"]["UnderlyingList"]
    except (ValueError, KeyError, TypeError):
        raise ShortsError("NSE response is not a valid F&O underlying list")
    if not isinstance(raw_rows, list):
        raise ShortsError("NSE F&O underlying list is not an array")

    rows, seen = [], set()
    for raw in raw_rows:
        if not isinstance(raw, dict):
            raise ShortsError("NSE F&O underlying list contains an invalid row")
        symbol = str(raw.get("symbol") or "").strip().upper()
        company_name = str(raw.get("underlying") or "").strip()
        if not SYMBOL_RE.fullmatch(symbol) or not company_name or symbol in seen:
            raise ShortsError("NSE F&O underlying list contains an invalid or duplicate stock")
        seen.add(symbol)
        rows.append({
            "symbol": symbol,
            "company_name": company_name,
            "yahoo_symbol": symbol + ".NS",
        })
    if len(rows) < MIN_FO_STOCKS:
        raise ShortsError(
            "NSE returned only %d F&O stock underlyings; refusing an incomplete universe"
            % len(rows)
        )
    return sorted(rows, key=lambda row: row["symbol"])


def fetch_nse_fo_universe(timeout=30):
    """Download NSE's published F&O lot-size file and extract stock underlyings."""
    request = urllib.request.Request(
        NSE_FO_UNIVERSE_URL,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/csv,text/plain,*/*",
            "Referer": "https://www.nseindia.com/",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            text = response.read().decode("utf-8", "replace")
    except (urllib.error.URLError, OSError) as exc:
        raise ShortsError("could not download NSE F&O stock universe: %s" % exc)
    return parse_nse_fo_universe(text)


def select_rows(rows, symbols=None, limit=None):
    by_symbol = {row["symbol"]: row for row in rows}
    selected, seen = [], set()
    if symbols:
        requested = [part.strip().upper() for part in symbols.replace(",", " ").split() if part.strip()]
        for symbol in requested:
            if symbol.endswith(".NS"):
                symbol = symbol[:-3]
            if symbol not in by_symbol:
                raise ShortsError("%s is not in the NSE F&O stock universe" % symbol)
            if symbol not in seen:
                selected.append(by_symbol[symbol])
                seen.add(symbol)
    else:
        selected = list(rows)
    if limit is not None:
        if limit < 1:
            raise ShortsError("--limit must be a positive integer")
        selected = selected[:limit]
    if not selected:
        raise ShortsError("no NSE symbols selected")
    return selected


def intraday_chart_url(host, yahoo_symbol):
    ticker = urllib.parse.quote(yahoo_symbol, safe=".-")
    query = urllib.parse.urlencode({"range": "5d", "interval": "5m"})
    return "https://%s/v8/finance/chart/%s?%s" % (host, ticker, query)


def fetch_intraday_history(row, timeout=20):
    """Fetch full 5-minute OHLCV so VWAP and price-action patterns are measurable."""
    last_error = "no response"
    for host in YAHOO_HOSTS:
        request = urllib.request.Request(
            intraday_chart_url(host, row["yahoo_symbol"]),
            headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                document = json.loads(response.read().decode("utf-8", "replace"))
            chart = document.get("chart") if isinstance(document, dict) else None
            results = chart.get("result") if isinstance(chart, dict) else None
            if not results:
                error = (chart or {}).get("error") or {}
                raise ShortsError(
                    "Yahoo has no intraday data: %s"
                    % (error.get("description") or error.get("code") or "unknown ticker")
                )
            result = results[0]
            actual = str((result.get("meta") or {}).get("symbol") or "").upper()
            if actual and actual != row["yahoo_symbol"].upper():
                raise ShortsError(
                    "Yahoo returned %s while %s was requested"
                    % (actual, row["yahoo_symbol"])
                )
            quote = ((result.get("indicators") or {}).get("quote") or [{}])[0] or {}
            timestamps = result.get("timestamp") or []
            bars = []
            for index, stamp in enumerate(timestamps):
                values = {}
                for key in ("open", "high", "low", "close", "volume"):
                    series = quote.get(key) or []
                    values[key] = series[index] if index < len(series) else None
                if stamp is None or any(values[key] is None for key in ("open", "high", "low", "close")):
                    continue
                local = epoch_to_ist(stamp)
                bars.append({
                    "timestamp": int(stamp),
                    "start": local,
                    "date": local.date(),
                    "open": float(values["open"]),
                    "high": float(values["high"]),
                    "low": float(values["low"]),
                    "close": float(values["close"]),
                    "volume": float(values["volume"]) if values["volume"] is not None else 0.0,
                })
            if not bars:
                raise ShortsError("Yahoo returned no complete intraday OHLC bars")
            return bars
        except urllib.error.HTTPError as exc:
            last_error = "Yahoo HTTP %d" % exc.code
            if exc.code < 500 and exc.code != 429:
                break
        except urllib.error.URLError as exc:
            last_error = "Yahoo network error: %s" % getattr(exc, "reason", exc)
        except (ValueError, ShortsError) as exc:
            last_error = str(exc)
    raise ShortsError(last_error)


def completed_intraday_bars(raw_bars, day, interval_minutes, now=None):
    """Filter to completed regular-session candles aligned to the NSE session open."""
    if interval_minutes not in (5, 15):
        raise ShortsError("intraday interval must be 5 or 15 minutes")
    current = now_ist(now).replace(tzinfo=None)
    step = datetime.timedelta(minutes=interval_minutes)
    out = []
    for bar in raw_bars:
        start = bar["start"]
        if start.date() != day or start.second or start.microsecond:
            continue
        offset = (start.hour * 60 + start.minute) - (MARKET_OPEN.hour * 60 + MARKET_OPEN.minute)
        if offset < 0 or offset % interval_minutes:
            continue
        if start.time() < MARKET_OPEN or start + step > datetime.datetime.combine(day, MARKET_CLOSE):
            continue
        if start + step > current:
            continue
        out.append(dict(bar, end=start + step))
    return sorted(out, key=lambda item: item["start"])


def aggregate_15m(bars):
    """Aggregate complete, contiguous groups of three 5-minute candles."""
    groups = {}
    for bar in bars:
        day = bar["start"].date()
        offset = (bar["start"].hour * 60 + bar["start"].minute) - (
            MARKET_OPEN.hour * 60 + MARKET_OPEN.minute
        )
        if offset < 0:
            continue
        start = datetime.datetime.combine(day, MARKET_OPEN) + datetime.timedelta(
            minutes=(offset // 15) * 15
        )
        groups.setdefault(start, []).append(bar)

    out = []
    five = datetime.timedelta(minutes=5)
    for start in sorted(groups):
        group = sorted(groups[start], key=lambda item: item["start"])
        if len(group) != 3 or any(
            group[index]["start"] + five != group[index + 1]["start"]
            for index in range(2)
        ):
            continue
        out.append({
            "start": start,
            "end": start + datetime.timedelta(minutes=15),
            "date": start.date(),
            "open": group[0]["open"],
            "high": max(item["high"] for item in group),
            "low": min(item["low"] for item in group),
            "close": group[-1]["close"],
            "volume": sum(item["volume"] for item in group),
        })
    return out


def _relative_volume(bars, lookback=20):
    if len(bars) < 2:
        return None
    sample = bars[max(0, len(bars) - lookback - 1):-1]
    if not sample:
        return None
    average = sum(bar.get("volume") or 0 for bar in sample) / len(sample)
    latest = bars[-1].get("volume") or 0
    return round(latest / average, 2) if average else None


def _session_vwap(bars):
    cumulative_pv = 0.0
    cumulative_volume = 0.0
    values = []
    for bar in bars:
        volume = bar.get("volume") or 0
        typical = (bar["high"] + bar["low"] + bar["close"]) / 3.0
        cumulative_pv += typical * volume
        cumulative_volume += volume
        values.append(cumulative_pv / cumulative_volume if cumulative_volume else None)
    return values


def _bear_flag_breakdown(bars, minimum_drop=0.01, interval_minutes=5):
    """A sharp decline, shallow 3-8 bar pause, then a completed close below the flag."""
    if len(bars) < 9:
        return None
    latest = bars[-1]
    for flag_length in range(3, min(8, len(bars) - 5) + 1):
        flag = bars[-flag_length - 1:-1]
        pole_end = len(bars) - flag_length - 1
        pole = bars[pole_end - 5:pole_end]
        if len(flag) != flag_length or len(pole) != 5:
            continue
        pattern = bars[pole_end - 5:]
        step = datetime.timedelta(minutes=interval_minutes)
        if any(pattern[index]["start"] + step != pattern[index + 1]["start"]
               for index in range(len(pattern) - 1)):
            continue
        pole_start = pole[0]["close"]
        pole_low = min(bar["low"] for bar in pole)
        decline = (pole_start - pole_low) / pole_start if pole_start else 0
        depth = pole_start - pole_low
        if decline < minimum_drop or depth <= 0:
            continue
        retracement = (max(bar["high"] for bar in flag) - pole_low) / depth
        flag_floor = min(bar["low"] for bar in flag)
        if 0 <= retracement <= 0.5 and latest["close"] < flag_floor:
            return round(flag_floor, 2)
    return None


def intraday_setups(bars, interval_minutes, lookback=3):
    """Return bearish patterns from the latest completed intraday candle."""
    if len(bars) < lookback + 1:
        return [], {}
    latest = bars[-1]
    previous = bars[-lookback - 1:-1]
    step = datetime.timedelta(minutes=interval_minutes)
    if any(previous[index]["start"] + step != previous[index + 1]["start"]
           for index in range(len(previous) - 1)):
        return [], {}
    if previous[-1]["start"] + step != latest["start"]:
        return [], {}

    setups, levels = [], {}
    support = min(bar["low"] for bar in previous)
    resistance = max(bar["high"] for bar in previous)
    if latest["close"] < support:
        setups.append("support_breakdown")
        levels["support_breakdown"] = round(support, 2)
    if latest["high"] > resistance and latest["close"] < resistance:
        setups.append("failed_breakout")
        levels["failed_breakout"] = round(resistance, 2)

    vwap = _session_vwap(bars)[-1]
    if vwap is not None and latest["high"] >= vwap and latest["close"] < vwap:
        setups.append("vwap_rejection")
        levels["vwap"] = round(vwap, 2)

    flag_floor = _bear_flag_breakdown(bars, interval_minutes=interval_minutes)
    if flag_floor is not None:
        setups.append("bear_flag")
        levels["bear_flag"] = flag_floor
    return setups, levels


def _swing_bear_flag(bars):
    """Detect a completed daily close breaking a shallow flag after a five-day selloff."""
    if len(bars) < 9:
        return None
    latest = bars[-1]
    for flag_length in range(3, 9):
        flag = bars[-flag_length - 1:-1]
        pole_end = len(bars) - flag_length - 1
        pole = bars[pole_end - 5:pole_end]
        if len(flag) != flag_length or len(pole) != 5:
            continue
        pole_start = pole[0]["close"]
        pole_low = min(bar["low"] for bar in pole)
        depth = pole_start - pole_low
        if pole_start <= 0 or depth / pole_start < 0.05:
            continue
        retracement = (max(bar["high"] for bar in flag) - pole_low) / depth
        flag_floor = min(bar["low"] for bar in flag)
        if 0 <= retracement <= 0.5 and latest["close"] < flag_floor:
            return round(flag_floor, 2)
    return None


def swing_setups(daily_bars, weekly_bars):
    """Return bearish daily setups plus weekly/daily trend context."""
    if len(daily_bars) < SWING_LOOKBACK + 1:
        return [], {}, "insufficient history"
    latest = daily_bars[-1]
    previous = daily_bars[-SWING_LOOKBACK - 1:-1]
    support = min(bar["low"] for bar in previous)
    resistance = max(bar["high"] for bar in previous)
    setups, levels = [], {}

    if latest["close"] < support:
        setups.append("support_breakdown")
        levels["support_breakdown"] = round(support, 2)
    if latest["high"] > resistance and latest["close"] < resistance:
        setups.append("failed_breakout")
        levels["failed_breakout"] = round(resistance, 2)
    flag_floor = _swing_bear_flag(daily_bars)
    if flag_floor is not None:
        setups.append("bear_flag")
        levels["bear_flag"] = flag_floor
    levels["support"] = round(support, 2)
    levels["resistance"] = round(resistance, 2)

    daily_closes = [bar["close"] for bar in daily_bars]
    weekly_closes = [bar["close"] for bar in weekly_bars]
    daily_ema20 = ema(daily_closes, 20)[-1] if len(daily_closes) >= 20 else None
    daily_ema50 = ema(daily_closes, 50)[-1] if len(daily_closes) >= 50 else None
    weekly_ema20 = ema(weekly_closes, 20)[-1] if len(weekly_closes) >= 20 else None
    weekly_ema50 = ema(weekly_closes, 50)[-1] if len(weekly_closes) >= 50 else None
    daily_bearish = daily_ema20 is not None and daily_ema50 is not None and (
        latest["close"] < daily_ema20 < daily_ema50
    )
    weekly_bearish = weekly_ema20 is not None and weekly_ema50 is not None and (
        weekly_closes[-1] < weekly_ema20 < weekly_ema50
    )
    trend = "bearish" if weekly_bearish else "mixed"
    metrics = {
        "support": round(support, 2),
        "resistance": round(resistance, 2),
        "daily_ema20": round(daily_ema20, 2) if daily_ema20 is not None else None,
        "daily_ema50": round(daily_ema50, 2) if daily_ema50 is not None else None,
        "weekly_ema20": round(weekly_ema20, 2) if weekly_ema20 is not None else None,
        "weekly_ema50": round(weekly_ema50, 2) if weekly_ema50 is not None else None,
        "daily_bearish": daily_bearish,
        "weekly_bearish": weekly_bearish,
        "relative_volume": _relative_volume(daily_bars),
        "setup_levels": levels,
    }
    return setups, metrics, trend


def _intraday_hit(row, interval, bars, previous_close=None):
    setups, levels = intraday_setups(bars, interval)
    if not setups:
        return None
    latest = bars[-1]
    daily_change_pct = (
        round((latest["close"] / previous_close - 1) * 100, 2)
        if previous_close is not None and previous_close > 0 else None
    )
    return {
        "symbol": row["symbol"],
        "company_name": row["company_name"],
        "yahoo_symbol": row["yahoo_symbol"],
        "timeframe": "%dm" % interval,
        "setups": setups,
        "score": min(100, 25 * len(setups)),
        "latest_price": round(latest["close"], 2),
        "daily_change_pct": daily_change_pct,
        "signal_bias": "bearish",
        "reference_level": next(iter(levels.values()), None),
        "levels": levels,
        "relative_volume": _relative_volume(bars),
        "bar_closed_at": latest["end"].strftime("%Y-%m-%d %H:%M"),
        "signal_explanation": (
            "Completed %dm candle: %s. Score is 25 points per confirmed pattern."
            % (interval, ", ".join(setups))
        ),
    }


def scan_intraday(raw_by_symbol, rows, now=None, holidays=None,
                  min_score=0, min_rv=0.0):
    local_now = now_ist(now)
    calendar = holidays if holidays is not None else load_holidays(DEFAULT_CALENDAR)
    is_session, reason = trading_day(local_now.date(), calendar)
    session_day = latest_intraday_session(
        local_now.astimezone(datetime.timezone.utc), calendar
    )
    counts = {"requested": len(rows), "scanned": 0, "failed": 0, "5m": 0, "15m": 0}
    counts["signal_session_date"] = session_day.isoformat()

    hits = []
    for row in rows:
        raw_bars = raw_by_symbol.get(row["symbol"])
        if not raw_bars:
            continue
        bars_5m = completed_intraday_bars(raw_bars, session_day, 5, local_now)
        bars_15m = aggregate_15m(bars_5m)
        prior_dates = sorted({bar["start"].date() for bar in raw_bars
                              if bar["start"].date() < session_day}, reverse=True)
        previous_close = None
        for prior_day in prior_dates:
            prior_bars = completed_intraday_bars(raw_bars, prior_day, 5, local_now)
            if prior_bars:
                previous_close = prior_bars[-1]["close"]
                break
        if bars_5m:
            counts["scanned"] += 1
        for interval, bars in ((5, bars_5m), (15, bars_15m)):
            hit = _intraday_hit(row, interval, bars, previous_close)
            if hit and hit["score"] >= min_score and hit["relative_volume"] >= min_rv:
                hits.append(hit)
                counts["%dm" % interval] += 1
    hits.sort(key=lambda hit: (-hit["score"], hit["symbol"], hit["timeframe"]))
    if not is_session:
        status = reason
    elif local_now.time() < MARKET_OPEN:
        status = "Before NSE session"
    elif local_now.time() >= MARKET_CLOSE:
        status = "NSE session closed"
    else:
        status = "NSE session in progress"
    return hits, counts, status


def scan_swing(history_by_symbol, rows, now_utc=None, holidays=None):
    now_utc = now_utc or datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    calendar = holidays if holidays is not None else load_holidays(DEFAULT_CALENDAR)
    hits, counts, dates = [], {"requested": len(rows), "scanned": 0}, []
    for row in rows:
        history = history_by_symbol.get(row["symbol"])
        if not history:
            continue
        daily = completed_bars(history.get("bars", []), now_utc, "1d", calendar)
        weekly = completed_bars(history.get("bars", []), now_utc, "1wk", calendar)
        if len(daily) < SWING_LOOKBACK + 1:
            continue
        counts["scanned"] += 1
        latest = daily[-1]
        dates.append(latest["date"])
        setups, metrics, trend = swing_setups(daily, weekly)
        if not setups:
            continue
        daily_bearish = metrics["daily_bearish"]
        weekly_bearish = metrics["weekly_bearish"]
        score = min(100, 20 * len(setups) + (15 if weekly_bearish else 0) +
                    (10 if daily_bearish else 0))
        hits.append({
            "symbol": row["symbol"],
            "company_name": row["company_name"],
            "yahoo_symbol": row["yahoo_symbol"],
            "setups": setups,
            "score": score,
            "latest_price": round(latest["close"], 2),
            "daily_change_pct": round(
                (latest["close"] / daily[-2]["close"] - 1) * 100, 2
            ) if daily[-2]["close"] else None,
            "reference_level": next(
                (metrics["setup_levels"][key] for key in setups
                 if key in metrics["setup_levels"]),
                None,
            ),
            "levels": metrics["setup_levels"],
            "relative_volume": metrics["relative_volume"],
            "daily_trend": "bearish" if daily_bearish else "mixed",
            "weekly_trend": trend,
            "daily_ema20": metrics["daily_ema20"],
            "daily_ema50": metrics["daily_ema50"],
            "weekly_ema20": metrics["weekly_ema20"],
            "weekly_ema50": metrics["weekly_ema50"],
            "signal_date": latest["date"],
            "signal_explanation": (
                "%s; daily trend %s, weekly trend %s. Score = 20 per setup, "
                "+15 for bearish weekly EMA20/50, +10 for bearish daily EMA20/50."
                % (", ".join(setups), "bearish" if daily_bearish else "mixed", trend)
            ),
        })
    hits.sort(key=lambda hit: (-hit["score"], hit["symbol"]))
    return hits, counts, max(dates) if dates else None


def fetch_day_rows(rows, pause=DEFAULT_PAUSE, request_history=None):
    fetcher = request_history or fetch_intraday_history
    data, failures = {}, {}
    for index, row in enumerate(rows):
        if index and pause:
            time.sleep(pause)
        try:
            data[row["symbol"]] = fetcher(row)
        except (ShortsError, OSError) as exc:
            failures[row["symbol"]] = str(exc)
    return data, failures


def _latest_completed_history_date(history, now_utc, holidays):
    bars = completed_bars(history.get("bars", []), now_utc, "1d", holidays)
    dates = [bar.get("date") for bar in bars if bar.get("date")]
    return max(dates) if dates else None


def fetch_swing_rows(rows, pause=DEFAULT_PAUSE, request_history=None, now_utc=None,
                     holidays=None, expected_date=None):
    """Fetch daily histories, retry stale dates, and annotate per-symbol freshness."""
    fetcher = request_history or fetch_history
    symbols = {row["symbol"] for row in rows}
    data, failures = {}, {}
    check_time = now_utc or datetime.datetime.now(datetime.timezone.utc)
    calendar = holidays if holidays is not None else load_holidays(DEFAULT_CALENDAR)
    expected = expected_date or latest_completed_session(check_time, calendar)
    expected_iso = expected.isoformat()
    for index, row in enumerate(rows):
        symbol = row["symbol"]
        if index and pause:
            time.sleep(pause)
        history = None
        actual_date = None
        raw_latest_date = None
        last_error = None
        attempts = 0
        for attempt in range(len(SWING_STALE_RETRY_BACKOFF) + 1):
            if attempt:
                time.sleep(SWING_STALE_RETRY_BACKOFF[attempt - 1])
            attempts += 1
            try:
                if request_history is None:
                    fetched = fetcher(
                        symbol, "1d", "2y", symbols, pause=0, host_offset=attempt
                    )
                else:
                    fetched = fetcher(symbol, "1d", "2y", symbols, pause=0)
                bars = fetched.get("bars", [])
                raw_dates = [bar.get("date") for bar in bars if bar.get("date")]
                raw_latest_date = max(raw_dates) if raw_dates else None
                actual_date = _latest_completed_history_date(fetched, check_time, calendar)
                history = dict(fetched)
                last_error = None
                if actual_date == expected_iso:
                    break
                last_error = (
                    "latest completed daily bar %s; expected %s"
                    % (actual_date or "unavailable", expected_iso)
                )
            except MarketDataError as exc:
                last_error = str(exc)
            if attempt == len(SWING_STALE_RETRY_BACKOFF):
                break

        if history is None:
            failures[symbol] = last_error or "no daily history returned"
            continue
        history["company_name"] = row["company_name"]
        history["_swing_freshness"] = {
            "expected_date": expected_iso,
            "actual_date": actual_date,
            "raw_latest_date": raw_latest_date,
            "status": "fresh" if actual_date == expected_iso else "stale",
            "attempts": attempts,
        }
        if last_error:
            history["_swing_freshness"]["last_error"] = last_error
        data[symbol] = history
    return data, failures


def build_swing_freshness(rows, histories, failures, expected_date):
    """Summarize freshness across every requested symbol, independently of scan counts."""
    expected_iso = expected_date.isoformat()
    actual_dates, stale_symbols = [], {}
    ticker_dates = {}
    retry_count = 0
    fresh_count = 0
    for row in rows:
        symbol = row["symbol"]
        history = histories.get(symbol)
        meta = (history or {}).get("_swing_freshness") or {}
        actual = meta.get("actual_date")
        ticker_status = meta.get("status") or "unavailable"
        retry_count += max(0, int(meta.get("attempts") or 1) - 1)
        if actual:
            actual_dates.append(actual)
        if actual == expected_iso and symbol not in failures and ticker_status == "fresh":
            fresh_count += 1
        else:
            stale_symbols[symbol] = actual
        ticker_dates[symbol] = {
            "status": ticker_status,
            "expected_date": expected_iso,
            "actual_date": actual,
            "raw_latest_date": meta.get("raw_latest_date"),
            "attempts": meta.get("attempts", 0),
        }
        if symbol in failures:
            ticker_dates[symbol]["error"] = failures[symbol]
        elif meta.get("last_error"):
            ticker_dates[symbol]["last_error"] = meta["last_error"]

    return {
        "status": "fresh" if not stale_symbols else "stale",
        "expected_date": expected_iso,
        # Conservative coverage date: the oldest latest-bar date among symbols.
        "actual_date": min(actual_dates) if len(actual_dates) == len(rows) else None,
        "requested_ticker_count": len(rows),
        "validated_ticker_count": len(actual_dates),
        "fresh_ticker_count": fresh_count,
        "stale_ticker_count": len(stale_symbols),
        "stale_tickers": stale_symbols,
        "ticker_dates": ticker_dates,
        "retry_count": retry_count,
    }


def write_json(path, document):
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(document, handle, indent=2, ensure_ascii=False)
        handle.write("\n")


def run(mode, calendar_path=DEFAULT_CALENDAR, symbols=None, limit=None,
        pause=DEFAULT_PAUSE, now=None,
        request_history=None, min_score=0, min_rv=0.0):
    all_rows = fetch_nse_fo_universe()
    rows = select_rows(all_rows, symbols, limit)
    local_now = now_ist(now)
    try:
        holidays = load_holidays(calendar_path)
    except MarketDataError as exc:
        raise ShortsError(str(exc))

    freshness = None
    signal_session_date = None
    if mode == "day":
        histories, failures = fetch_day_rows(rows, pause, request_history)
        hits, counts, status = scan_intraday(histories, rows, local_now, holidays,
                                             min_score=min_score, min_rv=min_rv)
        signal_session_date = counts["signal_session_date"]
        output = DEFAULT_DAY_OUTPUT
        as_of = local_now.isoformat(timespec="minutes")
        counts["failed"] = len(failures)
        setup_type = "intraday short setups"
    elif mode == "swing":
        now_utc = local_now.astimezone(datetime.timezone.utc).replace(tzinfo=None)
        expected_date = latest_completed_session(now_utc, holidays)
        histories, failures = fetch_swing_rows(
            rows, pause, request_history, now_utc, holidays, expected_date
        )
        hits, counts, signal_date = scan_swing(histories, rows, now_utc, holidays)
        freshness = build_swing_freshness(rows, histories, failures, expected_date)
        output = DEFAULT_SWING_OUTPUT
        as_of = "%s close IST" % freshness["actual_date"] if freshness["actual_date"] else None
        status = "NSE swing research"
        counts["failed"] = len(failures)
        setup_type = "daily/weekly short setups"
    else:
        raise ShortsError("mode must be day or swing")

    return {
        "scanner": "NSE F&O short-side research",
        "mode": mode,
        "source": "Yahoo Finance (unofficial)",
        "exchange": "NSE India",
        "universe_name": "NSE F&O stock underlyings",
        "universe_source": NSE_FO_UNIVERSE_URL,
        "fo_universe_size": len(all_rows),
        "timezone": "Asia/Kolkata",
        "currency": "INR",
        "created_at": datetime.datetime.now(datetime.timezone.utc).replace(
            microsecond=0
        ).isoformat().replace("+00:00", "Z"),
        "as_of": as_of,
        "freshness": freshness,
        "market_status": status,
        "signal_session_date": signal_session_date,
        "universe": len(rows),
        "scanned": counts.get("scanned", 0),
        "failed": counts["failed"],
        "failed_symbols": failures,
        "setup_type": setup_type,
        "note": (
            "Research only, not financial advice. Short-sale availability and overnight "
            "eligibility depend on the instrument, exchange segment, and broker."
        ),
        "hits": hits,
        "counts": counts,
        "default_output": output,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description="Independent NSE F&O short-side setup scanner.")
    parser.add_argument("mode", choices=("day", "swing"), help="intraday or daily/weekly setups")
    parser.add_argument("--symbols", help="comma- or space-separated NSE F&O stock symbols")
    parser.add_argument("--limit", type=int, help="scan only the first N symbols")
    parser.add_argument("--calendar", default=DEFAULT_CALENDAR, help="NSE holidays JSON")
    parser.add_argument("--out", help="JSON output path (mode-specific default)")
    parser.add_argument("--pause", type=float, default=DEFAULT_PAUSE,
                        help="seconds between Yahoo requests")
    parser.add_argument("--min-score", type=int, default=0,
                        help="minimum setup score to publish (0 = all)")
    parser.add_argument("--min-rv", type=float, default=0.0,
                        help="minimum relative volume on breakout bar (0 = all)")
    args = parser.parse_args(argv)
    if args.pause < 0:
        parser.error("--pause cannot be negative")
    try:
        document = run(
            args.mode, args.calendar, args.symbols, args.limit, args.pause,
            min_score=args.min_score, min_rv=args.min_rv
        )
        output = args.out or document["default_output"]
        write_json(output, document)
    except (ShortsError, MarketDataError, OSError) as exc:
        print("shorts.py: %s" % exc, file=sys.stderr)
        return 1
    print("Scanned %s of %s requested symbols; found %s %s."
          % (document["scanned"], document["universe"], len(document["hits"]),
             document["setup_type"]))
    print("As of %s. Wrote %s." % (document["as_of"] or "no completed data", output))
    print(document["note"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
