#!/usr/bin/env python3
"""NSE F&O long-side research scanner.

Run from the StockMonitor root:
    python day-trader-skill/trader-scanner/LongStocks.py day
    python day-trader-skill/trader-scanner/LongStocks.py swing

Results use completed candles only and are written beside the existing trader
data files for LongStocks.html to display. No orders are placed.
"""

import argparse
import datetime
import json
import os
import sys
import time


ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import shorts
from trader_market import (
    IST,
    MARKET_CLOSE,
    MARKET_OPEN,
    MarketDataError,
    completed_bars,
    ema,
    load_holidays,
    trading_day,
)

DEFAULT_CALENDAR = os.path.join(ROOT, "trader", "nse_calendar.json")
DEFAULT_DAY_OUTPUT = os.path.join(ROOT, "trader", "longstocks-day.json")
DEFAULT_SWING_OUTPUT = os.path.join(ROOT, "trader", "longstocks-swing.json")
DEFAULT_PAUSE = shorts.DEFAULT_PAUSE


class LongStocksError(Exception):
    pass


def _bull_flag_breakout(bars, interval_minutes=5, minimum_rise=0.01):
    """Find a sharp rise, shallow pause, and completed close above the flag."""
    if len(bars) < 9:
        return None
    latest = bars[-1]
    step = datetime.timedelta(minutes=interval_minutes)
    for flag_length in range(3, min(8, len(bars) - 5) + 1):
        flag = bars[-flag_length - 1:-1]
        pole_end = len(bars) - flag_length - 1
        pole = bars[pole_end - 5:pole_end]
        if len(flag) != flag_length or len(pole) != 5:
            continue
        pattern = bars[pole_end - 5:]
        if any(pattern[i]["start"] + step != pattern[i + 1]["start"]
               for i in range(len(pattern) - 1)):
            continue
        pole_start = pole[0]["close"]
        pole_high = max(bar["high"] for bar in pole)
        rise = pole_high - pole_start
        if pole_start <= 0 or rise / pole_start < minimum_rise:
            continue
        flag_floor = min(bar["low"] for bar in flag)
        retracement = (pole_high - flag_floor) / rise
        flag_ceiling = max(bar["high"] for bar in flag)
        if 0 <= retracement <= 0.5 and latest["close"] > flag_ceiling:
            return round(flag_ceiling, 2)
    return None


def intraday_setups(bars, interval_minutes, lookback=3):
    """Return bullish patterns confirmed by the latest completed candle."""
    if len(bars) < lookback + 1:
        return [], {}
    latest = bars[-1]
    previous = bars[-lookback - 1:-1]
    step = datetime.timedelta(minutes=interval_minutes)
    if any(previous[i]["start"] + step != previous[i + 1]["start"]
           for i in range(len(previous) - 1)):
        return [], {}
    if previous[-1]["start"] + step != latest["start"]:
        return [], {}

    setups, levels = [], {}
    support = min(bar["low"] for bar in previous)
    resistance = max(bar["high"] for bar in previous)
    if latest["close"] > resistance:
        setups.append("resistance_breakout")
        levels["resistance_breakout"] = round(resistance, 2)
    if latest["low"] < support and latest["close"] > support:
        setups.append("failed_breakdown")
        levels["failed_breakdown"] = round(support, 2)

    vwap = shorts._session_vwap(bars)[-1]
    if vwap is not None and latest["low"] <= vwap and latest["close"] > vwap:
        setups.append("vwap_bounce")
        levels["vwap"] = round(vwap, 2)

    flag_ceiling = _bull_flag_breakout(bars, interval_minutes)
    if flag_ceiling is not None:
        setups.append("bull_flag")
        levels["bull_flag"] = flag_ceiling
    return setups, levels


def _swing_bull_flag(bars):
    """Find a multi-day rise, shallow pullback, and daily close above the flag."""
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
        pole_high = max(bar["high"] for bar in pole)
        rise = pole_high - pole_start
        if pole_start <= 0 or rise / pole_start < 0.05:
            continue
        flag_floor = min(bar["low"] for bar in flag)
        retracement = (pole_high - flag_floor) / rise
        flag_ceiling = max(bar["high"] for bar in flag)
        if 0 <= retracement <= 0.5 and latest["close"] > flag_ceiling:
            return round(flag_ceiling, 2)
    return None


