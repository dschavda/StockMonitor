# India Stock Monitor — NSE 500 Swing Trading Dashboard

Act as a senior Python developer and quantitative trading system architect.

Build a simple, professional swing-trading dashboard for the Indian stock market.

## 1. Main objective

Monitor all NSE 500 stocks and identify potential swing-trading opportunities.

Primary trading horizon: 2–20 trading days.

Use:
- Weekly charts for identifying the major trend.
- Daily charts for identifying trading setups and entry signals.

Do not build an intraday trading platform.

## 2. Existing GitHub project

Use Jake Schincariol's Day Trader Skill as a reference and reuse its useful Python functionality:

https://github.com/jakeschincariol/day-trader-skill

Adapt relevant scanner, news, entry, exit, risk, budget, alerts and backtesting functionality.

Replace intraday-specific logic with swing-trading methodology.

Keep the original repository and licence intact.

Do not unnecessarily duplicate existing code.

## 3. Technology

Keep the architecture simple:

- Python backend.
- FastAPI.
- React and TypeScript frontend.
- Yahoo Finance initially for market data.
- SQLite initially, with the option to migrate to PostgreSQL.

Use Docker only where it provides practical value.

## 4. Indian market

- NSE 500 universe.
- NSE stock symbols.
- Indian market calendar.
- Asia/Kolkata timezone.
- INR currency.
- Indian corporate announcements and financial news.

Use appropriate Indian market data sources.

## 5. Chart analysis

Weekly timeframe:
- EMA 20 and EMA 50.
- Major trend.
- Support and resistance.
- Relative strength against NIFTY 50.
- Sector strength.

Daily timeframe:
- EMA 20, EMA 50 and EMA 200.
- RSI.
- MACD.
- ATR.
- Volume and relative volume.
- Breakout and pullback detection.

Only use completed candles for confirmed signals.

## 6. Stock scanner

Scan the NSE 500 universe and identify:

1. Breakout setups.
2. Pullback setups.
3. Trend continuation.
4. Momentum opportunities.

Rank stocks using transparent scoring rules.

For every result display:
- Symbol.
- Company name.
- Latest available price.
- Daily percentage change.
- Weekly trend.
- Daily trend.
- RSI.
- Relative volume.
- Trading setup.
- Entry zone.
- Stop-loss.
- Target.
- Risk/reward ratio.
- Signal explanation.

## 7. Dashboard

Create five main sections:

1. Market Dashboard.
2. NSE 500 Scanner.
3. Stock Charts.
4. Watchlist.
5. Portfolio and Paper Trading.

Use a clean professional dark trading interface.

Support daily and weekly candlestick charts.

## 8. Risk management

Include:
- Configurable trading capital.
- Risk per trade.
- Position sizing.
- Stop-loss.
- Profit targets.
- Risk/reward calculations.
- Portfolio exposure.

Account for Indian transaction charges and slippage in performance calculations.

## 9. Development

Build incrementally.

Phase 1: Project setup and NSE 500 stock universe.

Phase 2: Yahoo Finance data provider and historical daily/weekly data.

Phase 3: Technical indicators and charts.

Phase 4: Swing-trading scanner.

Phase 5: Entry, exit and risk management.

Phase 6: Dashboard and watchlist.

Phase 7: Paper trading and backtesting.

Start with a working minimum version.

Do not build everything at once.

Test each phase before continuing.

## 10. Important rules

- Paper trading only.
- Never execute live orders automatically.
- Never fabricate stock prices.
- Display data timestamps.
- Flag delayed or missing data.
- Avoid look-ahead bias.
- Use explainable trading signals.
- Never guarantee trading profits.

Prioritise simplicity, reliability and maintainable code.