import datetime
import unittest

from _load import load

scan = load("trader-scanner", "scan")


class SwingScanner(unittest.TestCase):
    def setUp(self):
        self.day = datetime.date(2026, 1, 2)
        self.bars = []
        close = 100.0
        while len(self.bars) < 230:
            if self.day.weekday() < 5 and self.day.isoformat() not in scan.MARKET_HOLIDAYS.get(2026, {}):
                close += 0.5
                self.bars.append({
                    "date": self.day.isoformat(), "open": close - 0.2, "high": close + 0.4,
                    "low": close - 0.4, "close": close, "volume": 120000,
                })
            self.day += datetime.timedelta(days=1)

    def test_completed_candles_only(self):
        now = datetime.datetime(2026, 1, 7, 8, 0)
        bars = [
            {"date": "2026-01-05", "open": 10, "high": 12, "low": 9, "close": 11, "volume": 20},
            {"date": "2026-01-06", "open": 11, "high": 13, "low": 10, "close": 12, "volume": 30},
            {"date": "2026-01-07", "open": 12, "high": 14, "low": 11, "close": 13, "volume": 40},
        ]
        result = scan.completed_bars(bars, now, "1d", {2026: {}})
        self.assertEqual([bar["date"] for bar in result], ["2026-01-05", "2026-01-06"])

    def test_trend_continuation_has_explainable_levels(self):
        weekly = []
        for i in range(60):
            value = 100 + 5 * i
            weekly.append({"date": "2025-01-01", "open": value, "high": value + 1,
                           "low": value - 1, "close": value, "volume": 600000})
        tags, metrics = scan.find_setups(self.bars, weekly)
        self.assertIn("trend_continuation", tags)
        self.assertEqual(metrics["daily_trend"], "bullish")
        self.assertEqual(metrics["weekly_trend"], "bullish")
        levels = scan.planned_levels(tags, metrics)
        self.assertLess(levels["stop_loss"], metrics["close"])
        self.assertGreater(levels["target"], metrics["close"])
        self.assertEqual(levels["risk_reward"], 2.0)

    def test_scan_reports_nse_metadata_and_indicators(self):
        latest = self.bars[-1]["close"]
        history = {
            "bars": self.bars, "latest_price": latest + 0.1, "latest_at": "2026-12-01 15:20",
            "yahoo_symbol": "RELIANCE.NS", "company_name": "Reliance Industries Ltd.",
        }
        hits, counts, _ = scan.scan_daily(
            {"RELIANCE": history}, ["RELIANCE"], datetime.datetime(2026, 12, 2, 10, 0),
            min_volume=100000,
        )
        self.assertEqual(counts["fetched"], 1)
        self.assertEqual(len(hits), 1)
        hit = hits[0]
        self.assertEqual(hit["company_name"], "Reliance Industries Ltd.")
        self.assertEqual(hit["yahoo_symbol"], "RELIANCE.NS")
        self.assertIsNotNone(hit["daily_change_pct"])
        self.assertEqual(hit["daily_change_source"], "completed_candle")
        self.assertIsNotNone(hit["rsi"])
        self.assertIsNotNone(hit["relative_volume"])
        self.assertIn("weekly trend", hit["signal_explanation"])
        self.assertIsNotNone(hit["entry_zone_low"])
        self.assertIsNotNone(hit["stop_loss"])
        self.assertIsNotNone(hit["target"])
        self.assertEqual(hit["risk_reward"], 2.0)

    def test_daily_change_uses_fresh_quote_when_daily_candle_is_missing(self):
        bars = [
            {"date": "2026-12-01", "close": 2721.0},
            {"date": "2026-12-02", "close": 2706.0},
        ]
        history = {
            "latest_price": 2940.0,
            "latest_at": "2026-12-03 15:30:03",
        }
        now_utc = datetime.datetime(2026, 12, 3, 22, 47)

        change = scan._quote_change_pct(history, bars, now_utc)

        self.assertAlmostEqual(change, (2940.0 / 2706.0 - 1) * 100)

    def test_scan_uses_quote_change_without_changing_confirmed_close(self):
        latest_date = datetime.date.fromisoformat(self.bars[-1]["date"])
        quote_date = latest_date + datetime.timedelta(days=1)
        while not scan.trading_day(quote_date)[0]:
            quote_date += datetime.timedelta(days=1)
        quote_at = datetime.datetime.combine(quote_date, datetime.time(15, 30, 3))
        history = {
            "bars": self.bars,
            "latest_price": self.bars[-1]["close"] * 1.08,
            "latest_at": quote_at.isoformat(sep=" "),
        }
        now_utc = scan.ist_to_utc(quote_at + datetime.timedelta(minutes=1))

        hits, _, _ = scan.scan_daily(
            {"RELIANCE": history}, ["RELIANCE"], now_utc, min_volume=100000,
        )

        self.assertTrue(hits)
        hit = hits[0]
        self.assertAlmostEqual(hit["daily_change_pct"], 8.0)
        self.assertEqual(hit["daily_change_source"], "quote")
        self.assertEqual(hit["close_date"], self.bars[-1]["date"])
        self.assertEqual(hit["completed_candle_change_pct"], (
            self.bars[-1]["close"] / self.bars[-2]["close"] - 1
        ) * 100)

    def test_stale_daily_setups_are_not_published_as_current_hits(self):
        hits = [
            {"symbol": "OLD", "close_date": "2026-12-02"},
            {"symbol": "CURRENT", "close_date": "2026-12-03"},
        ]

        fresh = scan._fresh_daily_hits(hits, datetime.date(2026, 12, 3))

        self.assertEqual([hit["symbol"] for hit in fresh], ["CURRENT"])

    def test_scan_as_of_uses_latest_available_date_not_most_common_date(self):
        latest_date = datetime.date.fromisoformat(self.bars[-1]["date"])
        next_date = latest_date + datetime.timedelta(days=1)
        while not scan.trading_day(next_date)[0]:
            next_date += datetime.timedelta(days=1)
        newer_bars = self.bars + [{
            "date": next_date.isoformat(), "open": 215.0, "high": 216.0,
            "low": 214.0, "close": 215.5, "volume": 120000,
        }]
        histories = {
            "OLDER1": {"bars": self.bars},
            "OLDER2": {"bars": self.bars},
            "NEWER": {"bars": newer_bars},
        }
        now_utc = scan.ist_to_utc(datetime.datetime.combine(next_date, datetime.time(16, 0)))

        _, _, as_of = scan.scan_daily(
            histories, list(histories), now_utc, min_volume=100000,
        )

        self.assertEqual(as_of, next_date)

    def test_daily_change_ignores_quote_from_an_older_session(self):
        bars = [
            {"date": "2026-12-01", "close": 2721.0},
            {"date": "2026-12-02", "close": 2706.0},
        ]
        history = {
            "latest_price": 2940.0,
            "latest_at": "2026-12-02 15:30:03",
        }
        now_utc = datetime.datetime(2026, 12, 3, 22, 47)

        self.assertIsNone(scan._quote_change_pct(history, bars, now_utc))

    def test_invalid_or_short_data_does_not_create_signals(self):
        tags, _ = scan.find_setups(self.bars[:100], [])
        self.assertEqual(tags, [])


if __name__ == "__main__":
    unittest.main()
