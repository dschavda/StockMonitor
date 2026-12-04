# India Stock Monitor: NSE 500 Swing Scanner

This repository retains Jake Schincariol's MIT-licensed Day Trader skill pack
and adds NSE-focused market data, a daily/weekly swing scanner, and an
independent short-side scanner. The scanners are research tools: they use
completed candles and never place orders.

## Requirements

- The trading scanners use Python 3.8 or newer (including Python 3.15) and the standard library.
- The StockMonitor web app uses FastAPI/Uvicorn and React/TypeScript; see the setup below.
- Network access for the official NIFTY 500 constituent list, NSE F&O stock
  underlyings, NSE holiday calendar, and Yahoo Finance chart data.
- Yahoo Finance is unofficial and may delay, omit, or rate-limit data.

## Dynamic web application

The StockMonitor project root now contains a single-page React frontend and a
FastAPI backend. Scanner tabs fetch the latest saved JSON through the API; they
do not start a scan. Run the relevant scanner CLI command below whenever you
want to refresh the saved results.

From the **StockMonitor project root**, install dependencies once:

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
npm.cmd --prefix frontend install
```

Skip the `venv` command if `.venv` already exists.

Start the API and frontend in separate terminals:

```powershell
.\.venv\Scripts\python.exe -m uvicorn backend.api.main:app --reload --port 8001
npm.cmd --prefix frontend run dev
```

Open `http://127.0.0.1:5173/`. Use `npm.cmd --prefix frontend run build` to create
the production frontend; FastAPI serves that build when it exists.

For example, refresh the swing scanner's saved data from the project root:

```powershell
python day-trader-skill\trader-scanner\scan.py daily
```

Then select or refresh **Swing Scanner** in the web app. Use
`python day-trader-skill\trader-scanner\day_stocks.py`,
`python day-trader-skill\trader-scanner\shorts.py day`, or
`python day-trader-skill\trader-scanner\shorts.py swing` to update the other
scanner result files.

## Getting started

Run commands from this repository's root:

```powershell
python trader-scanner\scan.py universe
python trader-scanner\scan.py refresh-calendar
python trader-scanner\scan.py daily --limit 20
python trader-scanner\scan.py history RELIANCE --interval 1d
python trader-scanner\scan.py history RELIANCE --interval 1wk
python trader-scanner\day_stocks.py --limit 20
python trader-scanner\shorts.py day --limit 20
python trader-scanner\shorts.py swing --limit 20
python -m unittest discover -s tests -v
```

`universe` refreshes `trader\universe.csv` from the official NIFTY Indices
NIFTY 500 CSV. The file keeps NSE symbols, company names, series, and Yahoo
symbols (`SYMBOL.NS`) in separate columns. The checked-in list is a convenient
snapshot; refresh it when constituents change. `refresh-calendar` caches NSE
cash-market holidays in `trader\nse_calendar.json`. Refresh the calendar when
the current year is not present; unknown calendar years are not treated as
trading sessions.

The scanner accepts constituent symbols such as `RELIANCE` or an explicit
`RELIANCE.NS`; it rejects symbols outside the supplied NIFTY universe rather
than blindly appending `.NS` to arbitrary tickers.

## Independent short-side scanner

`trader-scanner\shorts.py` is independent of the existing long scanner. It
downloads NSE's published [F&O permitted lot-size CSV](https://nsearchives.nseindia.com/content/fo/fo_mktlots.csv)
each time it runs and extracts the stock underlyings; index rows are excluded.
Run `python trader-scanner\shorts.py day` for intraday 5-minute and 15-minute
signals, or `python trader-scanner\shorts.py swing` for daily signals with
weekly trend context. The long scanner remains on the NIFTY 500. Use
`--limit 20` for a quick short scan and `--symbols RELIANCE,TCS` to select
specific F&O stocks. Yahoo requests may take several minutes for the full
universe and may be rate-limited.

The intraday mode downloads full 5-minute OHLCV, derives 15-minute bars only
from three complete 5-minute bars, and uses the latest completed candle:

- **Support breakdown:** close below the prior three completed bars' lowest low.
- **VWAP rejection:** candle reaches or exceeds session VWAP and closes below it.
- **Failed breakout:** candle trades above the prior three-bar high but closes back below it.
- **Bear flag:** five-bar decline of at least 1%, followed by a 3-8 bar pause with
  no more than a 50% retracement, then a completed close below the flag.

