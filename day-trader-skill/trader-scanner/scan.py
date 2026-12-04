#!/usr/bin/env python3
"""NSE 500 swing scanner. Standard library only.

    python scan.py universe                         # refresh the official NIFTY 500 list
    python scan.py refresh-calendar                 # refresh NSE CM holidays
    python scan.py daily                            # confirmed daily/weekly swing setups
    python scan.py daily --symbols RELIANCE,TCS     # NSE symbols from the universe only

The scanner uses completed daily and weekly candles, Yahoo Finance chart
history, and the NIFTY 50 (^NSEI) as its relative-strength benchmark. Yahoo
data is unofficial and may be delayed. No orders are placed.
"""

import argparse
import csv
import datetime
import gzip
import io
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from trader_market import (  # noqa: E402
    MarketDataError, completed_bars, ema, fetch_history, fetch_nifty500, ist_to_utc,
    latest_completed_session, load_holidays,
    macd, parse_now as market_parse_now, read_nifty500, refresh_calendar, rsi as indicator_rsi,
    session as market_session, to_ist, trading_day as market_trading_day, write_nifty500,
    atr as indicator_atr,
)

UA = "Mozilla/5.0 (compatible; day-trader-skill/2.0; +https://github.com/Jakeschincariol/day-trader-skill)"
YAHOO_HOSTS = ("https://query2.finance.yahoo.com", "https://query1.finance.yahoo.com")
SPARK_MAX = 20      # Yahoo's spark answers 400 above 20 symbols
PAUSE = 0.25        # seconds between requests: be polite to free endpoints
BACKOFF = 5.0       # seconds to wait before the one retry after a 429
SLEEP = time.sleep  # tests swap this out
BAR_MIN = 5
MAX_CONFIRM = 200   # stage-2 v8 charts per orb scan, most traded first
MIN_DAILY_BARS = 220
DEFAULT_UNIVERSE = "trader/universe.csv"
DEFAULT_CALENDAR = "trader/nse_calendar.json"
MARKET_HOLIDAYS = load_holidays(DEFAULT_CALENDAR)
NOTE = "A scan is a list of charts that match a rule, not a list of stocks to buy."
OPEN = datetime.time(9, 15)
CLOSE = datetime.time(15, 30)
EARLY = CLOSE

SETUPS = [
    ("breakout_20d", "20-day high breakout"),
    ("pullback_ema20", "pullback to rising EMA 20"),
    ("trend_continuation", "daily/weekly trend continuation"),
    ("momentum", "positive momentum"),
]
LABEL = dict(SETUPS)


class ScanError(Exception):
    pass


# ---------------------------------------------------------------- time


def ts_to_eastern(ts):
    """Unix seconds -> naive IST. Never uses the machine's time zone."""
    from trader_market import epoch_to_ist
    return epoch_to_ist(ts)


def to_eastern(utc):
    return to_ist(utc)


def eastern_to_utc(local):
    return ist_to_utc(local)


def parse_now(text):
    try:
        return market_parse_now(text)
    except MarketDataError as exc:
        raise ScanError(str(exc))


def parse_hhmm(text, flag="--at"):
    m = re.match(r"^\s*(\d{1,2}):(\d{2})\s*$", text or "")
    if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59:
        raise ScanError("%s wants an IST time like 10:15" % flag)
    return datetime.time(int(m.group(1)), int(m.group(2)))


def trading_day(d):
    """(is_trading_day, reason) using the NSE CM calendar."""
    return market_trading_day(d, MARKET_HOLIDAYS)


def session(d):
    """(open_time, close_time) in IST, or None if closed/unknown."""
    return market_session(d, MARKET_HOLIDAYS)


def clock_label(t):
    """datetime or time -> '10:15 AM'."""
    h = t.hour % 12 or 12
    return "%d:%02d %s" % (h, t.minute, "AM" if t.hour < 12 else "PM")


def day_label(d):
    return "%s %s" % (d.strftime("%a"), d.isoformat())


# ---------------------------------------------------------------- network

