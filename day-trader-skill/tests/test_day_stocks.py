import argparse
import datetime
import unittest
from unittest.mock import patch

from _load import load

day_stocks = load("trader-scanner", "day_stocks")


def series_from_bars(bars):
    timestamps = []
    for bar in bars:
        local = datetime.datetime.fromisoformat(bar["time"]).replace(tzinfo=day_stocks.IST)
        timestamps.append(int(local.timestamp()))
    return {
        "t": timestamps,
        "c": [bar["close"] for bar in bars],
        "h": [bar["high"] for bar in bars],
        "l": [bar["low"] for bar in bars],
        "v": [bar["volume"] for bar in bars],
    }


class DayStocksScanner(unittest.TestCase):
    def setUp(self):
        self.row = {
            "symbol": "RELIANCE",
            "company_name": "Reliance Industries Ltd.",
            "yahoo_symbol": "RELIANCE.NS",
        }

    def test_run_scans_last_completed_session_before_market_open(self):
        args = argparse.Namespace(
            universe="unused", symbols=None, limit=None, calendar="unused",
            pause=0, lookback=3,
        )
        bars = [
            {"time": "2026-12-03 09:15", "close": 100, "high": 101, "low": 99, "volume": 100},
            {"time": "2026-12-03 09:20", "close": 101, "high": 102, "low": 100, "volume": 120},
            {"time": "2026-12-03 09:25", "close": 102, "high": 103, "low": 101, "volume": 140},
            {"time": "2026-12-03 09:30", "close": 104, "high": 105, "low": 103, "volume": 200},
        ]
        series = series_from_bars(bars)
        before_open = datetime.datetime(2026, 12, 4, 5, 41, tzinfo=day_stocks.IST)
        with patch.object(day_stocks, "read_nifty500", return_value=[self.row]):
            with patch.object(day_stocks, "load_holidays", return_value={2026: {}}):
                with patch.object(
                    day_stocks,
                    "fetch_intraday",
                    side_effect=[({"RELIANCE": series}, {}), ({}, {})],
                ) as fetch:
                    with patch.object(day_stocks, "fetch_confirmations", return_value=({}, {})):
                        result = day_stocks.run(args, now=before_open)

        self.assertEqual(fetch.call_count, 2)
        self.assertEqual(result["market_status"], "Before NSE session")
        self.assertEqual(result["signal_session_date"], "2026-12-03")
        self.assertEqual(result["scanned"], 1)

    def test_only_completed_five_minute_breakout_is_reported(self):
        bars = [
            {"time": "2026-12-02 09:15", "close": 100, "high": 101, "low": 99, "volume": 100},
            {"time": "2026-12-02 09:20", "close": 101, "high": 102, "low": 100, "volume": 120},
            {"time": "2026-12-02 09:25", "close": 102, "high": 103, "low": 101, "volume": 140},
            {"time": "2026-12-02 09:30", "close": 104, "high": 105, "low": 103, "volume": 200},
        ]
        data = {"5m": {"RELIANCE": series_from_bars(bars)}, "15m": {}}
        before_close = datetime.datetime(2026, 12, 2, 9, 34, tzinfo=day_stocks.IST)
        hits, _ = day_stocks.scan_intraday(data, [self.row], before_close, {2026: {}})
        self.assertEqual(hits, [])

        after_close = datetime.datetime(2026, 12, 2, 9, 35, tzinfo=day_stocks.IST)
        hits, counts = day_stocks.scan_intraday(data, [self.row], after_close, {2026: {}})
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["timeframe"], "5m")
        self.assertEqual(hits[0]["breakout_level"], 103)
        self.assertEqual(hits[0]["latest_price"], 104)
        self.assertEqual(hits[0]["yahoo_symbol"], "RELIANCE.NS")
        self.assertEqual(counts["timeframes"]["5m"]["hits"], 1)

    def test_fifteen_minute_breakout_waits_for_bar_close(self):
        bars = [
            {"time": "2026-12-02 09:15", "close": 100, "high": 101, "low": 99, "volume": 100},
            {"time": "2026-12-02 09:30", "close": 101, "high": 102, "low": 100, "volume": 120},
            {"time": "2026-12-02 09:45", "close": 102, "high": 103, "low": 101, "volume": 140},
            {"time": "2026-12-02 10:00", "close": 104, "high": 105, "low": 103, "volume": 200},
        ]
        data = {"5m": {}, "15m": {"RELIANCE": series_from_bars(bars)}}
        before_close = datetime.datetime(2026, 12, 2, 10, 14, tzinfo=day_stocks.IST)
        hits, _ = day_stocks.scan_intraday(data, [self.row], before_close, {2026: {}})
        self.assertEqual(hits, [])

        after_close = datetime.datetime(2026, 12, 2, 10, 15, tzinfo=day_stocks.IST)
        hits, _ = day_stocks.scan_intraday(data, [self.row], after_close, {2026: {}})
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["timeframe"], "15m")

    def test_gapped_bars_do_not_confirm_breakout(self):
        bars = [
            {"time": "2026-12-02 09:15", "close": 100, "high": 101, "low": 99, "volume": 100},
            {"time": "2026-12-02 09:20", "close": 101, "high": 102, "low": 100, "volume": 120},
            {"time": "2026-12-02 09:30", "close": 104, "high": 105, "low": 103, "volume": 200},
            {"time": "2026-12-02 09:35", "close": 104, "high": 105, "low": 103, "volume": 200},
        ]
        result = day_stocks.breakout_for_latest(
            day_stocks.completed_session_bars(
                series_from_bars(bars), datetime.date(2026, 12, 2), "5m",
                datetime.datetime(2026, 12, 2, 9, 40, tzinfo=day_stocks.IST),
            ),
            "5m",
            lookback=2,
        )
        self.assertIsNone(result)

    def test_market_holiday_has_no_signals(self):
        bars = [
            {"time": "2026-12-02 09:15", "close": 100, "high": 101, "low": 99, "volume": 100},
            {"time": "2026-12-02 09:20", "close": 101, "high": 102, "low": 100, "volume": 120},
            {"time": "2026-12-02 09:25", "close": 102, "high": 103, "low": 101, "volume": 140},
            {"time": "2026-12-02 09:30", "close": 104, "high": 105, "low": 103, "volume": 200},
        ]
        data = {"5m": {"RELIANCE": series_from_bars(bars)}, "15m": {}}
        now = datetime.datetime(2026, 12, 2, 9, 35, tzinfo=day_stocks.IST)
        hits, counts = day_stocks.scan_intraday(
            data, [self.row], now, {2026: {"2026-12-02": "test holiday"}}
        )
        self.assertEqual(hits, [])
        self.assertFalse(counts["market_open_day"])

    def test_spark_requests_use_nse_yahoo_ticker_format(self):
        url = day_stocks.spark_url("query2.finance.yahoo.com", ["RELIANCE.NS"], "5m")
        self.assertIn("symbols=RELIANCE.NS", url)
        self.assertIn("interval=5m", url)
        chart = day_stocks.chart_url("query2.finance.yahoo.com", self.row, "15m")
        self.assertIn("/RELIANCE.NS?", chart)

    def test_spark_parser_maps_dot_ns_to_the_original_nse_symbol(self):
        response = {
            "symbol": "RELIANCE.NS",
            "response": [{
                "timestamp": [1796202900],
                "indicators": {"quote": [{"close": [1355.1]}]},
            }],
        }
        parsed = day_stocks.parse_spark(
            {"spark": {"result": [response]}},
            [self.row],
        )
        self.assertIn("RELIANCE", parsed)
        self.assertEqual(parsed["RELIANCE"]["c"], [1355.1])

    def test_symbol_selection_rejects_non_universe_tickers(self):
        with self.assertRaises(day_stocks.DayStocksError):
            day_stocks.select_rows([self.row], "AAPL")


if __name__ == "__main__":
    unittest.main()
