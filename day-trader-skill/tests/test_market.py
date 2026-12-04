import datetime
import json
import os
import unittest

import trader_market as market
from _load import ROOT


class NseMarket(unittest.TestCase):
    def test_latest_intraday_session_uses_last_closed_session_outside_market_hours(self):
        calendar = {2026: {}}
        before_open = datetime.datetime(2026, 12, 4, 9, 14, tzinfo=market.IST)
        during_session = datetime.datetime(2026, 12, 4, 9, 15, tzinfo=market.IST)
        after_close = datetime.datetime(2026, 12, 4, 15, 30, tzinfo=market.IST)

        self.assertEqual(
            market.latest_intraday_session(before_open, calendar),
            datetime.date(2026, 12, 3),
        )
        self.assertEqual(
            market.latest_intraday_session(during_session, calendar),
            datetime.date(2026, 12, 4),
        )
        self.assertEqual(
            market.latest_intraday_session(after_close, calendar),
            datetime.date(2026, 12, 4),
        )

    def test_timezone_hours_holiday_and_explicit_calendar_refresh(self):
        parsed = market.parse_now("2026-12-02 09:15")
        self.assertEqual(market.to_ist(parsed), datetime.datetime(2026, 12, 2, 9, 15))
        self.assertEqual(market.MARKET_OPEN, datetime.time(9, 15))
        self.assertEqual(market.MARKET_CLOSE, datetime.time(15, 30))
        self.assertEqual(market.trading_day(datetime.date(2026, 1, 26))[0], False)
        self.assertEqual(market.trading_day(datetime.date(2026, 1, 27))[0], True)
        self.assertEqual(market.trading_day(datetime.date(2026, 1, 31))[0], False)

    def test_nifty_snapshot_keeps_symbol_name_and_yahoo_symbol_separate(self):
        rows = market.read_nifty500(os.path.join(ROOT, "trader", "universe.csv"))
        self.assertGreaterEqual(len(rows), 490)
        by_symbol = {row["symbol"]: row for row in rows}
        for symbol, company in (
            ("RELIANCE", "Reliance Industries Ltd."),
            ("TCS", "Tata Consultancy Services Ltd."),
            ("INFY", "Infosys Ltd."),
            ("HDFCBANK", "HDFC Bank Ltd."),
            ("ICICIBANK", "ICICI Bank Ltd."),
            ("SBIN", "State Bank of India"),
        ):
            self.assertEqual(by_symbol[symbol]["company_name"], company)
            self.assertEqual(by_symbol[symbol]["yahoo_symbol"], symbol + ".NS")

    def test_yahoo_resolution_requires_nse_membership(self):
        known = {"RELIANCE", "TCS"}
        self.assertEqual(market.yahoo_ticker("RELIANCE", known), "RELIANCE.NS")
        self.assertEqual(market.yahoo_ticker("TCS.NS", known), "TCS.NS")
        self.assertIn("RELIANCE.NS", market.chart_url("RELIANCE", "1d", "2y", known))
        with self.assertRaises(market.MarketDataError):
            market.yahoo_ticker("AAPL", known)
        with self.assertRaises(market.MarketDataError):
            market.yahoo_ticker("UNKNOWN.NS", known)

    def test_official_constituent_parser_retains_series_and_names(self):
        rows = ["Company Name,Industry,Symbol,Series,ISIN Code"]
        rows.extend("Company %03d,Industry,SYM%03d,EQ,ISIN%03d" % (i, i, i) for i in range(499))
        rows.append("Listed Trust,Real Estate,BIRET,RR,ISINRR")
        parsed = market.parse_nifty500_csv("\n".join(rows))
        self.assertEqual(len(parsed), 500)
        trust = next(row for row in parsed if row["symbol"] == "BIRET")
        self.assertEqual((trust["series"], trust["yahoo_symbol"]), ("RR", "BIRET.NS"))

    def test_yahoo_chart_parses_ohlcv_and_ist_timestamp(self):
        stamp = int(datetime.datetime(2026, 12, 1, 3, 45, tzinfo=market.UTC).timestamp())
        response = {
            "chart": {
                "result": [{
                    "meta": {"symbol": "RELIANCE.NS", "currency": "INR", "regularMarketPrice": 1400,
                             "regularMarketTime": stamp, "chartPreviousClose": 1390},
                    "timestamp": [stamp],
                    "indicators": {"quote": [{"open": [1390], "high": [1410], "low": [1385],
                                                "close": [1400], "volume": [1000]}]},
                }],
                "error": None,
            }
        }
        parsed = market.parse_yahoo_chart(json.dumps(response), "RELIANCE", {"RELIANCE"})
        self.assertEqual(parsed["yahoo_symbol"], "RELIANCE.NS")
        self.assertEqual(parsed["currency"], "INR")
        self.assertEqual(parsed["latest_price"], 1400)
        self.assertEqual(parsed["previous_close"], 1390)
        self.assertEqual(parsed["latest_at"], "2026-12-01 09:15:00")
        self.assertEqual(parsed["bars"][0]["volume"], 1000)

    def test_only_completed_weekly_candles_are_returned(self):
        bars = []
        first = datetime.date(2026, 11, 30)
        for offset in range(5):
            date = first + datetime.timedelta(days=offset)
            bars.append({"date": date.isoformat(), "open": 10, "high": 12, "low": 9,
                         "close": offset + 10, "volume": 100})
        calendar = {2026: {}}
        in_progress = market.completed_bars(
            bars, datetime.datetime(2026, 12, 2, 8, 0), "1wk", calendar
        )
        self.assertEqual(in_progress, [])
        completed = market.completed_bars(
            bars, datetime.datetime(2026, 12, 4, 10, 0), "1wk", calendar
        )
        self.assertEqual(len(completed), 1)
        self.assertEqual(completed[0]["close"], 14)


class Indicators(unittest.TestCase):
    def test_ema_rsi_macd_and_atr(self):
        self.assertEqual(market.ema([1, 2, 3], 2), [None, 1.5, 2.5])
        self.assertEqual(market.rsi([1, 2, 3], 2), [None, None, 100.0])
        line, signal, histogram = market.macd([float(i) for i in range(40)])
        self.assertIsNotNone(line[-1])
        self.assertIsNotNone(signal[-1])
        self.assertIsNotNone(histogram[-1])
        bars = [{"high": 11, "low": 9, "close": 10} for _ in range(15)]
        self.assertEqual(market.atr(bars, 14)[-1], 2.0)


if __name__ == "__main__":
    unittest.main()
