#!/usr/bin/env python3
"""NSE intraday breakout research scanner using completed 5m and 15m candles.

Run from the day-trader-skill repository root:
    python trader-scanner/day_stocks.py

The scanner is separate from the daily/weekly swing scanner and never places
orders. Yahoo Finance intraday data is unofficial and may be delayed.
"""

import argparse
import datetime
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
    IST, MarketDataError, epoch_to_ist, latest_intraday_session, load_holidays,
    read_nifty500, trading_day,
)

DEFAULT_UNIVERSE = os.path.join(ROOT, "trader", "universe.csv")
DEFAULT_OUTPUT = os.path.join(ROOT, "trader", "daystocks.json")
DEFAULT_CALENDAR = os.path.join(ROOT, "trader", "nse_calendar.json")
TIMEFRAMES = {"5m": 5, "15m": 15}
SPARK_MAX = 20
DEFAULT_LOOKBACK = 3
DEFAULT_PAUSE = 0.25
YAHOO_HOSTS = ("query2.finance.yahoo.com", "query1.finance.yahoo.com")
USER_AGENT = "Mozilla/5.0 (compatible; StockMonitor/1.0)"
MARKET_OPEN = datetime.time(9, 15)
MARKET_CLOSE = datetime.time(15, 30)


class DayStocksError(Exception):
    pass


def _now_ist(now=None):
    value = now or datetime.datetime.now(IST)
    if value.tzinfo is None:
        value = value.replace(tzinfo=IST)
    return value.astimezone(IST)


def _market_status(now, is_session, reason=""):
    if not is_session:
        return reason
    local_time = now.astimezone(IST).time()
    if local_time < MARKET_OPEN:
        return "Before NSE session"
    if local_time >= MARKET_CLOSE:
        return "NSE session closed"
    return "NSE session in progress"


def spark_url(host, yahoo_symbols, interval):
    query = urllib.parse.urlencode({
        "symbols": ",".join(yahoo_symbols),
        "range": "5d",
        "interval": interval,
    })
    return "https://%s/v7/finance/spark?%s" % (host, query)


def _series_from_response(response):
    timestamps = response.get("timestamp") or []
    quote = ((response.get("indicators") or {}).get("quote") or [{}])[0] or {}

    def values(key):
        source = quote.get(key)
        if not isinstance(source, list):
            return [None] * len(timestamps)
        return list(source[:len(timestamps)]) + [None] * max(0, len(timestamps) - len(source))

    return {
        "t": list(timestamps),
        "o": values("open"),
        "h": values("high"),
        "l": values("low"),
        "c": values("close"),
        "v": values("volume"),
    }


def parse_spark(document, rows):
    """Parse Yahoo's spark payload and map explicit .NS tickers to NSE symbols."""
    spark = document.get("spark") if isinstance(document, dict) else None
    if not isinstance(spark, dict):
        raise DayStocksError("Yahoo returned an unexpected spark response")

    wanted = {row["yahoo_symbol"].upper(): row["symbol"] for row in rows}
    found = {}
    for item in spark.get("result") or []:
        responses = item.get("response") or []
        if not responses:
            continue
        response = responses[0]
        yahoo_symbol = str(
            item.get("symbol") or (response.get("meta") or {}).get("symbol") or ""
        ).upper()
        symbol = wanted.get(yahoo_symbol)
        if symbol:
            series = _series_from_response(response)
            if series["t"] and any(value is not None for value in series["c"]):
                found[symbol] = series
    if spark.get("error") and not found:
        error = spark["error"]
        raise DayStocksError(
            "Yahoo spark: %s" % (error.get("description") or error.get("code") or error)
        )
    return found