def http_get(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def yahoo_get(path):
    """GET a Yahoo Finance path. query2 first, query1 on a 429 or 5xx, and one
    more round after BACKOFF seconds if a 429 was seen. 4xx other than 429 is final."""
    last = "no answer"
    for attempt in (0, 1):
        saw_429 = False
        for host in YAHOO_HOSTS:
            try:
                return http_get(host + path)
            except urllib.error.HTTPError as e:
                last = "HTTP %d" % e.code
                try:
                    body = e.read().decode("utf-8", "replace") if 400 <= e.code < 500 and e.code != 429 else ""
                except Exception:
                    body = ""
                finally:
                    e.close()
                if e.code == 429:
                    saw_429 = True
                    continue
                if e.code >= 500:
                    continue
                if body.strip().startswith("{"):
                    return body  # Yahoo's JSON error ("No data found"), parsed by the caller
                raise ScanError("Yahoo answered %s for %s" % (last, path.split("?")[0]))
            except (urllib.error.URLError, OSError) as e:
                last = str(getattr(e, "reason", e))
                continue
        if attempt == 0 and saw_429:
            SLEEP(BACKOFF)
            continue
        break
    raise ScanError("Yahoo answered %s for %s" % (last, path.split("?")[0]))


def to_yahoo(sym):
    return sym.upper().replace(".", "-")


def spark_path(symbols, rng, interval):
    return "/v7/finance/spark?symbols=%s&range=%s&interval=%s" % (
        ",".join(to_yahoo(s) for s in symbols), rng, interval)


def chart_path(sym, rng, interval):
    return "/v8/finance/chart/%s?range=%s&interval=%s" % (to_yahoo(sym), rng, interval)


# ---------------------------------------------------------------- parsing

def series_from_result(res):
    """A Yahoo chart result (v8 or one spark response) -> plain lists."""
    q = ((res.get("indicators") or {}).get("quote") or [{}])[0] or {}
    t = res.get("timestamp") or []
    n = len(t)

    def col(k):
        v = q.get(k)
        return list(v) + [None] * (n - len(v)) if isinstance(v, list) else None
    return {"t": list(t), "c": col("close") or [None] * n, "o": col("open"), "h": col("high"),
            "l": col("low"), "v": col("volume"), "meta": res.get("meta") or {}}


def parse_spark(text_or_doc, wanted=None):
    """Spark JSON -> {SYM: series}. Symbols Yahoo does not know are simply missing
    from the answer. `wanted` maps Yahoo symbols back to ours (BRK-B -> BRK.B)."""
    doc = json.loads(text_or_doc) if isinstance(text_or_doc, str) else text_or_doc
    sp = (doc or {}).get("spark") if isinstance(doc, dict) else None
    if not isinstance(sp, dict):
        raise ScanError("Yahoo's spark answer is not the shape this tool knows")
    err = sp.get("error")
    out = {}
    for item in sp.get("result") or []:
        resp = item.get("response") or []
        if not resp:
            continue
        ysym = item.get("symbol") or (resp[0].get("meta") or {}).get("symbol") or ""
        sym = (wanted or {}).get(ysym.upper(), ysym.upper().replace("-", "."))
        out[sym] = series_from_result(resp[0])
    if err and not out:
        raise ScanError("Yahoo spark: %s" % (err.get("description") or err.get("code") or err))
    return out


def parse_chart(text_or_doc, sym=""):
    """v8 chart JSON -> series. Raises ScanError for Yahoo's 'no data' answers."""
    try:
        doc = json.loads(text_or_doc) if isinstance(text_or_doc, str) else text_or_doc
        chart = doc["chart"]
    except (ValueError, KeyError, TypeError):
        raise ScanError("Yahoo returned something unexpected for %s" % sym)
    res = chart.get("result")
    if not res:
        err = chart.get("error") or {}
        raise ScanError("no data for %s: %s" % (sym, err.get("description", "unknown ticker")))
    return series_from_result(res[0])


def _read_maybe_gz(path):
    if path.endswith(".gz"):
        with gzip.open(path, "rt", encoding="utf-8") as fh:
            return fh.read()
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def _stem(name):
    for ext in (".json.gz", ".json"):
        if name.endswith(ext):
            return name[:-len(ext)]
    return name


def _absorb(doc, name_hint, data, errors):
    """One parsed offline JSON doc -> data / errors."""
    if isinstance(doc, dict) and "spark" in doc:
        data.update(parse_spark(doc))
    elif isinstance(doc, dict) and "chart" in doc:
        sym = name_hint
        if not sym:
            try:
                sym = (doc["chart"].get("result") or [{}])[0]["meta"]["symbol"]
            except (AttributeError, KeyError, TypeError, IndexError):
                raise ScanError("an offline v8 chart without a symbol: name the file <TICKER>.json")
        sym = sym.upper().replace("-", ".")
        try:
            data[sym] = parse_chart(doc, sym)
        except ScanError as e:
            errors[sym] = str(e)
    elif isinstance(doc, dict):
        for k, v in doc.items():
            _absorb(v, k, data, errors)
    else:
        raise ScanError("offline file %s is not a spark answer, a v8 chart or a bundle" % name_hint)


def load_offline(path):
    """A folder of <T>.json(.gz) files or one file -> ({SYM: series}, {SYM: error})."""
    data, errors = {}, {}
    if os.path.isdir(path):
        names = sorted(f for f in os.listdir(path) if f.endswith((".json", ".json.gz")))
        if not names:
            raise ScanError("no .json files in %s" % path)
        for f in names:
            try:
                doc = json.loads(_read_maybe_gz(os.path.join(path, f)))
            except ValueError as e:
                raise ScanError("%s is not valid JSON: %s" % (f, e))
            if isinstance(doc, dict) and ("chart" in doc or "spark" in doc):
                _absorb(doc, "" if "spark" in doc else _stem(f), data, errors)
            else:
                _absorb(doc, "", data, errors)
    elif os.path.isfile(path):
        try:
            doc = json.loads(_read_maybe_gz(path))
        except ValueError as e:
            raise ScanError("%s is not valid JSON: %s" % (path, e))
        _absorb(doc, "", data, errors)
    else:
        raise ScanError("no offline file or folder at %s" % path)
    return data, errors


# ---------------------------------------------------------------- universe

TICKER = re.compile(r"^[A-Z]{1,5}$|^[A-Z]{1,4}\.[A-Z]$")
ALWAYS_OUT = [
    ("warrant", re.compile(r"\bwarrants?\b")),
    ("unit or right", re.compile(r"\b(units?|rights?),? (each|that|entitling)\b|(?<!the )\brights? to\b")),
    ("note", re.compile(r"\b(notes?|etns?|debentures?)\b")),
    ("coupon", re.compile(r"%")),
    ("depositary", re.compile(r"(?<!american )(?<!global )\bdepositary shares?\b")),
]
COMMON = re.compile(
    r"\bcommon (stock|shares?|units?)\b|\bord(inary)? shares?\b|\bshares? of beneficial interest\b"
    r"|\b(american|global) deposit[ao]ry\b|\bads[s]?\b|\badrs?\b"
    r"|\b(limited partnership|partnership|trust) units?\b|\bl\.?p\.? units?\b"
    r"|\bunits? (of|representing)\b.*\b(limited partner|partnership|beneficial interest|limited liability)")
SOFT_OUT = [
    ("unit", re.compile(r"\bunits?\b")),
    ("right", re.compile(r"\brights?\b")),
    ("bond", re.compile(r"\bbonds?\b")),
    ("preferred", re.compile(r"\bpreferred\b|\bpreference\b")),
]


def classify(row):
    """One symbol-directory row -> 'keep' or the rule that drops it."""
    sym = (row.get("Symbol") or row.get("ACT Symbol") or "").strip()
    if (row.get("Test Issue") or "").strip() != "N":
        return "test issue"
    if (row.get("ETF") or "").strip() != "N":
        return "ETF"
    if (row.get("NextShares") or "N").strip() != "N":
        return "NextShares"
    if not TICKER.match(sym):
        return "not a plain ticker"
    if re.search(r"\.[UWR]$", sym):
        return "unit / warrant / right suffix"
    name = " ".join((row.get("Security Name") or "").lower().split())
    for tag, rx in ALWAYS_OUT:
        if rx.search(name):
            return tag
    if COMMON.search(name):
        return "keep"
    for tag, rx in SOFT_OUT:
        if rx.search(name):
            return tag
    return "keep"


def parse_symdir(text):
    """Nasdaq Trader pipe file -> (rows, file_created). The last line is 'File Creation Time: ...'."""
    lines = [ln for ln in text.replace("\r", "").split("\n") if ln.strip()]
    if not lines or "|" not in lines[0]:
        raise ScanError("not a Nasdaq Trader symbol directory")
    hdr = [h.strip() for h in lines[0].split("|")]
    if "Security Name" not in hdr or not ({"Symbol", "ACT Symbol"} & set(hdr)):
        raise ScanError("not a Nasdaq Trader symbol directory (header %s)" % lines[0][:60])
    rows, created = [], None
    for ln in lines[1:]:
        if ln.startswith("File Creation Time"):
            m = re.search(r"(\d{2})(\d{2})(\d{4})(\d{2}):(\d{2})", ln)
            if m:
                created = "%s-%s-%s %s:%s" % (m.group(3), m.group(1), m.group(2), m.group(4), m.group(5))
            continue
        rows.append(dict(zip(hdr, ln.split("|"))))
    return rows, created


def build_universe(texts):
    """{filename: text} -> (kept [(SYM, name)], counts, created)."""
    kept, counts, created = {}, {}, None
    for fname in NASDAQ_FILES:
        if fname not in texts:
            raise ScanError("missing %s" % fname)
        rows, c = parse_symdir(texts[fname])
        created = created or c
        counts["rows"] = counts.get("rows", 0) + len(rows)
        for r in rows:
            why = classify(r)
            counts[why] = counts.get(why, 0) + 1
            if why == "keep":
                sym = (r.get("Symbol") or r.get("ACT Symbol")).strip()
                kept[sym] = " ".join((r.get("Security Name") or "").split())
    return sorted(kept.items()), counts, created


# ---------------------------------------------------------------- swing analysis

def rsi(closes, n=14):
    values = indicator_rsi(closes, n)
    return values[-1] if values else None


def daily_closes(history, now_utc):
    """Return completed daily bars from a normalized Yahoo chart document."""
    if "bars" in history:
        return completed_bars(history["bars"], now_utc, "1d", MARKET_HOLIDAYS)
    if "t" in history:
        rows = []
        for i, stamp in enumerate(history.get("t") or []):
            def value(key):
                values = history.get(key) or []
                return values[i] if i < len(values) else None
            close = value("c")
            opening, high, low = value("o"), value("h"), value("l")
            if stamp is None or any(item is None for item in (opening, high, low, close)):
                continue
            rows.append({"date": ts_to_eastern(stamp).date().isoformat(),
                         "open": float(opening), "high": float(high), "low": float(low),
                         "close": float(close), "volume": value("v")})
        return completed_bars(rows, now_utc, "1d", MARKET_HOLIDAYS)
    now = to_eastern(now_utc)
    today = now.date()
    is_open, why = trading_day(today)
    if not is_open and "unknown" in why and today.weekday() < 5:
        raise ScanError(why)
    today_done = today.weekday() >= 5 or not is_open or now.time() >= CLOSE
    by_day = {}
    for i, stamp in enumerate(history.get("t") or []):
        close = (history.get("c") or [])[i] if i < len(history.get("c") or []) else None
        if close is None:
            continue
        day = ts_to_eastern(stamp).date()
        if day > today or (day == today and not today_done):
            continue
        by_day[day] = float(close)
    return [{"date": day.isoformat(), "close": close} for day, close in sorted(by_day.items())]


def find_setups(daily, weekly, benchmark=None):
    """Score confirmed swing setups from completed OHLCV candles."""
    if len(daily) < MIN_DAILY_BARS:
        return [], {}
    closes = [bar["close"] for bar in daily]
    highs = [bar["high"] for bar in daily]
    lows = [bar["low"] for bar in daily]
    volumes = [bar.get("volume") for bar in daily]
    ema20, ema50, ema200 = (ema(closes, period)[-1] for period in (20, 50, 200))
    rsi_values = indicator_rsi(closes)
    macd_line, macd_signal, macd_hist = macd(closes)
    atr_values = indicator_atr(daily)
    weekly_closes = [bar["close"] for bar in weekly]
    weekly_ema20 = ema(weekly_closes, 20)[-1] if len(weekly) >= 20 else None
    weekly_ema50 = ema(weekly_closes, 50)[-1] if len(weekly) >= 50 else None
    last, previous = daily[-1], daily[-2]
    close = closes[-1]
    weekly_trend = ("bullish" if weekly_ema20 is not None and weekly_ema50 is not None
                    and weekly_closes[-1] > weekly_ema20 > weekly_ema50 else
                    "bearish" if weekly_ema20 is not None and weekly_ema50 is not None
                    and weekly_closes[-1] < weekly_ema20 < weekly_ema50 else "mixed")
    daily_trend = ("bullish" if close > ema20 > ema50 > ema200 else
                   "bearish" if close < ema20 < ema50 < ema200 else "mixed")
    prior_high20 = max(highs[-21:-1])
    breakout = close > prior_high20
    pullback = (weekly_trend == "bullish" and close >= ema20 and lows[-1] <= ema20 * 1.02)
    continuation = (weekly_trend == "bullish" and close > ema20 > ema50 > ema200)
    rsi_value = rsi_values[-1]
    volume_sample = [value for value in volumes[-21:-1] if value is not None]
    average_volume = sum(volume_sample) / len(volume_sample) if volume_sample else None
    last_volume = volumes[-1]
    relative_volume = (last_volume / average_volume if last_volume is not None and average_volume else None)
    ml, ms = macd_line[-1], macd_signal[-1]
    momentum = (rsi_value is not None and 55 <= rsi_value <= 75 and ml is not None and ms is not None
                and ml > ms and ml > 0 and relative_volume is not None and relative_volume >= 1.2)
    stock_return = close / closes[-21] - 1 if len(closes) >= 21 and closes[-21] else None
    benchmark_return = None
    if benchmark and len(benchmark) >= 21 and benchmark[-21]["close"]:
        benchmark_return = benchmark[-1]["close"] / benchmark[-21]["close"] - 1
    relative_strength = (100 * (stock_return - benchmark_return)
                         if stock_return is not None and benchmark_return is not None else None)

    tags = []
    if breakout:
        tags.append("breakout_20d")
    if pullback:
        tags.append("pullback_ema20")
    if continuation:
        tags.append("trend_continuation")
    if momentum:
        tags.append("momentum")
    score = (30 if weekly_trend == "bullish" else 0)
    score += 20 if daily_trend == "bullish" else 0
    score += 20 if breakout else 10 if pullback or continuation else 0
    score += 15 if momentum else 0
    score += 15 if relative_strength is not None and relative_strength > 0 else 0
    return tags, {
        "weekly_trend": weekly_trend, "daily_trend": daily_trend,
        "ema20": ema20, "ema50": ema50, "ema200": ema200,
        "weekly_ema20": weekly_ema20, "weekly_ema50": weekly_ema50,
        "rsi": rsi_value, "macd": ml, "macd_signal": ms, "macd_histogram": macd_hist[-1],
        "atr": atr_values[-1], "relative_volume": relative_volume,
        "relative_strength_pct": relative_strength, "score": score,
        "average_volume20": average_volume, "volume": last_volume,
        "breakout_level": prior_high20, "close": close, "close_date": last["date"],
    }


def planned_levels(setups, metrics):
    """Create an illustrative ATR-based plan from the latest completed close."""
    close, atr_value = metrics["close"], metrics["atr"]
    if atr_value is None or atr_value <= 0:
        return {}
    if "breakout_20d" in setups:
        low = metrics["breakout_level"]
        high = low + 0.25 * atr_value
    elif "pullback_ema20" in setups:
        low = metrics["ema20"] * 0.995
        high = metrics["ema20"] * 1.01
    else:
        low = close
        high = close + 0.25 * atr_value
    entry = (low + high) / 2.0
    stop = max(0.01, entry - 1.5 * atr_value)
    target = entry + 3.0 * atr_value
    return {
        "entry_zone_low": round(low, 2),
        "entry_zone_high": round(high, 2),
        "stop_loss": round(stop, 2),
        "target": round(target, 2),
        "risk_reward": round((target - entry) / (entry - stop), 2),
        "plan_method": "entry midpoint; stop 1.5 daily ATR below; target 3 daily ATR above",
    }


def _previous_trading_session(day):
    candidate = day - datetime.timedelta(days=1)
    while True:
        is_session, reason = market_trading_day(candidate)
        if is_session:
            return candidate
        if "unknown" in reason:
            raise MarketDataError(reason)
        candidate -= datetime.timedelta(days=1)


def _quote_change_pct(history, bars, now_utc):
    price = history.get("latest_price")
    latest_at = history.get("latest_at")
    if not isinstance(price, (int, float)) or not math.isfinite(price) or price <= 0 or not latest_at:
        return None
    try:
        quote_at = datetime.datetime.fromisoformat(str(latest_at))
    except ValueError:
        return None
    if quote_at.tzinfo is not None:
        quote_at = to_ist(quote_at)

    now_ist = to_ist(now_utc)
    if quote_at > now_ist:
        return None
    today_is_session, reason = market_trading_day(now_ist.date())
    if not today_is_session and "unknown" in reason:
        raise MarketDataError(reason)
    if today_is_session and now_ist.time() >= OPEN:
        expected_quote_date = now_ist.date()
    else:
        expected_quote_date = latest_completed_session(now_utc, MARKET_HOLIDAYS)
    quote_date = quote_at.date()
    if quote_date != expected_quote_date:
        return None
    quote_is_session, reason = market_trading_day(quote_date)
    if not quote_is_session:
        if "unknown" in reason:
            raise MarketDataError(reason)
        return None
    close_with_grace = (
        datetime.datetime.combine(quote_date, CLOSE) + datetime.timedelta(minutes=5)
    ).time()
    if quote_at.time() < OPEN or quote_at.time() > close_with_grace:
        return None

    latest_bar_date = datetime.date.fromisoformat(bars[-1]["date"])
    if quote_date == latest_bar_date:
        if len(bars) < 2:
            return None
        previous_close = bars[-2]["close"]
    elif _previous_trading_session(quote_date) == latest_bar_date:
        previous_close = bars[-1]["close"]
    else:
        return None
    if previous_close <= 0:
        return None
    return 100.0 * (price / previous_close - 1)


def _fresh_daily_hits(hits, expected_close_date):
    return [
        hit for hit in hits
        if datetime.date.fromisoformat(hit["close_date"]) >= expected_close_date
    ]


def scan_daily(data, symbols, now_utc, min_price=0, min_volume=0, benchmark_data=None):
    """Analyze daily data, derive complete weekly bars and compare with NIFTY 50."""
    hits, dates = [], {}
    counts = {"requested": len(symbols), "fetched": 0, "illiquid": 0, "short": 0, "scanned": 0}
    benchmark = []
    if benchmark_data:
        benchmark = completed_bars(benchmark_data.get("bars", []), now_utc, "1d", MARKET_HOLIDAYS)
    for symbol in symbols:
        history = data.get(symbol)
        if not history:
            continue
        counts["fetched"] += 1
        bars = daily_closes(history, now_utc)
        if len(bars) < MIN_DAILY_BARS:
            counts["short"] += 1
            continue
        close = bars[-1]["close"]
        volume = bars[-1].get("volume")
        if close < min_price or (min_volume and (volume is None or volume < min_volume)):
            counts["illiquid"] += 1
            continue
        weekly = completed_bars(bars, now_utc, "1wk", MARKET_HOLIDAYS)
        counts["scanned"] += 1
        close_date = datetime.date.fromisoformat(bars[-1]["date"])
        dates[close_date] = dates.get(close_date, 0) + 1
        tags, values = find_setups(bars, weekly, benchmark)
        if not tags:
            continue
        plan = planned_levels(tags, values)
        completed_candle_change_pct = (
            100.0 * (bars[-1]["close"] / bars[-2]["close"] - 1)
            if len(bars) > 1 and bars[-2]["close"] else None
        )
        quote_change_pct = _quote_change_pct(history, bars, now_utc)
        daily_change_pct = (
            quote_change_pct if quote_change_pct is not None else completed_candle_change_pct
        )
        strengths = ("NIFTY 50 relative strength %+.2f%% over 20 sessions" % values["relative_strength_pct"]
                     if values["relative_strength_pct"] is not None else "NIFTY 50 relative strength unavailable")
        explanation = (
            "%s weekly trend; %s daily trend; %s; RSI %.1f; relative volume %s; %s; "
            "score %d/100 (weekly 30, daily 20, setup up to 20, momentum 15, relative strength 15)"
            % (values["weekly_trend"], values["daily_trend"], ", ".join(tags), values["rsi"],
               "%.2fx" % values["relative_volume"] if values["relative_volume"] is not None else "unavailable",
               strengths, values["score"]))
        hits.append({
            "symbol": symbol, "yahoo_symbol": history.get("yahoo_symbol"),
            "company_name": history.get("company_name"), "setups": tags, "score": values["score"],
            "latest_price": history.get("latest_price"), "latest_at": history.get("latest_at"),
            "daily_change_pct": daily_change_pct,
            "completed_candle_change_pct": completed_candle_change_pct,
            "daily_change_source": "quote" if quote_change_pct is not None else "completed_candle",
            "close": round(values["close"], 2), "close_date": values["close_date"],
            "weekly_trend": values["weekly_trend"], "daily_trend": values["daily_trend"],
            "ema20": values["ema20"], "ema50": values["ema50"], "ema200": values["ema200"],
            "rsi": values["rsi"], "macd": values["macd"], "macd_signal": values["macd_signal"],
            "macd_histogram": values["macd_histogram"], "atr": values["atr"],
            "volume": values["volume"], "relative_volume": values["relative_volume"],
            "relative_strength_pct": values["relative_strength_pct"],
            "breakout_level": values["breakout_level"],
            "signal_explanation": explanation,
            "entry_zone_low": plan.get("entry_zone_low"), "entry_zone_high": plan.get("entry_zone_high"),
            "stop_loss": plan.get("stop_loss"), "target": plan.get("target"),
            "risk_reward": plan.get("risk_reward"), "plan_method": plan.get("plan_method"),
        })
    hits.sort(key=lambda item: (-item["score"], item["symbol"]))
    last_date = max(dates) if dates else None
    counts["hits"] = len(hits)
    return hits, counts, last_date


# ---------------------------------------------------------------- opening-range breakout

def slot(day, k):
    return datetime.datetime.combine(day, OPEN) + datetime.timedelta(minutes=BAR_MIN * k)


def session_bars(series, day, cutoff):
    """5-minute bars of `day` that are complete at `cutoff` (naive New York time),
    on the grid, with a close. Sorted, one per slot."""
    s = session(day)
    close_t = s[1] if s else CLOSE
    out = {}
    hs, ls = series.get("h"), series.get("l")
    for i, ts in enumerate(series["t"]):
        c = series["c"][i]
        if c is None:
            continue
        et = ts_to_eastern(ts)
        if et.date() != day or et.second or et.minute % BAR_MIN:
            continue  # another day, or the live tick off the grid
        if et.time() < OPEN or et.time() >= close_t:
            continue  # pre-market, after hours, the 4:00 PM closing print
        if et + datetime.timedelta(minutes=BAR_MIN) > cutoff:
            continue  # still in progress at the cutoff
        v = series.get("v")
        out[et] = {"start": et, "c": float(c),
                   "h": None if not hs or hs[i] is None else float(hs[i]),
                   "l": None if not ls or ls[i] is None else float(ls[i]),
                   "v": (v[i] or 0) if v else 0}
    return [out[k] for k in sorted(out)]


def usable(bars, day, cutoff, n_range):
    """Every slot from 9:30 to the cutoff is there, and at least the range."""
    want = int((cutoff - slot(day, 0)).total_seconds() // (BAR_MIN * 60))
    s = session(day)
    if s:
        want = min(want, int((datetime.datetime.combine(day, s[1]) - slot(day, 0)).total_seconds()
                             // (BAR_MIN * 60)))
    if want < n_range or len(bars) != want:
        return False
    return all(b["start"] == slot(day, k) for k, b in enumerate(bars))


def orb_candidate(bars, n_range):
    """Stage 1, closes only: some completed bar after the range closed at or above
    the highest close of the range. Necessary for a breakout (range high >= any range close)."""
    top = max(b["c"] for b in bars[:n_range])
    return any(b["c"] >= top for b in bars[n_range:])


def orb_hit(bars, n_range):
    """Stage 2, real highs and lows: the first completed bar to CLOSE above the range high."""
    rng = bars[:n_range]
    if any(b["h"] is None or b["l"] is None for b in rng):
        return None
    oh = max(b["h"] for b in rng)
    ol = min(b["l"] for b in rng)
    for k in range(n_range, len(bars)):
        b = bars[k]
        if b["c"] > oh:
            closes_at = b["start"] + datetime.timedelta(minutes=BAR_MIN)
            return {"price": round(b["c"], 2), "at": clock_label(closes_at),
                    "bar_start": b["start"].strftime("%H:%M"), "bar_index": k,
                    "or_high": round(oh, 2), "or_low": round(ol, 2),
                    "pct_over": round((b["c"] / oh - 1) * 100, 2), "_t": closes_at}
    return None


def orb_window(now_utc, at, or_minutes, until, explicit_day=None):
    """-> (day, cutoff naive ET) or raise ScanError with the plain message."""
    now = to_eastern(now_utc)
    day = explicit_day or now.date()
    if or_minutes < BAR_MIN or or_minutes % BAR_MIN or or_minutes > 120:
        raise ScanError("--or-minutes wants a multiple of 5 from 5 to 120 (15 is the classic)")
    ok, why = trading_day(day)
    if not ok:
        raise ScanError("No session on %s (%s): the market is closed. Run orb on a trading day "
                        "after the opening range, or replay a past day with --offline." % (day_label(day), why))
    s = session(day)
    range_end = slot(day, or_minutes // BAR_MIN)
    first_close = range_end + datetime.timedelta(minutes=BAR_MIN)
    close_dt = datetime.datetime.combine(day, s[1])
    if at is not None:
        cutoff = datetime.datetime.combine(day, at)
        if explicit_day is None and cutoff > now + datetime.timedelta(seconds=59):
            raise ScanError("--at %s is later than now (%s ET)." % (at.strftime("%H:%M"), clock_label(now)))
        if cutoff > close_dt:
            raise ScanError("--at %s is after the %s close on %s." % (at.strftime("%H:%M"), clock_label(close_dt),
                                                                       day_label(day)))
    else:
        cutoff = now.replace(second=0, microsecond=0)
        if cutoff >= close_dt:
            raise ScanError("The market closed at %s ET on %s. Replay the session with --at 10:15."
                            % (clock_label(close_dt), day_label(day)))
    if cutoff < first_close:
        raise ScanError("It is %s ET: the %d-minute opening range runs 9:30 to %s and the first bar after it "
                        "closes at %s. Run orb again after %s."
                        % (clock_label(cutoff), or_minutes, clock_label(range_end), clock_label(first_close),
                           clock_label(first_close)))
    if until is not None and cutoff.time() > until:
        raise ScanError("It is %s ET, after %s, your last time for new entries (no_entries_after): an "
                        "opening-range breakout found now is expired. Run orb tomorrow after %s, or replay "
                        "today with --at 10:15." % (clock_label(cutoff), until.strftime("%H:%M"),
                                                      clock_label(first_close)))
    return day, cutoff


def scan_orb(stage1, symbols, day, cutoff, or_minutes, min_price=0.0, min_volume=0, confirm=None,
             max_confirm=None):
    """stage1 = {SYM: series} with closes (spark or v8). confirm(sym) -> series with highs/lows
    (None = use the stage-1 series). With confirm and max_confirm, only the max_confirm most
    traded candidates (price x volume so far) are confirmed; the rest are counted as unconfirmed.
    Returns (hits, counts, failed {sym: why})."""
    n_range = or_minutes // BAR_MIN
    counts = {"requested": len(symbols), "fetched": 0, "unusable": 0, "illiquid": 0, "scanned": 0,
              "candidates": 0, "confirmed": 0, "unconfirmed": 0}
    hits, failed, cands = [], {}, []
    for sym in symbols:
        s = stage1.get(sym)
        if not s:
            continue
        counts["fetched"] += 1
        bars = session_bars(s, day, cutoff)
        if not usable(bars, day, cutoff, n_range):
            counts["unusable"] += 1
            continue
        vol = sum(b["v"] for b in bars) if s.get("v") else (s.get("meta") or {}).get("regularMarketVolume") or 0
        if bars[-1]["c"] < min_price or vol < min_volume:
            counts["illiquid"] += 1
            continue
        counts["scanned"] += 1
        if orb_candidate(bars, n_range):
            cands.append((sym, bars, bars[-1]["c"] * vol))
    counts["candidates"] = len(cands)
    if confirm is not None and max_confirm and len(cands) > max_confirm:
        cands.sort(key=lambda x: -x[2])
        counts["unconfirmed"] = len(cands) - max_confirm
        cands = cands[:max_confirm]
    for sym, bars, _ in cands:
        full = bars
        if confirm is not None:
            try:
                s2 = confirm(sym)
            except ScanError as e:
                failed[sym] = str(e)
                continue
            full = session_bars(s2, day, cutoff)
            if not usable(full, day, cutoff, n_range):
                failed[sym] = "the v8 chart has a missing bar"
                continue
        counts["confirmed"] += 1
        h = orb_hit(full, n_range)
        if h:
            hits.append(dict({"symbol": sym, "setups": ["orb"]}, **h))
    hits.sort(key=lambda x: (x["_t"], x["symbol"]))
    for h in hits:
        del h["_t"]
    counts["hits"] = len(hits)
    return hits, counts, failed


# ---------------------------------------------------------------- fetching

def progress(a, msg):
    if not getattr(a, "json", False) and not getattr(a, "quiet", False):
        print(msg, file=sys.stderr)


def fetch_spark(symbols, rng, interval, pause, a=None):
    """Batches of 20. -> ({SYM: series}, {SYM: error})."""
    data, failed = {}, {}
    batches = [symbols[i:i + SPARK_MAX] for i in range(0, len(symbols), SPARK_MAX)]
    for k, batch in enumerate(batches):
        if k and pause:
            SLEEP(pause)
        wanted = {to_yahoo(s): s for s in batch}
        try:
            got = parse_spark(yahoo_get(spark_path(batch, rng, interval)), wanted)
        except (ScanError, ValueError) as e:
            for s in batch:
                failed[s] = str(e)
            continue
        for s in batch:
            if s in got:
                data[s] = got[s]
            else:
                failed[s] = "no data from Yahoo"
        if a is not None and len(batches) > 25 and (k + 1) % 50 == 0:
            progress(a, "  spark %d of %d requests" % (k + 1, len(batches)))
    return data, failed


def read_symbols(a, offline_syms=None):
    path = a.universe or DEFAULT_UNIVERSE
    try:
        if not os.path.exists(path) and not a.universe:
            write_nifty500(fetch_nifty500(), path)
        rows = read_nifty500(path)
    except MarketDataError as exc:
        raise ScanError(str(exc))
    by_symbol = {row["symbol"]: row for row in rows}
    if a.symbols:
        syms = [s for s in re.split(r"[,\s]+", a.symbols.upper()) if s]
    elif a.watchlist:
        syms = symbols_from_file(a.watchlist)
    elif offline_syms is not None and not a.universe:
        syms = sorted(offline_syms)
    else:
        syms = [row["symbol"] for row in rows]
    out = []
    for s in syms:
        s = s.upper()
        if s.endswith(".NS"):
            s = s[:-3]
        if s not in by_symbol:
            raise ScanError("%s is not a constituent in %s; only NSE universe symbols are accepted"
                            % (s, path))
        if s not in out:
            out.append(s)
    if a.limit:
        out = out[:a.limit]
    if not out:
        raise ScanError("no symbols to scan")
    return out


def symbols_from_file(path):
    if not os.path.exists(path):
        raise ScanError("no file at %s" % path)
    with open(path, encoding="utf-8") as fh:
        text = fh.read()
    if text.lstrip().startswith(("{", "[")):
        try:
            doc = json.loads(text)
        except ValueError as e:
            raise ScanError("%s is not valid JSON: %s" % (path, e))
        items = doc.get("hits", []) if isinstance(doc, dict) else doc
        return [str(x.get("symbol") if isinstance(x, dict) else x).upper() for x in items if x]
    if path.lower().endswith(".csv"):
        try:
            return [row["symbol"].strip().upper() for row in csv.DictReader(io.StringIO(text))
                    if row.get("symbol")]
        except (KeyError, TypeError):
            raise ScanError("%s is not a recognized NSE universe CSV" % path)
    out = []
    for ln in text.splitlines():
        ln = ln.strip()
        if ln and not ln.startswith("#"):
            out.append(ln.split("|")[0].strip().upper())
    return out


def read_config(path):
    if not path or not os.path.exists(path):
        return {}
    try:
        with open(path, encoding="utf-8") as fh:
            cfg = json.load(fh)
    except ValueError as e:
        raise ScanError("%s is not valid JSON: %s" % (path, e))
    return cfg if isinstance(cfg, dict) else {}


def write_json(path, doc):
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(doc, fh, indent=2)
        fh.write("\n")


def money(x):
    return "₹{:,.2f}".format(x)


# ---------------------------------------------------------------- commands

def cmd_universe(a):
    t0 = time.time()
    try:
        if a.offline:
            with open(a.offline, encoding="utf-8-sig") as fh:
                rows = __import__("trader_market").parse_nifty500_csv(fh.read())
        else:
            rows = fetch_nifty500()
    except (OSError, MarketDataError) as exc:
        raise ScanError(str(exc))
    if not a.no_write:
        write_nifty500(rows, a.out)
    if a.json:
        print(json.dumps({"count": len(rows), "source": "NSE Indices NIFTY 500",
                          "out": None if a.no_write else a.out,
                          "seconds": round(time.time() - t0, 1)}, indent=2))
    else:
        print("Loaded %s official NIFTY 500 constituents, including eligible EQ/BE/RR series."
              % "{:,}".format(len(rows)))
        print("Yahoo symbols are stored separately as SYMBOL.NS; no US ticker fallback is used.")
        if not a.no_write:
            print("Wrote %s." % a.out)
    return 0 if rows else 1


def cmd_refresh_calendar(a):
    try:
        doc = refresh_calendar(a.out)
        years = sorted(doc["holidays"])
        global MARKET_HOLIDAYS
        MARKET_HOLIDAYS = load_holidays(a.out)
    except MarketDataError as exc:
        raise ScanError(str(exc))
    print("Refreshed official NSE CM holidays for %s to %s." % (years[0], years[-1]))
    print("Wrote %s." % a.out)
    return 0


def cmd_daily(a):
    t0 = time.time()
    now = parse_now(a.now)
    offline_syms = None
    if a.offline:
        data, failed = load_offline(a.offline)
        offline_syms = sorted(set(data) | set(failed))
    symbols = read_symbols(a, offline_syms)
    universe_rows = read_nifty500(a.universe or DEFAULT_UNIVERSE)
    universe = {row["symbol"]: row for row in universe_rows}
    histories, failed = {}, {}
    if a.offline:
        for symbol in symbols:
            raw = data.get(symbol) or data.get(symbol + ".NS")
            if raw:
                histories[symbol] = raw
            else:
                failed[symbol] = "no offline Yahoo chart"
    else:
        progress(a, "Fetching confirmed daily OHLCV history for %s NSE symbols..." % "{:,}".format(len(symbols)))
        expected_close = latest_completed_session(now, MARKET_HOLIDAYS)
        for index, symbol in enumerate(symbols):
            history = None
            last_error = None
            for attempt in range(2):
                if attempt:
                    SLEEP(2.0 * attempt)
                try:
                    fetched = fetch_history(symbol, "1d", "2y", set(universe), pause=0)
                    actual = None
                    bars = fetched.get("bars", []) if isinstance(fetched, dict) else []
                    dates = [b.get("date") for b in bars if b.get("date")]
                    if dates:
                        actual = max(dates)
                    fetched["company_name"] = universe[symbol]["company_name"]
                    history = fetched
                    last_error = None
                    if actual == expected_close.isoformat():
                        break
                    last_error = "latest completed daily bar %s; expected %s" % (actual or "unavailable", expected_close.isoformat())
                except MarketDataError as exc:
                    last_error = str(exc)
            if history is None:
                failed[symbol] = last_error or "no daily history returned"
            else:
                histories[symbol] = history
                if last_error:
                    failed[symbol] = last_error
            if a.pause and index + 1 < len(symbols):
                SLEEP(a.pause)
            if (index + 1) % 50 == 0:
                progress(a, "  downloaded %s of %s daily charts" % (index + 1, len(symbols)))
    benchmark = None
    try:
        benchmark = fetch_history("^NSEI", "1d", "2y", pause=a.pause)
    except MarketDataError as exc:
        progress(a, "NIFTY 50 relative strength unavailable: %s" % exc)
    try:
        hits, counts, last_date = scan_daily(histories, symbols, now, a.min_price, a.min_volume, benchmark)
    except MarketDataError as exc:
        raise ScanError(str(exc))
    counts["fetched"] = len(histories)
    nfailed = len(symbols) - counts["fetched"]
    as_of = ("%s close IST" % last_date.isoformat()) if last_date else None
    try:
        expected_close_date = latest_completed_session(now, MARKET_HOLIDAYS)
    except MarketDataError as exc:
        raise ScanError(str(exc))
    all_hits = hits
    hits = _fresh_daily_hits(all_hits, expected_close_date)
    stale_hit_count = len(all_hits) - len(hits)
    if hits:
        last_date = max(datetime.date.fromisoformat(hit["close_date"]) for hit in hits)
    as_of = ("%s close IST" % last_date.isoformat()) if last_date else None
    data_status = "missing" if last_date is None else (
        "current" if last_date == expected_close_date else "delayed"
    )
    counts["hits"] = len(hits)
    counts["stale_hits_excluded"] = stale_hit_count
    doc = {"created_by": "trader-scanner", "created_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "mode": "swing",
           "timezone": "Asia/Kolkata", "currency": "INR", "as_of": as_of,
           "freshness": {"status": "fresh" if data_status == "current" else "stale",
                         "expected_date": expected_close_date.isoformat(),
                         "actual_date": last_date.isoformat() if last_date else None,
                         "stale_hit_count": stale_hit_count},
           "universe": len(symbols), "scanned": counts["scanned"], "failed": nfailed,
           "source": "Yahoo Finance (unofficial)", "benchmark": "^NSEI",
           "filters": {"min_price_inr": a.min_price, "min_daily_volume": a.min_volume},
           "stale_hits_excluded": stale_hit_count, "note": NOTE, "hits": hits}
    if a.offline:
        doc["offline"] = os.path.basename(a.offline.rstrip("/"))
    if not a.no_write:
        write_json(a.out, doc)
    if a.json:
        print(json.dumps(dict(doc, counts=counts, seconds=round(time.time() - t0, 1)), indent=2))
        return 0 if hits else 1
    local = to_eastern(now)
    print("NSE swing scan, %s IST, latest completed daily closes through %s." % (
        local.strftime("%a %Y-%m-%d %H:%M"), last_date.isoformat() if last_date else "nothing"))
    if last_date is None:
        print("WARNING: No completed Yahoo daily candles are available; expected a close for %s." %
              expected_close_date.isoformat())
    elif last_date < expected_close_date:
        print("WARNING: Yahoo daily candles are delayed; expected %s but latest complete close is %s. "
              "Quotes may be newer; outdated setups are excluded." %
              (expected_close_date.isoformat(), last_date.isoformat()))
    elif stale_hit_count:
        print("WARNING: Some setups use older candles than expected (%s); outdated setups are excluded." %
              expected_close_date.isoformat())
    if stale_hit_count:
        print("Excluded %d setup%s based on stale daily candles." %
              (stale_hit_count, "" if stale_hit_count == 1 else "s"))
    print("Fetched %s of %s charts%s. %s passed the liquidity filter (₹%s+ and %s+ shares)%s; "
          "%s scanned." % ("{:,}".format(counts["fetched"]), "{:,}".format(len(symbols)),
                           (" (%s failed or had no data)" % "{:,}".format(nfailed)) if nfailed else "",
                           "{:,}".format(counts["fetched"] - counts["illiquid"]), _n(a.min_price),
                           "{:,}".format(a.min_volume),
                           (", %d had under %d days" % (counts["short"], MIN_DAILY_BARS)) if counts["short"] else "",
                           "{:,}".format(counts["scanned"])))
    if hits:
        per = [(k, sum(1 for h in hits if k in h["setups"])) for k, _ in SETUPS]
        print("%d chart%s matched a setup: %s." % (len(hits), "" if len(hits) == 1 else "s",
                                                  ", ".join("%d %s" % (n, LABEL[k]) for k, n in per if n)))
        print("Highest transparent setup score first:")
    else:
        print("No current setups.")
    for h in hits[:a.show]:
        change = "%+.2f%%" % h["daily_change_pct"] if h["daily_change_pct"] is not None else "n/a"
        plan = (
            "entry %s-%s stop %s target %s R:R %s"
            % (tuple(money(h[key]) for key in (
                "entry_zone_low", "entry_zone_high", "stop_loss", "target"
            )) + ("%.2f" % h["risk_reward"],))
            if h["risk_reward"] is not None
            else "levels unavailable"
        )
        quote = money(h["latest_price"]) if h["latest_price"] is not None else "quote n/a"
        print("  %-14s %-32s %10s %8s  %s/%s  RSI %5.1f  RV %s  score %3d  %s" % (
            h["symbol"] + ".NS", h["company_name"] or "Company name unavailable", quote, change,
            h["weekly_trend"], h["daily_trend"], h["rsi"],
            "%.2fx" % h["relative_volume"] if h["relative_volume"] is not None else "n/a",
            h["score"], ", ".join(LABEL[t] for t in h["setups"])))
        print("    confirmed close %s on %s | %s | %s | %s" %
              (money(h["close"]), h["close_date"], plan,
               h["latest_at"] or "quote timestamp unavailable",
                                     h["signal_explanation"]))
    if len(hits) > a.show:
        print("  ... and %d more in the watchlist (--show N for more)." % (len(hits) - a.show))
    if not a.no_write:
        print("Wrote %s (mode daily, %d hit%s)." % (a.out, len(hits), "" if len(hits) == 1 else "s"))
    print(NOTE + " Signals use completed candles only; Yahoo prices may be delayed.")
    # A completed scan with no matches is still a successful run. In
    # particular, scheduled workflows must be allowed to commit the empty result.
    return 0


def cmd_history(a):
    try:
        rows = read_nifty500(a.universe)
        known = {row["symbol"] for row in rows}
        symbol = a.symbol.upper()
        if symbol.endswith(".NS"):
            symbol = symbol[:-3]
        if symbol not in known:
            raise ScanError("%s is not in the NIFTY 500 NSE universe" % symbol)
        history = fetch_history(symbol, a.interval, a.period, known, pause=a.pause)
    except MarketDataError as exc:
        raise ScanError(str(exc))
    result = {"symbol": history["symbol"], "yahoo_symbol": history["yahoo_symbol"],
              "currency": history.get("currency"), "interval": a.interval,
              "latest_price": history.get("latest_price"), "latest_at": history.get("latest_at"),
              "bar_count": len(history["bars"]), "timezone": "Asia/Kolkata", "bars": history["bars"]}
    if a.json:
        print(json.dumps(result, indent=2))
    else:
        print("%s (%s), %s bars, Yahoo Finance, Asia/Kolkata" %
              (result["symbol"], result["yahoo_symbol"], result["bar_count"]))
        print("Latest available price: %s at %s" %
              (money(result["latest_price"]) if result["latest_price"] is not None else "unavailable",
               result["latest_at"] or "timestamp unavailable"))
    return 0


def _n(x):
    x = float(x)
    return str(int(x)) if x == int(x) else "%.2f" % x


def cmd_orb(a):
    t0 = time.time()
    now = parse_now(a.now)
    at = parse_hhmm(a.at) if a.at else None
    cfg = read_config(a.config)
    until = parse_hhmm(a.until or cfg.get("no_entries_after") or "15:30", "--until")
    data = failed = None
    explicit_day = None
    offline_syms = None
    if a.offline:
        data, failed = load_offline(a.offline)
        offline_syms = sorted(set(data) | set(failed))
        if not a.now:
            days = [ts_to_eastern(s["t"][-1]).date() for s in data.values() if s["t"]]
            if days:
                explicit_day = max(days)
                if at is None:
                    raise ScanError("offline replay: give --at HH:MM or --now \"YYYY-MM-DD HH:MM\"")
    day, cutoff = orb_window(now, at, a.or_minutes, until, explicit_day)
    symbols = read_symbols(a, offline_syms)
    confirm = None
    if not a.offline:
        today = to_eastern(parse_now(None)).date()
        if (today - day).days > 6:
            raise ScanError("Yahoo's free 5-minute history is short: replay %s with --offline" % day.isoformat())
        rng = "1d" if day == today else "5d"
        progress(a, "Stage 1: 5-minute closes for %s symbols (%d spark requests)..."
                 % ("{:,}".format(len(symbols)), (len(symbols) + SPARK_MAX - 1) // SPARK_MAX))
        data, failed = fetch_spark(symbols, rng, "%dm" % BAR_MIN, a.pause, a)
        done = []

        def confirm(sym):
            if a.pause:
                SLEEP(a.pause)
            done.append(sym)
            if len(done) % 50 == 0:
                progress(a, "  stage 2: %d v8 charts so far" % len(done))
            return parse_chart(yahoo_get(chart_path(sym, rng, "%dm" % BAR_MIN)), sym)
    hits, counts, failed2 = scan_orb(data, symbols, day, cutoff, a.or_minutes, a.min_price, a.min_volume, confirm,
                                     a.max_confirm)
    failed = dict(failed or {})
    failed.update(failed2)
    nfailed = len([s for s in symbols if s in failed])
    as_of = "%s %s ET" % (day.isoformat(), cutoff.strftime("%H:%M"))
    doc = {"created_by": "trader-scanner", "created_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "mode": "orb",
           "as_of": as_of, "universe": len(symbols), "scanned": counts["scanned"], "failed": nfailed,
           "unconfirmed": counts["unconfirmed"], "source": "yahoo", "or_minutes": a.or_minutes,
           "interval": "%dm" % BAR_MIN,
           "filters": {"min_price": a.min_price, "min_volume": a.min_volume}, "note": NOTE, "hits": hits}
    if a.offline:
        doc["offline"] = os.path.basename(a.offline.rstrip("/"))
    if not a.no_write:
        write_json(a.out, doc)
    if a.json:
        print(json.dumps(dict(doc, counts=counts, seconds=round(time.time() - t0, 1)), indent=2))
        return 0 if hits else 1
    print("Opening-range breakout scan, %s %s ET: %d-minute range (9:30 to %s), 5-minute bars, Yahoo."
          % (day_label(day), clock_label(cutoff), a.or_minutes, clock_label(slot(day, a.or_minutes // BAR_MIN))))
    print("Fetched %s of %s charts%s; %s usable%s; %s candidates, %s confirmed with real highs and lows."
          % ("{:,}".format(counts["fetched"]), "{:,}".format(len(symbols)),
             (" (%s failed or had no data)" % "{:,}".format(nfailed)) if nfailed else "",
             "{:,}".format(counts["scanned"]),
             (" (%s under the price / volume floor)" % "{:,}".format(counts["illiquid"])) if counts["illiquid"] else "",
             "{:,}".format(counts["candidates"]), "{:,}".format(counts["confirmed"])))
    if counts["unconfirmed"]:
        print("PARTIAL: %s more candidates were not checked (only the %s most traded are; --max-confirm 0 "
              "checks all)." % ("{:,}".format(counts["unconfirmed"]), "{:,}".format(a.max_confirm)))
    if hits:
        print("%d of %s charts closed above their opening-range high by %s:"
              % (len(hits), ("the %s checked" % "{:,}".format(counts["confirmed"])) if counts["unconfirmed"]
                 else "{:,}".format(counts["scanned"]), clock_label(cutoff)))
        for h in hits[:a.show]:
            print("  %8s  %-6s %10s  range %s to %s  %+.2f%% over" % (
                h["at"], h["symbol"], money(h["price"]), _p(h["or_low"]), _p(h["or_high"]), h["pct_over"]))
        if len(hits) > a.show:
            print("  ... and %d more in the watchlist (--show N for more)." % (len(hits) - a.show))
    else:
        print("No chart closed above its opening-range high by %s." % clock_label(cutoff))
    if not a.no_write:
        print("Wrote %s (mode orb, %d hit%s)." % (a.out, len(hits), "" if len(hits) == 1 else "s"))
    print(NOTE + " Next: pick one chart, then /trader-news TICKER and /trader-entry TICKER.")
    return 0 if hits else 1


def _p(x):
    return "{:,.2f}".format(x)


def main(argv=None):
    ap = argparse.ArgumentParser(description="NSE 500 swing scanner and Yahoo historical data.")
    sub = ap.add_subparsers(dest="cmd")

    p = sub.add_parser("universe", help="download the official NIFTY 500 constituent list")
    p.add_argument("--out", default=DEFAULT_UNIVERSE)
    p.add_argument("--offline", metavar="CSV", help="read a saved official NIFTY 500 CSV")
    p.add_argument("--no-write", action="store_true")
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("refresh-calendar", help="download NSE cash-market holidays")
    p.add_argument("--out", default=DEFAULT_CALENDAR)

    def common(p, min_price, min_volume):
        g = p.add_mutually_exclusive_group()
        g.add_argument("--symbols", help="comma-separated NSE symbols instead of the NIFTY 500")
        g.add_argument("--watchlist", metavar="FILE", help="a watchlist.json (hits) or a text file of tickers")
        p.add_argument("--universe", help="NIFTY 500 CSV (default %s)" % DEFAULT_UNIVERSE)
        p.add_argument("--limit", type=int, help="scan only the first N symbols")
        p.add_argument("--min-price", type=float, default=min_price, help="minimum price in INR")
        p.add_argument("--min-volume", type=int, default=min_volume, help="minimum completed daily volume")
        p.add_argument("--offline", metavar="PATH", help="saved Yahoo chart folder/file instead of the network")
        p.add_argument("--now", help='IST wall time (for example "2026-12-02 15:30") or an ISO UTC timestamp')
        p.add_argument("--out", default="trader/watchlist.json")
        p.add_argument("--no-write", action="store_true")
        p.add_argument("--pause", type=float, default=PAUSE, help="seconds between requests (%.1f)" % PAUSE)
        p.add_argument("--show", type=int, default=50, help="hits to print (all are written)")
        p.add_argument("--quiet", action="store_true")
        p.add_argument("--json", action="store_true")

    p = sub.add_parser("daily", help="scan confirmed daily and weekly swing setups")
    common(p, 0.0, 100000)

    p = sub.add_parser("history", help="download historical daily or weekly Yahoo candles")
    p.add_argument("symbol", help="NIFTY 500 NSE symbol, for example RELIANCE")
    p.add_argument("--interval", choices=("1d", "1wk"), default="1d")
    p.add_argument("--period", default="2y", help="Yahoo range (default: 2y)")
    p.add_argument("--universe", default=DEFAULT_UNIVERSE)
    p.add_argument("--pause", type=float, default=PAUSE)
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("orb", help="opening-range breakout scan (intraday)")
    common(p, 0.0, 0)
    p.add_argument("--at", metavar="HH:MM", help="cutoff time (default: now)")
    p.add_argument("--config", metavar="FILE", help="config JSON (default: none)")
    p.add_argument("--or-minutes", type=int, default=15, help="opening-range minutes (5-120, default 15)")
    p.add_argument("--max-confirm", type=int, default=MAX_CONFIRM,
                   help="max stage-2 confirmations (default %d)" % MAX_CONFIRM)
    p.add_argument("--until", metavar="HH:MM", help="no entries after this time (default 15:30)")

    a = ap.parse_args(argv)
    if not a.cmd:
        ap.print_help()
        return 1
    try:
        return {"universe": cmd_universe, "refresh-calendar": cmd_refresh_calendar,
                "daily": cmd_daily, "history": cmd_history, "orb": cmd_orb}[a.cmd](a)
    except ScanError as e:
        print("scan.py: %s" % e, file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("scan.py: stopped", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
