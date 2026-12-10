from datetime import UTC, datetime, timedelta
from tempfile import TemporaryDirectory
from threading import Event
from unittest import TestCase
from unittest.mock import patch

from gex import index_futures as f
from gex.model import market_session
from gex.config import Settings
from gex.i18n import Translator, LOCALES
from gex.presentation import board_data, clipboard_report
from gex.providers import DemoProvider
from gex.providers import YahooProvider


class IndexFuturesTests(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.feed = f.IndexMarks(market_session, directory.name)
        self.now = datetime(2026, 12, 10, 9, 5, tzinfo=UTC)
        self.anchor = datetime(2026, 12, 9, 21, tzinfo=UTC)
        self.key = "SPX", self.anchor

    def test_ratio_removes_basis(self):
        self.assertEqual(f.implied_price(6000, 6120, 6120), 6000)
        self.assertAlmostEqual(f.implied_price(6000, 6120, 6181.2), 6060)
        for invalid in (0, float("nan"), -1):
            with self.assertRaises(ValueError):
                f.implied_price(6000, invalid, 6100)

    def test_cash_boundaries_in_summer_and_winter(self):
        for date, utc_open, utc_close in (("2026-07-07", 13, 20), ("2026-12-10", 14, 21)):
            day = datetime.fromisoformat(date).replace(tzinfo=UTC)
            opened = day.replace(hour=utc_open, minute=30)
            closed = day.replace(hour=utc_close)
            self.assertIsNotNone(f.anchor_for(opened - timedelta(seconds=1), market_session))
            self.assertIsNone(f.anchor_for(opened, market_session))
            self.assertIsNone(f.anchor_for(closed - timedelta(seconds=1), market_session))
            self.assertEqual(f.anchor_for(closed, market_session), closed)

    def test_holiday_half_day_and_weekend(self):
        early = datetime(2026, 11, 27, 18, tzinfo=UTC)
        self.assertEqual(f.anchor_for(early, market_session), early)
        self.assertEqual(f.anchor_for(early + timedelta(days=1), market_session), early)
        self.assertIsNotNone(f.anchor_for(datetime(2026, 12, 25, 16, tzinfo=UTC), market_session))

    def test_yahoo_uses_matching_close_bar_and_latest_trade_timestamp(self):
        start = int(self.anchor.timestamp())
        chart = {"timestamp": [start-300, start],
                 "indicators": {"quote": [{"close": [6120, 6150]}]},
                 "meta": {"shortName": "E-Mini S&P 500 Dec 26", "regularMarketPrice": 6181.2, "regularMarketTime": self.now.timestamp()}}
        f.yahoo_anchor.cache_clear()
        self.addCleanup(f.yahoo_anchor.cache_clear)
        with patch.object(f, "chart", return_value=chart) as fetch:
            self.assertEqual(f.yahoo_future("ES=F", self.anchor), (6120, 6181.2, self.now))
            self.assertEqual(fetch.call_args.args, ("ESZ26.CME", "5m", "5d"))
            with self.assertRaises(ValueError):
                f.yahoo_future("ES=F", self.anchor - timedelta(days=1))

    def test_futures_timeout_returns_verified_close_even_after_restart(self):
        with (patch.object(f, "cash_close", return_value=6000) as cash,
              patch.object(f, "yahoo_future", side_effect=TimeoutError)):
            self.feed._refresh(self.key, self.now)
            second = f.IndexMarks(market_session, self.feed.directory)
            second._refresh(self.key, self.now)
            cash.assert_called_once()
            self.assertEqual(second.lookup("SPX", self.now), f.Mark(6000, self.anchor, 6000, "close"))

    def test_accepts_yahoo_and_rejects_stale_trades(self):
        with (patch.object(f, "cash_close", return_value=6000),
              patch.object(f, "yahoo_future", return_value=(6120, 6181.2, self.now))):
            self.feed._refresh(self.key, self.now)
            self.assertEqual(self.feed.lookup("SPX", self.now).source, "yahoo")
            self.assertEqual(self.feed.lookup("SPX", self.now + timedelta(hours=1)).source, "close")

    def test_slow_index_never_blocks_other_symbols_or_regular_session(self):
        entered, release, finished = Event(), Event(), Event()
        def slow(key, now):
            entered.set()
            release.wait(3)
            finished.set()
        with patch.object(self.feed, "_refresh", side_effect=slow):
            try:
                self.assertIsNone(self.feed.lookup("SPX", self.now))
                self.assertTrue(entered.wait(1))
                for ticker in ("SPY", "QQQ", "SMH", "MU", "NVDA"):
                    self.assertIsNone(self.feed.lookup(ticker, self.now))
                self.assertIsNone(self.feed.lookup("SPX", self.now.replace(hour=16)))
                self.assertFalse(finished.is_set())
            finally:
                release.set()
                self.assertTrue(finished.wait(1))

    def test_estimate_reaches_broadcast_in_all_languages(self):
        settings = Settings().values
        provider = YahooProvider(settings["yahoo"], settings["analysis"], ticker_factory=object)
        with patch.object(provider.marks, "lookup", return_value=f.Mark(6050, self.now, 6000, "yahoo")):
            price, stamp, label, change = provider._index_quote("SPX", self.now)
        sample = DemoProvider().snapshot("SPX", self.now)
        sample.spot, sample.quote_at, sample.quote_label, sample.change_pct = price, stamp, label, change
        card = board_data(sample, Settings().values["analysis"])
        self.assertAlmostEqual(card["change_pct"], 100/120)
        for language in LOCALES:
            report = clipboard_report(card, translate=Translator(language))
            self.assertIn("ES=F", report)
            self.assertIn("6,050.00", report)