def _fetch_batch(rows, interval, timeout=20):
    yahoo_symbols = [row["yahoo_symbol"] for row in rows]
    last_error = "no response"
    for host in YAHOO_HOSTS:
        request = urllib.request.Request(
            spark_url(host, yahoo_symbols, interval),
            headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                document = json.loads(response.read().decode("utf-8", "replace"))
            return parse_spark(document, rows), None
        except urllib.error.HTTPError as exc:
            last_error = "Yahoo HTTP %d" % exc.code
            if exc.code < 500 and exc.code != 429:
                break
        except (urllib.error.URLError, OSError) as exc:
            last_error = "Yahoo network error: %s" % getattr(exc, "reason", exc)
        except (ValueError, DayStocksError) as exc:
            last_error = str(exc)
    return {}, last_error


def chart_url(host, row, interval):
    ticker = urllib.parse.quote(row["yahoo_symbol"], safe=".-")
    query = urllib.parse.urlencode({"range": "5d", "interval": interval})
    return "https://%s/v8/finance/chart/%s?%s" % (host, ticker, query)


def _fetch_chart(row, interval, timeout=20):
    last_error = "no response"
    for host in YAHOO_HOSTS:
        request = urllib.request.Request(
            chart_url(host, row, interval),
            headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                document = json.loads(response.read().decode("utf-8", "replace"))
            chart = document.get("chart") if isinstance(document, dict) else None
            results = chart.get("result") if isinstance(chart, dict) else None
            if not results:
                error = (chart or {}).get("error") or {}
                raise DayStocksError(
                    "Yahoo chart has no data: %s"
                    % (error.get("description") or error.get("code") or "unknown ticker")
                )
            result = results[0]
            actual = str((result.get("meta") or {}).get("symbol") or "").upper()
            if actual and actual != row["yahoo_symbol"].upper():
                raise DayStocksError(
                    "Yahoo returned %s while %s was requested"
                    % (actual, row["yahoo_symbol"])
                )
            series = _series_from_response(result)
            if not series["t"] or not any(value is not None for value in series["h"]):
                raise DayStocksError("Yahoo chart returned no usable OHLC history")
            return series
        except urllib.error.HTTPError as exc:
            last_error = "Yahoo HTTP %d" % exc.code
            if exc.code < 500 and exc.code != 429:
                break
        except urllib.error.URLError as exc:
            last_error = "Yahoo network error: %s" % getattr(exc, "reason", exc)
        except (ValueError, DayStocksError) as exc:
            last_error = str(exc)
    raise DayStocksError(last_error)


def fetch_intraday(rows, interval, pause=DEFAULT_PAUSE, request_batch=None):
    """Fetch intraday data in Yahoo's 20-symbol batches.

    Returns ({NSE symbol: series}, {NSE symbol: error}).
    """
    if interval not in TIMEFRAMES:
        raise DayStocksError("interval must be 5m or 15m")
    fetch_batch = request_batch or _fetch_batch
    data, failed = {}, {}
    batches = [rows[index:index + SPARK_MAX] for index in range(0, len(rows), SPARK_MAX)]
    for index, batch in enumerate(batches):
        if index and pause:
            time.sleep(pause)
        found, error = fetch_batch(batch, interval)
        for row in batch:
            symbol = row["symbol"]
            if symbol in found:
                data[symbol] = found[symbol]
            else:
                failed[symbol] = error or "No intraday data returned by Yahoo"
    return data, failed


def fetch_confirmations(rows, interval, pause=DEFAULT_PAUSE, request_chart=None):
    """Fetch full OHLC bars for shortlisted symbols only."""
    fetch_chart = request_chart or _fetch_chart
    data, failed = {}, {}
    for index, row in enumerate(rows):
        if index and pause:
            time.sleep(pause)
        try:
            data[row["symbol"]] = fetch_chart(row, interval)
        except DayStocksError as exc:
            failed[row["symbol"]] = str(exc)
    return data, failed


def completed_session_bars(series, day, interval, now=None):
    """Return aligned, complete regular-session bars for an IST trading date."""
    minutes = TIMEFRAMES.get(interval)
    if minutes is None:
        raise DayStocksError("interval must be 5m or 15m")
    now_local = _now_ist(now).replace(tzinfo=None)
    step = datetime.timedelta(minutes=minutes)
    timestamps = series.get("t") or []
    closes = series.get("c") or []
    highs = series.get("h") or []
    lows = series.get("l") or []
    volumes = series.get("v") or []
    bars = {}

    for index, stamp in enumerate(timestamps):
        if stamp is None or index >= len(closes) or closes[index] is None:
            continue
        local = epoch_to_ist(stamp)
        if local.date() != day or local.second or local.microsecond:
            continue
        minutes_from_open = (local.hour * 60 + local.minute) - (
            MARKET_OPEN.hour * 60 + MARKET_OPEN.minute
        )
        if minutes_from_open < 0 or minutes_from_open % minutes:
            continue
        if local.time() < MARKET_OPEN or local + step > datetime.datetime.combine(day, MARKET_CLOSE):
            continue
        if local + step > now_local:
            continue
        try:
            close = float(closes[index])
            high = float(highs[index]) if index < len(highs) and highs[index] is not None else None
            low = float(lows[index]) if index < len(lows) and lows[index] is not None else None
            volume = float(volumes[index]) if index < len(volumes) and volumes[index] is not None else 0.0
        except (TypeError, ValueError):
            continue
        if (high is not None and low is not None and high < low) or close <= 0 or volume < 0:
            continue
        bars[local] = {
            "start": local,
            "close": close,
            "high": high,
            "low": low,
            "volume": volume,
        }
    return [bars[start] for start in sorted(bars)]


def close_breakout_candidate(bars, interval, lookback=DEFAULT_LOOKBACK):
    """Spark close-only shortlist: any real high breakout must also exceed prior closes."""
    minutes = TIMEFRAMES.get(interval)
    if minutes is None:
        raise DayStocksError("interval must be 5m or 15m")
    if lookback < 1:
        raise DayStocksError("lookback must be positive")
    if len(bars) <= lookback:
        return False
    window = bars[-lookback - 1:]
    step = datetime.timedelta(minutes=minutes)
    if any(window[index]["start"] + step != window[index + 1]["start"]
           for index in range(len(window) - 1)):
        return False
    return window[-1]["close"] > max(bar["close"] for bar in window[:-1])


def breakout_for_latest(bars, interval, lookback=DEFAULT_LOOKBACK):
    """Find a close above the prior N-bar high; incomplete or gapped bars fail closed."""
    minutes = TIMEFRAMES.get(interval)
    if minutes is None:
        raise DayStocksError("interval must be 5m or 15m")
    if lookback < 1:
        raise DayStocksError("lookback must be positive")
    if len(bars) <= lookback:
        return None

    window = bars[-lookback - 1:]
    step = datetime.timedelta(minutes=minutes)
    if any(window[index]["start"] + step != window[index + 1]["start"]
           for index in range(len(window) - 1)):
        return None
    previous = window[:-1]
    latest = window[-1]
    if any(bar["high"] is None for bar in previous):
        return None
    level = max(bar["high"] for bar in previous)
    if latest["close"] <= level:
        return None
    average_volume = sum(bar["volume"] for bar in previous) / lookback
    return {
        "latest_price": round(latest["close"], 2),
        "breakout_level": round(level, 2),
        "breakout_pct": round((latest["close"] / level - 1) * 100, 2),
        "relative_volume": round(latest["volume"] / average_volume, 2) if average_volume else None,
        "bar_volume": int(latest["volume"]),
        "bar_closed_at": (latest["start"] + step).strftime("%Y-%m-%d %H:%M"),
    }


def scan_intraday(data_by_timeframe, rows, now=None, holidays=None, lookback=DEFAULT_LOOKBACK,
                  confirmations=None, min_score=0, min_rv=0.0):
    now_local = _now_ist(now)
    calendar = holidays if holidays is not None else load_holidays(DEFAULT_CALENDAR)
    is_session, reason = trading_day(now_local.date(), calendar)
    session_day = latest_intraday_session(
        now_local.astimezone(datetime.timezone.utc), calendar
    )
    counts = {
        "requested": len(rows),
        "scanned": 0,
        "failed": 0,
        "market_open_day": is_session,
        "market_status": _market_status(now_local, is_session, reason),
        "signal_session_date": session_day.isoformat(),
        "timeframes": {},
    }

    hits = []
    for interval, minutes in TIMEFRAMES.items():
        series_by_symbol = data_by_timeframe.get(interval, {})
        timeframe_scanned = 0
        for row in rows:
            series = series_by_symbol.get(row["symbol"])
            if not series:
                continue
            bars = completed_session_bars(series, session_day, interval, now_local)
            if not bars:
                continue
            timeframe_scanned += 1
            if not close_breakout_candidate(bars, interval, lookback):
                continue
            confirm_series = (
                confirmations.get(interval, {}).get(row["symbol"])
                if confirmations is not None
                else series
            )
            if not confirm_series:
                continue
            confirm_bars = completed_session_bars(
                confirm_series, session_day, interval, now_local
            )
            breakout = breakout_for_latest(confirm_bars, interval, lookback)
            if breakout:
                hit = {
                    "symbol": row["symbol"],
                    "company_name": row["company_name"],
                    "yahoo_symbol": row["yahoo_symbol"],
                    "timeframe": interval,
                    "latest_price": breakout["latest_price"],
                    "breakout_level": breakout["breakout_level"],
                    "breakout_pct": breakout["breakout_pct"],
                    "relative_volume": breakout["relative_volume"],
                    "bar_volume": breakout["bar_volume"],
                    "bar_closed_at": breakout["bar_closed_at"],
                    "lookback_bars": lookback,
                    "explanation": (
                        "Latest completed %s candle closed above the previous %d-candle high."
                        % (interval, lookback)
                    ),
                }
                hit["score"] = min(100, 25)
                if breakout["relative_volume"] is not None and breakout["relative_volume"] >= 1.2:
                    hit["score"] += 25
                if breakout["breakout_pct"] >= 1.0:
                    hit["score"] += 25
                if hit["score"] >= min_score and hit["relative_volume"] is not None and hit["relative_volume"] >= min_rv:
                    hits.append(hit)
                    counts["timeframes"][interval] = counts["timeframes"].get(interval, {"scanned": 0, "hits": 0, "interval_minutes": minutes})
                    counts["timeframes"][interval]["hits"] += 1
        counts["timeframes"][interval] = counts["timeframes"].get(interval, {"scanned": timeframe_scanned, "hits": 0, "interval_minutes": minutes})
        counts["timeframes"][interval]["scanned"] = timeframe_scanned
    counts["scanned"] = max(
        (result["scanned"] for result in counts["timeframes"].values()), default=0
    )
    return sorted(hits, key=lambda hit: (-hit["breakout_pct"], hit["symbol"], hit["timeframe"])), counts


def select_rows(rows, symbols=None, limit=None):
    by_symbol = {row["symbol"]: row for row in rows}
    selected = []
    selected_symbols = set()
    if symbols:
        requested = [value.strip().upper() for value in symbols.replace(",", " ").split() if value.strip()]
        for symbol in requested:
            if symbol.endswith(".NS"):
                symbol = symbol[:-3]
            if symbol not in by_symbol:
                raise DayStocksError("%s is not in the supplied NIFTY 500 universe" % symbol)
            if symbol not in selected_symbols:
                selected.append(by_symbol[symbol])
                selected_symbols.add(symbol)
    else:
        selected = list(rows)
    if limit is not None:
        if limit < 1:
            raise DayStocksError("--limit must be a positive integer")
        selected = selected[:limit]
    if not selected:
        raise DayStocksError("no NSE symbols selected")
    return selected


def write_json(path, document):
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(document, handle, indent=2, ensure_ascii=False)
        handle.write("\n")


def run(args, request_batch=None, now=None):
    try:
        universe = read_nifty500(args.universe)
    except MarketDataError as exc:
        raise DayStocksError(str(exc))
    rows = select_rows(universe, args.symbols, args.limit)
    now_local = _now_ist(now)
    holidays = load_holidays(args.calendar)
    is_session, reason = trading_day(now_local.date(), holidays)
    session_day = latest_intraday_session(
        now_local.astimezone(datetime.timezone.utc), holidays
    )
    data_by_timeframe = {}
    confirmations = {}
    failures = {}
    for interval in TIMEFRAMES:
        data, failed = fetch_intraday(rows, interval, args.pause, request_batch)
        data_by_timeframe[interval] = data
        for symbol, message in failed.items():
            failures.setdefault(symbol, {})[interval] = message
        candidates = []
        for row in rows:
            series = data.get(row["symbol"])
            if series and close_breakout_candidate(
                completed_session_bars(series, session_day, interval, now_local),
                interval,
                args.lookback,
            ):
                candidates.append(row)
        confirmed, confirm_failed = fetch_confirmations(
            candidates, interval, args.pause
        )
        confirmations[interval] = confirmed
        for symbol, message in confirm_failed.items():
            failures.setdefault(symbol, {})[interval] = message
    hits, counts = scan_intraday(
        data_by_timeframe, rows, now_local, holidays, args.lookback, confirmations,
        min_score=args.min_score, min_rv=args.min_rv
    )
    counts["failed"] = len(failures)
    counts["universe"] = len(rows)
    counts["failed_symbols"] = failures
    created_at = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0)
    document = {
        "source": "Yahoo Finance (unofficial)",
        "exchange": "NSE India",
        "timezone": "Asia/Kolkata",
        "currency": "INR",
        "created_at": created_at.isoformat().replace("+00:00", "Z"),
        "as_of": now_local.isoformat(timespec="minutes"),
        "market_status": _market_status(now_local, is_session, reason),
        "signal_session_date": session_day.isoformat(),
        "universe": len(rows),
        "scanned": counts["scanned"],
        "failed": counts["failed"],
        "timeframes": counts["timeframes"],
        "lookback_bars": args.lookback,
        "failed_symbols": failures,
        "hits": hits,
        "note": "Research only, not financial advice. Signals are not recommendations or guarantees.",
    }
    return document


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="NSE 5-minute and 15-minute breakout scanner (research only)."
    )
    parser.add_argument("--symbols", help="comma- or space-separated NIFTY 500 symbols")
    parser.add_argument("--limit", type=int, help="scan only the first N universe symbols")
    parser.add_argument("--universe", default=DEFAULT_UNIVERSE, help="NIFTY 500 CSV")
    parser.add_argument("--calendar", default=DEFAULT_CALENDAR, help="NSE holidays JSON")
    parser.add_argument("--out", default=DEFAULT_OUTPUT, help="JSON output path")
    parser.add_argument("--lookback", type=int, default=DEFAULT_LOOKBACK,
                        help="prior completed candles used for breakout high (default: 3)")
    parser.add_argument("--pause", type=float, default=DEFAULT_PAUSE,
                        help="seconds between Yahoo request batches")
    parser.add_argument("--min-score", type=int, default=0,
                        help="minimum setup score to publish (0 = all)")
    parser.add_argument("--min-rv", type=float, default=0.0,
                        help="minimum relative volume on breakout bar (0 = all)")
    parser.add_argument("--json", action="store_true", help="print the complete JSON result")
    args = parser.parse_args(argv)
    if args.lookback < 1:
        parser.error("--lookback must be a positive integer")
    if args.pause < 0:
        parser.error("--pause cannot be negative")
    try:
        document = run(args)
        write_json(args.out, document)
    except (DayStocksError, MarketDataError, OSError) as exc:
        print("day_stocks.py: %s" % exc, file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(document, indent=2, ensure_ascii=False))
    else:
        print("Scanned %s NSE symbols; found %s completed-candle breakout(s)."
              % (document["universe"], len(document["hits"])))
        print("As of %s IST. Wrote %s." % (document["as_of"], args.out))
        print("Market status: %s" % document["market_status"])
        print("Research only, not financial advice.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
