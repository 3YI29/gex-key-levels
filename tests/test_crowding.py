from datetime import UTC, date, datetime, timedelta
import json
from pathlib import Path
from queue import Empty
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic
import tkinter as tk
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

import requests

from gex import crowding as c
from gex.config import Settings
from gex.crowding_view import trend_image
from gex.i18n import LOCALES, Translator
from gex.model import ChainSnapshot, OptionContract
from gex.presentation import board_data, clipboard_report
from gex.providers import DemoProvider, YahooProvider
from gex.theme import DARK, LIGHT
from gex.ui import Viewer


class CrowdingDataTests(TestCase):
    def test_index_mapping(self):
        self.assertEqual(c.source_keys("SPX"), {"volume": "SPY", "interest": "SPY", "yahoo": "SPY", "cot": "ES"})
        self.assertEqual(c.source_keys("NDX"), {"volume": "QQQ", "interest": "QQQ", "yahoo": "QQQ", "cot": "NQ"})
        self.assertEqual(c.source_keys("QQQ")["cot"], "NQ")
        self.assertNotIn("cot", c.source_keys("NVDA"))
        self.assertEqual(c.source_keys(None), {})

    def test_finra_volume_weighted_by_venue_and_30_session_window(self):
        rows = []
        for offset in range(36):
            day = (date(2026, 9, 1) + timedelta(days=offset)).isoformat()
            for venue, short, total in (("NQTRF", 60, 100), ("NYTRF", 10.25, 25.5), ("ORF", 1, 1000)):
                rows.append({"tradeReportDate": day, "securitiesInformationProcessorSymbolIdentifier": "SPY",
                             "reportingFacilityCode": venue, "shortParQuantity": short, "totalParQuantity": total,
                             "shortExemptParQuantity": 5})
        with patch("gex.crowding.requests.post", return_value=Mock(json=lambda: rows[::-1])) as post:
            result = c.fetch_short_volume("SPY")
        self.assertEqual(len(result["history"]), 30)
        self.assertEqual(result["date"], "2026-10-06")
        self.assertAlmostEqual(result["average"], 70.25 / 125.5 * 100)
        self.assertEqual(result["percentile"], 50)
        self.assertEqual(post.call_args.kwargs["timeout"], 8)
        self.assertEqual(post.call_args.kwargs["json"]["compareFilters"][0]["fieldValue"], "SPY")
        self.assertNotIn("Authorization", post.call_args.kwargs["headers"])
        with self.assertRaises(ValueError):
            c.parse_short_volume(rows, "QQQ")

    def test_finra_short_interest_settlement_and_revision(self):
        rows = [
            {"symbolCode": "SPY", "settlementDate": "2026-11-30", "currentShortPositionQuantity": 121},
            {"symbolCode": "QQQ", "settlementDate": "2026-12-15", "currentShortPositionQuantity": 999},
            {"symbolCode": "SPY", "settlementDate": "2026-11-13", "currentShortPositionQuantity": 80},
            {"symbolCode": "SPY", "settlementDate": "2026-11-30", "currentShortPositionQuantity": 128, "revisionFlag": "Y"},
        ]
        with patch("gex.crowding.requests.post", return_value=Mock(json=lambda: rows)):
            self.assertEqual(c.fetch_short_interest("SPY"), {"date": "2026-11-30", "shares": 128})

    def test_yahoo_quote_summary_accepts_numeric_or_raw_fields(self):
        def payload(fields):
            return {"quoteSummary": {"result": [{"defaultKeyStatistics": fields}]}}
        stamp = datetime(2026, 11, 30, tzinfo=UTC).timestamp()
        value = payload({"shortPercentOfFloat": {"raw": 0.125}, "shortRatio": 2.3,
                         "dateShortInterest": {"raw": stamp}})
        with patch("gex.crowding.yahoo_transport") as transport:
            get = transport.return_value.get_raw_json
            get.return_value = value
            self.assertEqual(c.fetch_yahoo("BRK.B"), {"date": "2026-11-30", "float_pct": 12.5, "days": 2.3})
            self.assertEqual(get.call_args.kwargs["params"]["modules"], "defaultKeyStatistics")
            self.assertEqual(get.call_args.kwargs["timeout"], 8)
            self.assertTrue(get.call_args.args[0].endswith("/BRK-B"))
        self.assertIsNone(c.parse_yahoo_statistics(payload({"shortRatio": 0}))["float_pct"])
        with self.assertRaises(ValueError):
            c.parse_yahoo_statistics(payload({}))

    def test_cot_only_uses_exact_futures_and_previous_52_weeks(self):
        def row(week, code):
            return {"cftc_contract_market_code": code,
                    "report_date_as_yyyy_mm_dd": (date(2025, 11, 25) + timedelta(weeks=week)).isoformat() + "T00:00:00",
                    "lev_money_positions_long": str(100 + week), "lev_money_positions_short": "150",
                    "asset_mgr_positions_long": 1000, "asset_mgr_positions_short": 700 + week}
        rows = [row(week, "209742") for week in range(53)] + [row(53, "20974+")]
        with patch("gex.crowding.requests.get", return_value=Mock(json=lambda: rows)) as get:
            result = c.fetch_cot("NQ")
        self.assertIn("209742", get.call_args.args[0])
        self.assertEqual(result["weeks"], 52)
        self.assertEqual(result["leveraged"], {"net": 2, "percentile": 100, "short_percentile": 0})
        self.assertEqual(result["manager"], {"net": 248, "percentile": 0, "short_percentile": 100})
        self.assertIsNone(c.parse_cot(rows[1:], "NQ")["leveraged"]["percentile"])
        self.assertEqual(c.percentile(2, [1, 2, 2, 3]), 50)
        self.assertIsNone(c.percentile(2, []))

    def test_cache_ttl_expiry_and_timeout_keep_dated_data(self):
        with TemporaryDirectory() as temporary:
            path = Path(temporary) / "reading.json"
            first = {"date": "2026-11-30", "shares": 100}
            stale = Mock()
            fetch = Mock(side_effect=[first, requests.Timeout(), {"date": "2026-12-15", "shares": 200}])
            ttl = c.TTLS["interest"]
            self.assertEqual(c.cached_fetch(path, ttl, fetch, now=lambda: 100), c.Reading(first))
            self.assertEqual(c.cached_fetch(path, ttl, fetch, now=lambda: ttl + 99), c.Reading(first))
            fallback = c.cached_fetch(path, ttl, fetch, now=lambda: ttl + 100, on_stale=stale)
            self.assertEqual(fallback, c.Reading(first, stale=True))
            stale.assert_called_once_with(fallback)
            self.assertEqual(json.loads(path.read_text())["data"], first)
            refreshed = c.cached_fetch(path, ttl, fetch, now=lambda: ttl + 101)
            self.assertFalse(refreshed.stale)
            self.assertEqual(refreshed.data["shares"], 200)
            path.write_text("{broken", encoding="utf-8")
            self.assertEqual(c.cached_fetch(path, ttl, Mock(side_effect=requests.Timeout())), c.Reading())

    def test_slow_finra_does_not_hold_other_sources_or_request(self):
        started, unblock = Event(), Event()
        def slow(_):
            started.set()
            unblock.wait(4)
            raise requests.Timeout()
        with TemporaryDirectory() as temporary:
            feed = c.CrowdingFeed(Path(temporary), {"volume": slow, "cot": lambda key: {"market": key}})
            try:
                feed.request("SPX")
                self.assertTrue(started.wait(2))
                self.assertEqual(feed.messages.get(timeout=2), ("cot", "ES", c.Reading({"market": "ES"})))
                with self.assertRaises(Empty):
                    feed.messages.get_nowait()
            finally:
                feed.close()
                unblock.set()

    def test_option_ratios_use_all_loaded_data_without_gamma(self):
        capture = datetime(2026, 12, 10, 16, tzinfo=UTC)
        front, back = capture.date(), date(2026, 12, 11)
        ticker = ChainSnapshot("TSLA", "yahoo", 200, None, capture, "quote.last", (front, back), (front, back))
        for day, side, oi, vol in ((front, "C", 100, 8), (front, "P", 150, 2),
                                   (back, "C", 200, 12), (back, "P", 30, 18)):
            ticker.add_activity(day, side, oi, vol)
        model = board_data(ticker, Settings().values["analysis"], full=True)
        self.assertEqual(model["front"]["put_call"], {"oi": 1.5, "volume": .25})
        self.assertEqual(model["all"]["put_call"], {"oi": .6, "volume": 1})
        self.assertEqual(model["front"]["title_key"], "chart.0dte")
        self.assertFalse(model["front"]["levels"])
        ticker.activity.clear()
        ticker.add_activity(front, "C", 0, float("nan"))
        ticker.add_activity(front, "P", 2, 0)
        self.assertEqual(board_data(ticker, Settings().values["analysis"])["front"]["put_call"],
                         {"oi": None, "volume": None})

    def test_yahoo_all_expiries_populate_activity_and_survive_near_refresh(self):
        settings = Settings().values
        now = datetime(2026, 12, 10, 16, tzinfo=UTC)
        front, back = now.date(), now.date() + timedelta(days=1)

        def table(open_interest, volume):
            return Mock(to_dict=Mock(return_value=[
                {"strike": 100, "gamma": 0.02, "openInterest": open_interest, "volume": volume}
            ]))

        front_chain = SimpleNamespace(calls=table(100, 8), puts=table(150, 2))
        back_chain = SimpleNamespace(calls=table(200, 12), puts=table(30, 18))
        handle = SimpleNamespace(option_chain=lambda _: back_chain)
        provider = YahooProvider(settings["yahoo"], settings["analysis"], ticker_factory=Mock())
        with patch.object(provider, "_first_chain", side_effect=lambda *_: (handle, (front, back), {front: front_chain})), \
             patch.object(provider, "_quote", return_value=(100, now, "quote.yahoo")), \
             patch.object(provider, "_request", side_effect=lambda function, *args: function(*args)):
            full = provider.snapshot("NVDA", now, "all")
            near = provider.snapshot("NVDA", now, "near")
        self.assertEqual(full.activity[back, "P"], (30, 18))
        self.assertNotIn((back, "P"), near.activity)
        card = board_data(full, settings["analysis"], full=True)
        self.assertEqual(card["all"]["put_call"], {"oi": .6, "volume": 1})
        self.assertEqual(board_data(near, settings["analysis"], previous=card)["all"]["put_call"],
                         {"oi": .6, "volume": 1})

    def test_generic_provider_open_interest_falls_back_without_double_counting(self):
        now = datetime(2026, 12, 10, 16, tzinfo=UTC)
        front, back = now.date(), now.date() + timedelta(days=1)
        ticker = ChainSnapshot("NVDA", "custom", 100, None, now, "quote.yahoo",
                               (front, back), (front, back), [
                                   OptionContract(front, 100, "C", .02, 100),
                                   OptionContract(front, 100, "P", .02, 150),
                                   OptionContract(back, 100, "C", .02, 200),
                                   OptionContract(back, 100, "P", .02, 30),
                               ])
        ticker.add_activity(front, "C", 100, None)
        ticker.add_activity(front, "P", 150, None)
        card = board_data(ticker, Settings().values["analysis"], full=True)
        self.assertEqual(card["front"]["put_call"], {"oi": 1.5, "volume": None})
        self.assertEqual(card["all"]["put_call"], {"oi": .6, "volume": None})