During NSE market hours, intraday scanners use only completed candles from the
current session. Before the open, after the close, on weekends, and on holidays,
they use the latest completed NSE session instead. The `signal_session_date`
field identifies the session used, including for manual scans run from another
timezone.

The swing mode uses completed daily candles and aggregates completed weekly
trend context:

- **Support breakdown:** daily close below the prior 20 sessions' support.
- **Failed breakout:** daily high exceeds the prior 20-session high but closes below it.
- **Bear flag:** five-session decline of at least 5%, a 3-8 session pause with
  no more than a 50% retracement, then a completed close below the flag.

Daily and weekly EMA20/EMA50 alignment contributes to the transparent swing
score; intraday scores award 25 points per confirmed pattern. Outputs are
separate: `trader\dayshorts.json` and `trader\swingshorts.json`. The
`frontend\DayShorts.html` and `frontend\SwingShorts.html` pages read those
files and never execute the scanner. Refresh the page after rerunning the CLI.
Short-sale availability, especially overnight, depends on the instrument,
exchange segment, and broker. Signals are not trade instructions or financial
advice.

## Data and signal rules

- Exchange: NSE India; timezone: `Asia/Kolkata`; regular session: 09:15-15:30
  IST, weekdays excluding the NSE cash-market holiday calendar.
- Currency: INR. Yahoo chart timestamps are converted to IST.
- Yahoo daily and weekly endpoints return OHLCV history and the latest quote
  metadata. Missing prices remain missing; unavailable symbols are reported,
  not filled with fabricated values.
- Daily signals use completed daily candles only. Weekly trend is aggregated
  from completed daily candles, so an unfinished week cannot confirm a signal.
- Indicators: daily EMA 20/50/200, RSI 14, MACD (12, 26, 9), ATR 14, and
  relative volume against the prior 20 completed sessions. Weekly trend uses
  EMA 20/50. Relative strength compares the latest 20-session return with the
  NIFTY 50 (`^NSEI`).
- Setups: 20-session high breakout, rising-EMA20 pullback, trend continuation,
  and momentum. A transparent 100-point score weights weekly trend (30),
  daily trend (20), setup (up to 20), momentum (15), and relative strength
  (15).
- Results include the signal date, latest available price and timestamp,
  daily change, trend, indicators, relative volume, setup explanation, and
  illustrative entry/stop/target levels. Levels use the completed close and
  daily ATR; they are not recommendations or guaranteed fills.

Example:

```powershell
python trader-scanner\scan.py daily --symbols RELIANCE,TCS,INFY --json
```

Use `--offline PATH` with saved Yahoo chart JSON for a network-free scan.
`--now` accepts an IST wall time such as `2026-12-02 15:30` or a timestamp
with an explicit UTC offset. Daily results are written to
`trader\watchlist.json` unless `--no-write` is set.

## DayStocks intraday breakout add-on

`trader-scanner\day_stocks.py` is a separate, optional intraday research
scanner. It checks the latest **completed** 5-minute and 15-minute candles
against the highest high of the preceding three candles. A gap in those bars
prevents confirmation. The output includes the NSE symbol, separate Yahoo
`SYMBOL.NS` ticker, price, breakout level, candle close time in IST, and
relative volume versus those preceding candles. Yahoo's 5-day intraday
history is unofficial and may be delayed or incomplete.

Run a small scan with `python trader-scanner\day_stocks.py --limit 20`, or
select symbols with `--symbols RELIANCE,TCS`. By default the result is written
to `trader\daystocks.json`, which the StockMonitor frontend's **DayStocks**
page reads. This add-on does not modify the swing scanner's `watchlist.json`
and does not place orders.

## Scope and safety

The shared NSE market module, daily/weekly long scanner, DayStocks breakout
scanner, and independent DayShorts/SwingShorts research scanner are adapted
for NSE research. The other original skills (entry, exit, risk, budget,
alerts, and time-machine) still contain US-market or intraday behavior and
are not suitable for NSE trading until separately adapted. Do not use them
to evaluate or place NSE trades. Paper trading only; this project does not
execute live orders.

This is software, not financial advice. Signals can fail, market data can be
delayed or wrong, and stop levels do not guarantee execution prices.

The original [MIT licence](./LICENSE) is unchanged.