def swing_setups(daily_bars, weekly_bars):
    """Return bullish daily setups and daily/weekly EMA trend context."""
    if len(daily_bars) < shorts.SWING_LOOKBACK + 1:
        return [], {}, "insufficient history"
    latest = daily_bars[-1]
    previous = daily_bars[-shorts.SWING_LOOKBACK - 1:-1]
    support = min(bar["low"] for bar in previous)
    resistance = max(bar["high"] for bar in previous)
    setups, levels = [], {}

    if latest["close"] > resistance:
        setups.append("resistance_breakout")
        levels["resistance_breakout"] = round(resistance, 2)
    if latest["low"] < support and latest["close"] > support:
        setups.append("failed_breakdown")
        levels["failed_breakdown"] = round(support, 2)
    bull_flag = _swing_bull_flag(daily_bars)
    if bull_flag is not None:
        setups.append("bull_flag")
        levels["bull_flag"] = bull_flag
    levels["support"] = round(support, 2)
    levels["resistance"] = round(resistance, 2)

    daily_closes = [bar["close"] for bar in daily_bars]
    weekly_closes = [bar["close"] for bar in weekly_bars]
    daily_ema20 = ema(daily_closes, 20)[-1] if len(daily_closes) >= 20 else None
    daily_ema50 = ema(daily_closes, 50)[-1] if len(daily_closes) >= 50 else None
    weekly_ema20 = ema(weekly_closes, 20)[-1] if len(weekly_closes) >= 20 else None
    weekly_ema50 = ema(weekly_closes, 50)[-1] if len(weekly_closes) >= 50 else None
    daily_bullish = daily_ema20 is not None and daily_ema50 is not None and (
        latest["close"] > daily_ema20 > daily_ema50
    )
    weekly_bullish = weekly_ema20 is not None and weekly_ema50 is not None and (
        weekly_closes[-1] > weekly_ema20 > weekly_ema50
    )
    trend = "bullish" if weekly_bullish else "mixed"
    metrics = {
        "support": round(support, 2),
        "resistance": round(resistance, 2),
        "daily_ema20": round(daily_ema20, 2) if daily_ema20 is not None else None,
        "daily_ema50": round(daily_ema50, 2) if daily_ema50 is not None else None,
        "weekly_ema20": round(weekly_ema20, 2) if weekly_ema20 is not None else None,
        "weekly_ema50": round(weekly_ema50, 2) if weekly_ema50 is not None else None,
        "daily_bullish": daily_bullish,
        "weekly_bullish": weekly_bullish,
        "relative_volume": shorts._relative_volume(daily_bars),
        "setup_levels": levels,
    }
    return setups, metrics, trend


def _previous_session_close(raw_bars, today):
    prior_dates = sorted({bar["start"].date() for bar in raw_bars
                          if bar["start"].date() < today}, reverse=True)
    for prior_day in prior_dates:
        bars = shorts.completed_intraday_bars(raw_bars, prior_day, 5)
        if bars:
            return bars[-1]["close"]
    return None


def _intraday_hit(row, interval, bars, previous_close=None):
    setups, levels = intraday_setups(bars, interval)
    if not setups:
        return None
    latest = bars[-1]
    return {
        "symbol": row["symbol"],
        "company_name": row["company_name"],
        "yahoo_symbol": row["yahoo_symbol"],
        "timeframe": "%dm" % interval,
        "setups": setups,
        "score": min(100, 25 * len(setups)),
        "latest_price": round(latest["close"], 2),
        "daily_change_pct": round((latest["close"] / previous_close - 1) * 100, 2)
        if previous_close is not None and previous_close > 0 else None,
        "signal_bias": "bullish",
        "reference_level": next(iter(levels.values()), None),
        "levels": levels,
        "relative_volume": shorts._relative_volume(bars),
        "bar_closed_at": latest["end"].strftime("%Y-%m-%d %H:%M"),
        "signal_explanation": (
            "Completed %dm candle: %s. Score is 25 points per confirmed pattern."
            % (interval, ", ".join(setups))
        ),
    }


def scan_intraday(raw_by_symbol, rows, now=None, holidays=None,
                  min_score=0, min_rv=0.0):
    local_now = shorts.now_ist(now)
    calendar = holidays if holidays is not None else load_holidays(DEFAULT_CALENDAR)
    is_session, reason = trading_day(local_now.date(), calendar)
    session_day = shorts.latest_intraday_session(
        local_now.astimezone(datetime.timezone.utc), calendar
    )
    counts = {"requested": len(rows), "scanned": 0, "failed": 0, "5m": 0, "15m": 0}
    counts["signal_session_date"] = session_day.isoformat()

    hits = []
    for row in rows:
        raw_bars = raw_by_symbol.get(row["symbol"])
        if not raw_bars:
            continue
        bars_5m = shorts.completed_intraday_bars(raw_bars, session_day, 5, local_now)
        bars_15m = shorts.aggregate_15m(bars_5m)
        previous_close = _previous_session_close(raw_bars, session_day)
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
        if len(daily) < shorts.SWING_LOOKBACK + 1:
            continue
        counts["scanned"] += 1
        latest = daily[-1]
        dates.append(latest["date"])
        setups, metrics, trend = swing_setups(daily, weekly)
        if not setups:
            continue
        daily_bullish = metrics["daily_bullish"]
        weekly_bullish = metrics["weekly_bullish"]
        score = min(100, 20 * len(setups) + (15 if weekly_bullish else 0) +
                    (10 if daily_bullish else 0))
        hits.append({
            "symbol": row["symbol"],
            "company_name": row["company_name"],
            "yahoo_symbol": row["yahoo_symbol"],
            "setups": setups,
            "score": score,
            "latest_price": round(latest["close"], 2),
            "daily_change_pct": round((latest["close"] / daily[-2]["close"] - 1) * 100, 2)
            if daily[-2]["close"] else None,
            "signal_bias": "bullish",
            "reference_level": next(
                (metrics["setup_levels"][key] for key in setups
                 if key in metrics["setup_levels"]), None,
            ),
            "levels": metrics["setup_levels"],
            "relative_volume": metrics["relative_volume"],
            "daily_trend": "bullish" if daily_bullish else "mixed",
            "weekly_trend": trend,
            "daily_ema20": metrics["daily_ema20"],
            "daily_ema50": metrics["daily_ema50"],
            "weekly_ema20": metrics["weekly_ema20"],
            "weekly_ema50": metrics["weekly_ema50"],
            "signal_date": latest["date"],
            "signal_explanation": (
                "%s; daily trend %s, weekly trend %s. Score = 20 per setup, "
                "+15 for bullish weekly EMA20/50, +10 for bullish daily EMA20/50."
                % (", ".join(setups), "bullish" if daily_bullish else "mixed", trend)
            ),
        })
    hits.sort(key=lambda hit: (-hit["score"], hit["symbol"]))
    return hits, counts, max(dates) if dates else None


