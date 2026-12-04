import datetime
import json
import os
import sys
import unittest
from unittest.mock import patch

from _load import ROOT, load

SCANNER_PATH = os.path.join(ROOT, "trader-scanner")
if SCANNER_PATH not in sys.path:
    sys.path.insert(0, SCANNER_PATH)
shorts = load("trader-scanner", "shorts")
long_stocks = load("trader-scanner", "LongStocks")


def intraday_bar(hour, minute, opening, high, low, close, volume=0,
                 day=datetime.date(2026, 12, 2)):
    start = datetime.datetime.combine(day, datetime.time(hour, minute))
    return {
        "start": start,
        "end": start + datetime.timedelta(minutes=5),
        "date": start.date(),
        "open": opening,
        "high": high,
        "low": low,
        "close": close,
        "volume": volume,
    }


def daily_bar(index, opening, high, low, close, volume=100):
    day = datetime.date(2026, 1, 1) + datetime.timedelta(days=index)
    return {
        "date": day.isoformat(),
        "open": opening,
        "high": high,
        "low": low,
        "close": close,
        "volume": volume,
    }


class ShortScanner(unittest.TestCase):
    def nse_fo_payload(self):
        stocks = [
            {"symbol": "SYM%03d" % index, "underlying": "Sample Company %03d" % index}
            for index in range(shorts.MIN_FO_STOCKS)
        ]
        stocks[0] = {"symbol": "RELIANCE", "underlying": "Reliance Industries Limited"}
        return json.dumps({
            "data": {
                "IndexList": [{"symbol": "NIFTY", "underlying": "Nifty 50"}],
                "UnderlyingList": stocks,
            }
        })

    def test_parse_nse_fo_universe_uses_stock_list_and_yahoo_ticker(self):
        rows = shorts.parse_nse_fo_universe(self.nse_fo_payload())
        by_symbol = {row["symbol"]: row for row in rows}
        self.assertEqual(len(rows), shorts.MIN_FO_STOCKS)
        self.assertEqual(
            by_symbol["RELIANCE"],
            {
                "symbol": "RELIANCE",
                "company_name": "Reliance Industries Limited",
                "yahoo_symbol": "RELIANCE.NS",
            },
        )
        self.assertNotIn("NIFTY", by_symbol)

    def test_parse_nse_fo_universe_rejects_incomplete_response(self):
        with self.assertRaises(shorts.ShortsError):
            shorts.parse_nse_fo_universe('{"data":{"UnderlyingList":[]}}')

    def test_parse_nse_fo_csv_skips_repeated_section_header(self):
        csv_text = (
            "UNDERLYING,SYMBOL,DEC-26\n"
            "Derivatives on Individual Securities,Symbol,\n"
            "Reliance Industries Limited,RELIANCE,250\n"
        )
        with patch.object(shorts, "MIN_FO_STOCKS", 1):
            rows = shorts.parse_nse_fo_universe(csv_text)

        self.assertEqual([row["symbol"] for row in rows], ["RELIANCE"])

    def test_run_reports_f_and_o_universe_and_not_nifty500(self):
        rows = [
            {"symbol": "RELIANCE", "company_name": "Reliance", "yahoo_symbol": "RELIANCE.NS"}
        ]
        with patch.object(shorts, "fetch_nse_fo_universe", return_value=rows):
            with patch.object(shorts, "load_holidays", return_value={2026: {}}):
                with patch.object(shorts, "fetch_swing_rows", return_value=({}, {})):
                    with patch.object(
                        shorts, "scan_swing",
                        return_value=([], {"scanned": 1, "failed": 0}, "2026-12-01"),
                    ):
                        result = shorts.run(
                            "swing",
                            now=datetime.datetime(2026, 12, 2, 17, 30, tzinfo=shorts.IST),
                        )
        self.assertEqual(result["universe_name"], "NSE F&O stock underlyings")
        self.assertEqual(result["fo_universe_size"], 1)
        self.assertNotIn("nifty500_size", result)

    def test_day_run_uses_last_completed_session_before_market_open(self):
        rows = [{
            "symbol": "RELIANCE",
            "company_name": "Reliance Industries Limited",
            "yahoo_symbol": "RELIANCE.NS",
        }]
        previous_session = datetime.date(2026, 12, 3)
        raw_bars = [
            intraday_bar(9, minute, 100 + index, 101 + index, 99 + index,
                         100 + index, 100, previous_session)
            for index, minute in enumerate((15, 20, 25, 30))
        ]
        before_open = datetime.datetime(2026, 12, 4, 5, 41, tzinfo=shorts.IST)
        with patch.object(shorts, "fetch_nse_fo_universe", return_value=rows):
            with patch.object(shorts, "load_holidays", return_value={2026: {}}):
                with patch.object(
                    shorts, "fetch_day_rows", return_value=({"RELIANCE": raw_bars}, {})
                ) as fetch:
                    result = shorts.run("day", now=before_open)

        fetch.assert_called_once()
        self.assertEqual(result["market_status"], "Before NSE session")
        self.assertEqual(result["signal_session_date"], "2026-12-03")
        self.assertEqual(result["scanned"], 1)
        self.assertEqual(result["failed"], 0)

    def test_long_day_scan_uses_last_completed_session_before_market_open(self):
        rows = [{
            "symbol": "RELIANCE",
            "company_name": "Reliance Industries Limited",
            "yahoo_symbol": "RELIANCE.NS",
        }]
        previous_session = datetime.date(2026, 12, 3)
        raw_bars = [
            intraday_bar(9, minute, 100 + index, 101 + index, 99 + index,
                         100 + index, 100, previous_session)
            for index, minute in enumerate((15, 20, 25, 30))
        ]
        before_open = datetime.datetime(2026, 12, 4, 5, 41, tzinfo=shorts.IST)

        _, counts, status = long_stocks.scan_intraday(
            {"RELIANCE": raw_bars}, rows, before_open, {2026: {}}
        )

        self.assertEqual(status, "Before NSE session")
        self.assertEqual(counts["signal_session_date"], "2026-12-03")
        self.assertEqual(counts["scanned"], 1)

    def test_completed_intraday_bars_excludes_open_bar(self):
        raw = []
        for minute in (15, 20):
            start = datetime.datetime(2026, 12, 2, 9, minute)
            raw.append({
                "start": start, "date": start.date(), "open": 100, "high": 101,
                "low": 99, "close": 100, "volume": 10,
            })
        bars = shorts.completed_intraday_bars(
            raw, datetime.date(2026, 12, 2), 5,
            datetime.datetime(2026, 12, 2, 9, 20, tzinfo=shorts.IST),
        )
        self.assertEqual(len(bars), 1)
        self.assertEqual(bars[0]["start"].minute, 15)

    def test_fifteen_minute_aggregation_requires_all_three_bars(self):
        bars = [
            intraday_bar(9, 15, 100, 102, 99, 101, 10),
            intraday_bar(9, 20, 101, 103, 100, 102, 20),
            intraday_bar(9, 25, 102, 104, 101, 103, 30),
        ]
        aggregated = shorts.aggregate_15m(bars)
        self.assertEqual(len(aggregated), 1)
        self.assertEqual(aggregated[0]["open"], 100)
        self.assertEqual(aggregated[0]["high"], 104)
        self.assertEqual(aggregated[0]["low"], 99)
        self.assertEqual(aggregated[0]["volume"], 60)
        self.assertEqual(shorts.aggregate_15m(bars[:2]), [])

    def test_intraday_support_breakdown_and_failed_breakout(self):
        support_bars = [
            intraday_bar(9, 15, 101, 102, 100, 101),
            intraday_bar(9, 20, 101, 103, 99, 102),
            intraday_bar(9, 25, 102, 102, 98, 101),
            intraday_bar(9, 30, 99, 100, 96, 97),
        ]
        setups, levels = shorts.intraday_setups(support_bars, 5)
        self.assertIn("support_breakdown", setups)
        self.assertEqual(levels["support_breakdown"], 98)

        failed_bars = [
            intraday_bar(9, 15, 100, 101, 98, 100),
            intraday_bar(9, 20, 100, 102, 99, 101),
            intraday_bar(9, 25, 101, 103, 100, 102),
            intraday_bar(9, 30, 102, 104, 101, 102.5),
        ]
        setups, levels = shorts.intraday_setups(failed_bars, 5)
        self.assertIn("failed_breakout", setups)
        self.assertEqual(levels["failed_breakout"], 103)

    def test_vwap_rejection_requires_touch_and_close_below_vwap(self):
        bars = [
            intraday_bar(9, 15, 101, 102, 99, 101, 100),
            intraday_bar(9, 20, 101, 102, 99, 101, 100),
            intraday_bar(9, 25, 101, 102, 99, 101, 100),
            intraday_bar(9, 30, 101, 102, 100, 100.2, 100),
        ]
        setups, levels = shorts.intraday_setups(bars, 5)
        self.assertIn("vwap_rejection", setups)
        self.assertNotIn("support_breakdown", setups)
        self.assertGreater(levels["vwap"], 100.2)

    def test_bear_flag_requires_a_selloff_pause_and_breakdown(self):
        bars = []
        for index, close in enumerate((100, 98, 96, 94, 92, 93, 94, 93, 91)):
            bars.append(intraday_bar(
                9 + (15 + index * 5) // 60,
                (15 + index * 5) % 60,
                close + 0.2,
                close + 1,
                close - 1,
                close,
            ))
        setups, _ = shorts.intraday_setups(bars, 5)
        self.assertIn("bear_flag", setups)

    def test_swing_support_breakdown_uses_prior_completed_support(self):
        bars = [daily_bar(index, 100, 101, 99, 100) for index in range(25)]
        bars[-1] = daily_bar(24, 98, 99, 97, 98)
        weekly = [daily_bar(index, 100, 101, 99, 100) for index in range(60)]
        setups, metrics, _ = shorts.swing_setups(bars, weekly)
        self.assertIn("support_breakdown", setups)
        self.assertEqual(metrics["support"], 99)

    def test_swing_failed_breakout_and_bear_flag(self):
        weekly = [daily_bar(index, 100, 101, 99, 100) for index in range(60)]
        breakout_bars = [daily_bar(index, 100, 101, 99, 100) for index in range(25)]
        breakout_bars[-1] = daily_bar(24, 100, 103, 99, 100.5)
        setups, _, _ = shorts.swing_setups(breakout_bars, weekly)
        self.assertIn("failed_breakout", setups)

        flag_bars = [daily_bar(index, 110, 111, 109, 110) for index in range(17)]
        for index, close in enumerate((100, 98, 96, 94, 92)):
            flag_bars.append(daily_bar(17 + index, close, close + 1, close - 1, close))
        for index, close in enumerate((93, 94, 93)):
            flag_bars.append(daily_bar(22 + index, close, close + 1, close - 1, close))
        flag_bars.append(daily_bar(25, 91, 92, 90, 91))
        setups, _, _ = shorts.swing_setups(flag_bars, weekly)
        self.assertIn("bear_flag", setups)

    def test_swing_scan_has_as_of_date_even_without_signals(self):
        bars = []
        day = datetime.date(2026, 10, 1)
        while day <= datetime.date(2026, 11, 30):
            if day.weekday() < 5:
                bars.append({
                    "date": day.isoformat(), "open": 100, "high": 101,
                    "low": 99, "close": 100, "volume": 100,
                })
            day += datetime.timedelta(days=1)
        row = {
            "symbol": "RELIANCE", "company_name": "Reliance",
            "yahoo_symbol": "RELIANCE.NS",
        }
        hits, counts, as_of = shorts.scan_swing(
            {"RELIANCE": {"bars": bars}},
            [row],
            datetime.datetime(2026, 12, 2, 17, 30),
            {2026: {}},
        )
        self.assertEqual(hits, [])
        self.assertGreater(counts["scanned"], 0)
        self.assertEqual(as_of, bars[-1]["date"])

    def test_symbol_selection_rejects_non_nse_tickers(self):
        rows = [{
            "symbol": "RELIANCE", "company_name": "Reliance",
            "yahoo_symbol": "RELIANCE.NS",
        }]
        with self.assertRaises(shorts.ShortsError):
            shorts.select_rows(rows, "AAPL")
        with self.assertRaises(shorts.ShortsError):
            shorts.select_rows(rows, "NIFTY")


if __name__ == "__main__":
    unittest.main()