class CrowdingPresentationTests(TestCase):
    def test_crowding_copy_is_optional_in_every_language(self):
        snapshot = DemoProvider().snapshot("SPX", datetime.now(UTC), "all")
        card = board_data(snapshot, Settings().values["analysis"], full=True)
        info = {"volume": {"average": 50, "date": "2026-11-30"}, "equity": "SPY",
                "cot": {"date": "2026-12-01", "leveraged": {"percentile": 84}}, "future": "ES"}
        for locale in LOCALES:
            t = Translator(locale)
            normal = clipboard_report(card, translate=t)
            with_positioning = clipboard_report(card, translate=t, crowding=info)
            self.assertTrue(with_positioning.startswith(normal + "\n"))
            self.assertIn("FINRA SPY", with_positioning)
            self.assertIn("CFTC ES", with_positioning)

    def test_themed_trend_and_viewer_startup(self):
        history = [["2026-12-08", 47.5], ["2026-12-09", 58], ["2026-12-10", 45.3]]
        self.assertNotEqual(trend_image(history, LIGHT).getpixel((0, 0)),
                            trend_image(history, DARK).getpixel((0, 0)))
        try:
            window = tk.Tk()
        except tk.TclError as error:
            self.skipTest(str(error))
        window.geometry("+12000+12000")
        with TemporaryDirectory() as temporary:
            settings = Settings(Path(temporary) / "config.json")
            settings.values.update(language="zh-CN", watchlist=["SPX", "NVDA"], selected_symbol="SPX")
            viewer = Viewer(window, settings, provider="demo", disable_cnn=True)
            try:
                deadline = monotonic() + 4
                while "SPX" not in viewer.cards and monotonic() < deadline:
                    window.update()
                self.assertIn("SPX", viewer.cards)
                self.assertEqual(viewer.crowding.target, None)
                self.assertFalse(viewer.crowding.feed.threads)
                self.assertIn("SPY", viewer.crowding.button.cget("text"))
                viewer.crowding.open()
                self.assertTrue(viewer.crowding.popup.winfo_exists())
                viewer.toggle_theme()
                self.assertEqual(viewer.crowding.popup.cget("bg"), DARK.panel)
                self.assertEqual(viewer.crowding.values[3].cget("text"), "N/A")
                legacy = board_data(DemoProvider().snapshot("NVDA", datetime.now(UTC), "all"),
                                    settings.values["analysis"], full=True)
                legacy["all"].pop("put_call")
                viewer.cards["NVDA"] = legacy
                with patch.object(viewer, "request") as request:
                    viewer.select("NVDA")
                    request.assert_called_once_with(("NVDA",))
                self.assertIn("待汇总", viewer.crowding.values[2].cget("text"))
                self.assertEqual(viewer.crowding.values[3].cget("text"), "不适用（仅指数 ES/NQ）")
            finally:
                viewer.close()