def run(mode, calendar_path=DEFAULT_CALENDAR, symbols=None, limit=None,
        pause=DEFAULT_PAUSE, now=None, min_score=0, min_rv=0.0):
    all_rows = shorts.fetch_nse_fo_universe()
    rows = shorts.select_rows(all_rows, symbols, limit)
    local_now = shorts.now_ist(now)
    try:
        holidays = load_holidays(calendar_path)
    except MarketDataError as exc:
        raise LongStocksError(str(exc))

    freshness = None
    if mode == "day":
        histories, failures = shorts.fetch_day_rows(rows, pause)
        hits, counts, status = scan_intraday(histories, rows, local_now, holidays,
                                             min_score=min_score, min_rv=min_rv)
        output = DEFAULT_DAY_OUTPUT
        as_of = local_now.isoformat(timespec="minutes")
        setup_type = "intraday long setups"
    elif mode == "swing":
        now_utc = local_now.astimezone(datetime.timezone.utc).replace(tzinfo=None)
        expected_date = shorts.latest_completed_session(now_utc, holidays)
        histories, failures = shorts.fetch_swing_rows(
            rows, pause, now_utc=now_utc, holidays=holidays,
            expected_date=expected_date,
        )
        hits, counts, signal_date = scan_swing(histories, rows, now_utc, holidays)
        freshness = shorts.build_swing_freshness(rows, histories, failures, expected_date)
        output = DEFAULT_SWING_OUTPUT
        as_of = "%s close IST" % freshness["actual_date"] if freshness["actual_date"] else None
        status = "NSE swing research"
        setup_type = "daily/weekly long setups"
    else:
        raise LongStocksError("mode must be day or swing")

    counts["failed"] = len(failures)
    return {
        "scanner": "NSE F&O long-side research",
        "mode": mode,
        "source": "Yahoo Finance (unofficial)",
        "exchange": "NSE India",
        "universe_name": "NSE F&O stock underlyings",
        "universe_source": shorts.NSE_FO_UNIVERSE_URL,
        "fo_universe_size": len(all_rows),
        "timezone": "Asia/Kolkata",
        "currency": "INR",
        "created_at": datetime.datetime.now(datetime.timezone.utc).replace(
            microsecond=0
        ).isoformat().replace("+00:00", "Z"),
        "as_of": as_of,
        "freshness": freshness,
        "market_status": status,
        "signal_session_date": counts.get("signal_session_date") if mode == "day" else None,
        "universe": len(rows),
        "scanned": counts.get("scanned", 0),
        "failed": len(failures),
        "failed_symbols": failures,
        "setup_type": setup_type,
        "note": "Research only, not financial advice. Signals are not recommendations or guarantees.",
        "hits": hits,
        "counts": counts,
        "default_output": output,
    }


def write_json(path, document):
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(document, handle, indent=2, ensure_ascii=False)
        handle.write("\n")


def main(argv=None):
    parser = argparse.ArgumentParser(description="NSE F&O long-side scanner (research only).")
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
        document = run(args.mode, args.calendar, args.symbols, args.limit, args.pause,
                       min_score=args.min_score, min_rv=args.min_rv)
        output = args.out or document["default_output"]
        write_json(output, document)
    except (LongStocksError, shorts.ShortsError, MarketDataError, OSError) as exc:
        print("LongStocks.py: %s" % exc, file=sys.stderr)
        return 1
    print("Scanned %s of %s requested symbols; found %s %s."
          % (document["scanned"], document["universe"], len(document["hits"]),
             document["setup_type"]))
    print("As of %s. Wrote %s." % (document["as_of"] or "no completed data", output))
    print(document["note"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
