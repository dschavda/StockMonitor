---
name: trader-scanner
description: >-
  NSE 500 Swing Scanner. Refreshes the official NSE Indices constituent list,
  retrieves Yahoo Finance daily or weekly history for actual NSE symbols, and
  ranks explainable 2-20 trading-day breakout, pullback, trend-continuation,
  and momentum setups. Uses completed candles, Asia/Kolkata market hours,
  INR prices, NSE holidays, and NIFTY 50 relative strength. Reports missing
  or delayed data rather than inventing prices. Use when the user asks to scan
  NSE stocks, find swing setups, refresh the NSE universe, or inspect daily or
  weekly Yahoo candles.
argument-hint: "[universe | refresh-calendar | daily | history SYMBOL]"
---

# trader-scanner

The scanner ranks NSE 500 charts using documented rules. A match is a research
result, not a buy signal, prediction, or promise of profit. It uses no
intraday data and places no orders.

Run commands from the repository root:

```powershell
python trader-scanner\scan.py universe
python trader-scanner\scan.py refresh-calendar
python trader-scanner\scan.py daily
python trader-scanner\scan.py daily --symbols RELIANCE,TCS,INFY --json
python trader-scanner\scan.py history RELIANCE --interval 1d
python trader-scanner\scan.py history RELIANCE --interval 1wk
python trader-scanner\Swing.py --backfill-days 260
```

`universe` downloads the current NIFTY 500 constituent CSV and writes
`trader\universe.csv`, with separate NSE and Yahoo ticker columns.
`refresh-calendar` caches NSE cash-market holidays. Refresh the calendar when
the current year is not in the cache. An unknown year fails closed instead of
being assumed to have a valid session.

`daily` downloads daily OHLCV history, drops unfinished daily candles, derives
completed weekly candles for the major-trend check, and compares 20-session
relative performance against the NIFTY 50. It uses:

- Weekly EMA 20 and EMA 50 for the major trend.
- Daily EMA 20, EMA 50, EMA 200, RSI 14, MACD (12, 26, 9), ATR 14, and
  relative volume versus the prior 20 sessions.
- Breakout above the preceding 20-session high, rising EMA20 pullback, trend
  continuation, and momentum setups.
- An explainable score: weekly trend 30, daily trend 20, setup up to 20,
  momentum 15, and relative strength 15.

The JSON result includes symbol, company name, latest available quote and its
IST timestamp, completed-close date and change, trend labels, indicators,
setup, score, explanation, and illustrative ATR-based entry zone, stop, target,
and risk/reward. Missing quote metadata remains unavailable. Yahoo data is
unofficial and may be delayed or rate-limited.

`Swing.py` is the BSE EOD scanner. It downloads the official BSE CM UDiFF
bhavcopy CSV, maps BSE rows to NIFTY 500 members by ISIN, stores daily candles
in `trader\bse_swing.sqlite3`, and applies the same completed-candle swing rules.
Run it once with `--backfill-days 260` to build enough history for the 200-day
and weekly indicators; later runs only fetch the expected latest session. The
refresh workflow preserves the SQLite history between runs. BSE archives can
be delayed after the close: the scanner checks the BSE archive date, marks
missing sessions stale, and excludes setups without a candle for the expected
session. NIFTY 50 relative strength is unavailable in this EOD-only version.

Only NSE NIFTY 500 members are accepted; `RELIANCE` resolves to
`RELIANCE.NS`, while unrelated tickers such as `AAPL` are rejected. Use
`--offline PATH` to scan saved Yahoo chart JSON and `--no-write` to avoid
writing `trader\watchlist.json`.

The other original Day Trader skills have not yet been converted from their
US-market and intraday assumptions. Do not use them for NSE trading.

## Safety

- Research tooling only; not financial advice.
- Never describe a setup as guaranteed or as a sure profit.
- Yahoo prices may be delayed; report their timestamp and any missing data.
- The scanner never sends orders and supports paper trading only.
