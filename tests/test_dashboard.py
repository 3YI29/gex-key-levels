from collections import Counter
from datetime import UTC, date, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase, main
from unittest.mock import patch

import pandas as pd

from gex.config import Settings, write_json
from gex.i18n import Translator
from gex.model import black_scholes_gamma
from gex.presentation import board_data, clipboard_report, scope_title
from gex.providers import DemoProvider, ProviderUnavailable, YahooProvider
from gex.sentiment import INDICATORS, parse_feed, read_cache


class DashboardTests(TestCase):
    def setUp(self):
        self.settings = Settings().values
        self.now = datetime(2026, 12, 9, 14, 14, tzinfo=UTC)

    def test_black_scholes_and_demo(self):
        self.assertAlmostEqual(black_scholes_gamma(100, 100, .2, 1, .05), .018762, places=6)
        self.assertIsNone(black_scholes_gamma(100, 100, .2, 0, .05))
        sample = DemoProvider().snapshot("SMH", self.now, "all")
        self.assertNotIn(self.now.date(), sample.expirations)
        self.assertEqual(Counter(c.expiry for c in sample.contracts), sample.expected)
        card = board_data(sample, self.settings["analysis"], True)
        t = Translator("zh-CN")
        self.assertIn("最近到期", scope_title(card["front"], t))
        self.assertIn("近端负 Gamma", clipboard_report(card, translate=t))
        self.assertNotIn("近端负 Gamma", clipboard_report(card, "long", t))

    def test_yahoo_gate_and_standardized_gamma(self):
        options = {**self.settings["yahoo"], "allow_network": False}
        with self.assertRaises(ProviderUnavailable):
            YahooProvider(options, self.settings["analysis"], lambda _ticker: self.fail("unexpected network call"))
        options["allow_network"] = True
        call = {"contractSymbol": "SPY261209C00599000", "strike": 599, "impliedVolatility": .25,
                "openInterest": 123, "contractSize": "REGULAR"}
        put = {**call, "contractSymbol": "SPY261209P00601000", "strike": 601, "openInterest": 42}
        raw = SimpleNamespace(
            underlying={"regularMarketPrice": 600.0, "regularMarketTime": self.now.timestamp(),
                        "preMarketPrice": 603, "preMarketTime": self.now.timestamp(), "currency": "USD"},
            calls=pd.DataFrame([call]), puts=pd.DataFrame([put]),
        )

        class Ticker:
            options = ("2026-12-09", "2026-12-11")

            def option_chain(self, expiry=None):
                return raw

        with patch("gex.providers.yahoo.sleep"):
            provider = YahooProvider(options, self.settings["analysis"], lambda _ticker: Ticker())
            chain = provider.snapshot("SPY", self.now, "all")
        self.assertEqual(chain.spot, 603)
        self.assertEqual(chain.expirations, chain.loaded)
        self.assertEqual(chain.expected[date(2026, 12, 9)], 2)
        self.assertEqual({row.side for row in chain.contracts}, {"C", "P"})
        self.assertTrue(all(row.gamma > 0 for row in chain.contracts))

    def test_cnn_payload_and_disk_cache(self):
        payload = {"fear_and_greed": {"score": 28.7, "rating": "fear", "previous_close": 31.4,
                                     "previous_1_week": 0, "previous_1_month": 40}}
        payload[INDICATORS[0]] = {"rating": "extreme_fear", "score": 18}
        current = parse_feed(payload, self.now)
        self.assertEqual(current.rating, "cnn.rating.fear")
        self.assertEqual(current.previous_week, 0)
        self.assertAlmostEqual(current.change, -2.7)
        self.assertEqual(len(current.indicators), 7)
        self.assertEqual(current.indicators[0][1], "cnn.rating.extreme_fear")
        with TemporaryDirectory() as directory:
            path = Path(directory) / "cnn.json"
            self.assertIsNone(read_cache(path))
            from dataclasses import asdict
            write_json(path, asdict(current))
            self.assertEqual(read_cache(path), current)
            path.write_text("corrupt", encoding="utf-8")
            self.assertIsNone(read_cache(path))


if __name__ == "__main__":
    main()
