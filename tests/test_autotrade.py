from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
import json

import numpy as np

from gex import autotrade as at
from gex.autotrade import AutoTrader, Position, choose_contract, closed_bars, locked_gain, pick, tick
from gex.config import Settings
from gex.ensemble import Bars, crosses, index, rsi, wma
from gex.model import NY

NOW = datetime(2026, 12, 14, 15, 0, tzinfo=UTC)  # Monday 10:00 New York
EXPIRY = date(2026, 12, 14)


def minute_rows(prices, start=datetime(2026, 12, 14, 8, 0, tzinfo=NY)):
    return [(start + timedelta(minutes=i), p, p + .2, p - .2, p + .05, 1000.0) for i, p in enumerate(prices)]


class FakeProvider:
    def __init__(self, rows=None, quotes=None, statuses=("FILLED",), stop_status=200):
        self.rows = rows or []
        self.quotes = quotes or []
        self.calls = []
        self.statuses = list(statuses)
        self.stop_status = stop_status
        self.orders = {}

    def minute_bars(self, ticker):
        return self.rows

    def option_quotes(self, ticker, expiry):
        return self.quotes

    def option_minute_bars(self, contract):
        return minute_rows([.9, 1.0], start=datetime(2026, 12, 14, 9, 30, tzinfo=NY))

    def _listed(self, ticker, now):
        return (EXPIRY, date(2026, 12, 16))

    def trading_call(self, method, path, body=None):
        self.calls.append((method, path, body))
        if method == "POST":
            if body["orderType"] == "STOP":
                if self.stop_status != 200:
                    return self.stop_status, {"message": "not supported"}
                self.orders[body["orderId"]] = "NEW"
            return 200, {"orderId": body["orderId"]}
        order_id = path.rsplit("/", 1)[-1]
        if method == "DELETE" and order_id in self.orders:
            self.orders[order_id] = "CANCELLED"
            return 200, ""
        if method == "GET" and order_id in self.orders:
            return 200, {"status": self.orders[order_id], "filledQuantity": "0", "averagePrice": "0.70"}
        if method == "GET":
            status = self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]
            filled = "1" if status == "FILLED" else "0"
            return 200, {"status": status, "filledQuantity": filled, "averagePrice": "0.95"}
        return 200, ""


def quote(symbol, side, strike, bid, ask):
    return {"symbol": symbol, "side": side, "strike": strike, "expiry": EXPIRY, "bid": bid, "ask": ask}


QUOTES = [quote("MU261214C00800000", "C", 800, 1.9, 2.0), quote("MU261214C00820000", "C", 820, .9, .95),
          quote("MU261214C00830000", "C", 830, .5, .55), quote("MU261214P00700000", "P", 700, .8, .85)]


class Helpers(TestCase):
    def test_contract_is_the_dearest_under_the_cap(self):
        self.assertEqual(choose_contract(QUOTES, "up", 1.0, 760)["symbol"], "MU261214C00820000")
        self.assertEqual(choose_contract(QUOTES, "down", 1.0, 760)["symbol"], "MU261214P00700000")
        self.assertIsNone(choose_contract(QUOTES, "up", .4, 760))
        no_bid = [quote("X", "C", 1, 0, .5)]
        self.assertIsNone(choose_contract(no_bid, "up", 1, 1))

    def test_forming_bar_is_dropped(self):
        rows = minute_rows([1, 2, 3], start=datetime(2026, 12, 14, 9, 58, tzinfo=NY))
        self.assertEqual(len(closed_bars(rows, NOW)), 2)  # the 10:00 bar is still forming

    def test_pick_takes_the_strongest_qualifying_symbol(self):
        alerts = Settings().values["alerts"]
        pictures = {"MU": ("up", .7), "AVGO": ("up", .9), "NVDA": ("down", -.6), "AMD": ("mixed", .95)}
        cards = {symbol: {"all": True} for symbol in pictures}
        fake = lambda card, options: type("P", (), {"bias": pictures[next(k for k, v in cards.items() if v is card)][0],
                                                  "lean": pictures[next(k for k, v in cards.items() if v is card)][1]})
        with patch.object(at, "read_picture", fake):
            self.assertEqual(pick(cards, alerts, .5)[:2], ("AVGO", "up"))
            self.assertEqual(pick(cards, alerts, .95), None)
            del cards["AVGO"], cards["MU"]
            self.assertEqual(pick(cards, alerts, .5)[:2], ("NVDA", "down"))


class EnsembleTests(TestCase):
    def test_primitives(self):
        x = np.arange(1.0, 11.0)
        self.assertAlmostEqual(wma(x, 3)[-1], (8 + 9 * 2 + 10 * 3) / 6)
        self.assertEqual(rsi(x, 5)[-1], 100.0)

    def test_index_tracks_trend_and_crosses(self):
        prices = [100 + 3 * np.sin(i / 12) + i * .01 for i in range(400)]
        idx = index(Bars.from_rows(minute_rows(prices)))
        self.assertEqual(len(idx.line), 400)
        self.assertFalse(np.isnan(idx.line[-50:]).any())
        self.assertTrue(np.nanmax(np.abs(idx.scaled)) <= 100.0001)
        rising = [i for i in range(300, 399) if prices[i + 1] > prices[i] and prices[i] > prices[i - 5]]
        self.assertGreater(np.mean(idx.norm[rising]), 0)
        up, down = crosses(idx, blackout=None)
        self.assertTrue(up and down)
        for i in up:
            self.assertGreater(idx.line[i], idx.signal[i])
            self.assertLessEqual(idx.line[i - 1], idx.signal[i - 1])


class StopMath(TestCase):
    OPTIONS = {"stop_loss_pct": 15, "stop_ladder": [[10, 0], [15, 5], [20, 10]], "trail_step": 5}

    def test_ladder_and_trail(self):
        cases = {0: -15, 9.9: -15, 10: 0, 14: 0, 15: 5, 19: 5, 20: 10, 24.9: 10, 25: 15, 37: 25}
        for gain, locked in cases.items():
            self.assertEqual(locked_gain(gain, self.OPTIONS), locked, gain)

    def test_tick(self):
        self.assertAlmostEqual(tick(.8 * .85), .65)
        self.assertAlmostEqual(tick(.80), .80)
        self.assertAlmostEqual(tick(3.37), 3.30)


class TraderTests(TestCase):
    def trader(self, folder, provider, **changes):
        options = Settings().values["autotrade"] | changes
        return AutoTrader(options, Settings().values["alerts"], provider, Path(folder), now=lambda: NOW,
                          wait=lambda seconds: None)

    def drain(self, trader):
        events = []
        while not trader.messages.empty():
            events.append(trader.messages.get())
        return events

    def enter(self, trader, cards=None):
        with patch.object(at, "pick", return_value=("MU", "up", .8)), \
                patch.object(at, "trigger", return_value=(True, None)):
            trader.step(cards or {"MU": {"spot": 760}})

    def test_dry_run_entry_sends_nothing_and_sets_a_stop(self):
        with TemporaryDirectory() as folder:
            provider = FakeProvider(minute_rows([700] * 130), QUOTES)
            trader = self.trader(folder, provider)
            self.enter(trader)
            events = self.drain(trader)
            self.assertEqual([e.kind for e in events], ["dry_buy", "dry_stop"])
            self.assertEqual(events[0].detail["contract"], "MU261214C00820000")
            self.assertAlmostEqual(events[1].detail["stop"], .80)  # 0.95 x 0.85 = 0.8075 -> 0.80
            self.assertEqual(provider.calls, [])
            saved = json.loads((Path(folder) / at.STATE).read_text())
            self.assertEqual(len(saved["positions"]), 1)
            self.assertFalse(saved["positions"][0]["live"])

    def test_live_entry_places_limit_then_stop(self):
        with TemporaryDirectory() as folder:
            provider = FakeProvider(minute_rows([700] * 130), QUOTES, statuses=("NEW", "FILLED"))
            trader = self.trader(folder, provider, live=True, quantity=2)
            self.enter(trader)
            posts = [body for method, path, body in provider.calls if method == "POST"]
            self.assertEqual({k: posts[0][k] for k in ("orderSide", "orderType", "quantity", "limitPrice", "openCloseIndicator")},
                             {"orderSide": "BUY", "orderType": "LIMIT", "quantity": "2", "limitPrice": "0.95",
                              "openCloseIndicator": "OPEN"})
            self.assertEqual({k: posts[1][k] for k in ("orderSide", "orderType", "quantity", "stopPrice", "openCloseIndicator")},
                             {"orderSide": "SELL", "orderType": "STOP", "quantity": "1", "stopPrice": "0.80",
                              "openCloseIndicator": "CLOSE"} | {"quantity": "1"})
            position = trader.state["positions"][0]
            self.assertEqual((position.entry, position.stop_order), (.95, posts[1]["orderId"]))
            self.assertEqual([e.kind for e in self.drain(trader)], ["buy", "stop"])

    def test_unfilled_buy_is_retried_then_given_up(self):
        with TemporaryDirectory() as folder:
            quotes = [dict(q) for q in QUOTES]
            provider = FakeProvider(minute_rows([700] * 130), quotes, statuses=("NEW",))
            trader = self.trader(folder, provider, live=True, fill_seconds=3)
            prices = iter([.95, 1.05, 1.05])  # the 820 call's ask before each attempt

            def quotes_now(ticker, expiry):
                quotes[1]["ask"] = next(prices)
                return quotes
            provider.option_quotes = quotes_now
            clock = iter(range(0, 1000, 2))
            with patch.object(at, "monotonic", side_effect=lambda: next(clock)):
                self.enter(trader)
            buys = [body for method, path, body in provider.calls if method == "POST"]
            self.assertEqual([(b["instrument"]["symbol"], b["limitPrice"]) for b in buys],
                             [("MU261214C00820000", "0.95"), ("MU261214C00830000", "0.55"), ("MU261214C00830000", "0.55")])
            self.assertEqual(sum(1 for method, *_ in provider.calls if method == "DELETE"), 3)
            self.assertEqual(trader.state["positions"], [])
            self.assertEqual(trader.state["trades"], 0)
            self.assertIn("after 3 tries", self.drain(trader)[-1].detail["reason"])

    def test_second_try_fills(self):
        with TemporaryDirectory() as folder:
            provider = FakeProvider(minute_rows([700] * 130), QUOTES, statuses=("NEW", "CANCELLED", "FILLED"))
            trader = self.trader(folder, provider, live=True, fill_seconds=3)
            clock = iter(range(0, 1000, 2))
            with patch.object(at, "monotonic", side_effect=lambda: next(clock)):
                self.enter(trader)
            self.assertEqual(len(trader.state["positions"]), 1)

    def test_entry_window_and_paused(self):
        with TemporaryDirectory() as folder:
            trader = self.trader(folder, FakeProvider(minute_rows([700] * 130), QUOTES))
            for hour, minute in ((14, 39), (17, 0)):  # 9:39 and 12:00 New York
                trader.now = lambda: datetime(2026, 12, 14, hour, minute, tzinfo=UTC)
                with patch.object(at, "pick") as chosen:
                    trader.step({})
                    chosen.assert_not_called()
            trader.now = lambda: NOW
            trader.paused = True
            with patch.object(at, "pick") as chosen:
                trader.step({})
                chosen.assert_not_called()

    def test_no_daily_cap_but_one_position_per_symbol(self):
        with TemporaryDirectory() as folder:
            trader = self.trader(folder, FakeProvider(minute_rows([700] * 130), QUOTES))
            trader.state.update(day="2026-12-14", trades=9)
            trader.state["positions"].append(Position("MU", "MU261214C00820000", "up", 1, .95, NOW.isoformat(), False, stop=.8, locked=-15, peak=.95))
            with patch.object(at, "read_picture") as read:
                read.return_value = type("P", (), {"bias": "up", "lean": .9})
                self.assertIsNone(pick({"MU": {"all": True}}, {}, .5, exclude={"MU"}))
            self.enter(trader)  # pick is patched, so the entry goes through
            self.assertEqual(len(trader.state["positions"]), 2)

    def test_stop_moves_up_the_ladder_and_hits(self):
        with TemporaryDirectory() as folder:
            quotes = [dict(q) for q in QUOTES]
            provider = FakeProvider(minute_rows([700] * 130), quotes)
            trader = self.trader(folder, provider)
            trader.state.update(day="2026-12-14")
            position = Position("MU", "MU261214C00820000", "up", 1, 1.00, NOW.isoformat(), False, stop=.85, locked=-15, peak=1.0)
            trader.state["positions"].append(position)
            later = lambda: datetime(2026, 12, 14, 17, 30, tzinfo=UTC)  # 12:30: no new entries
            trader.now = later
            for bid, stop in ((1.05, .85), (1.10, 1.00), (1.16, 1.05), (1.21, 1.10), (1.26, 1.15), (1.18, 1.15)):
                quotes[1]["bid"] = bid
                trader.step({})
                self.assertAlmostEqual(position.stop, stop)
            quotes[1]["bid"] = 1.14
            trader.step({})
            self.assertEqual(trader.state["positions"], [])
            last = self.drain(trader)[-1]
            self.assertEqual((last.kind, last.detail["reason"], last.detail["gain"]), ("dry_sell", "stop", 14.0))
            ledger = (Path(folder) / at.TRADES).read_text().splitlines()
            self.assertEqual(ledger[0], at.COLUMNS)
            self.assertEqual(ledger[1].split(",")[3:], ["MU", "MU261214C00820000", "call", "1", "1.00", "1.14", "14.0",
                                                        "14.00", "stop", "dry", "strongest"])
            quotes = (Path(folder) / "snapshots" / "2026-12-14" / "autotrade-quotes-strongest.jsonl").read_text().splitlines()
            self.assertEqual(len(quotes), 7)
            self.assertEqual(json.loads(quotes[-1])["bid"], 1.14)

    def test_live_stop_is_replaced_and_fill_closes_the_position(self):
        with TemporaryDirectory() as folder:
            quotes = [dict(q) for q in QUOTES]
            provider = FakeProvider(minute_rows([700] * 130), quotes)
            trader = self.trader(folder, provider)
            trader.state.update(day="2026-12-14")
            position = Position("MU", "MU261214C00820000", "up", 1, 1.00, NOW.isoformat(), True, stop=.85, locked=-15, peak=1.0)
            trader.state["positions"].append(position)
            trader.set_stop(position, -15)
            first = position.stop_order
            quotes[1]["bid"] = 1.11
            trader.step({})
            self.assertEqual(provider.orders[first], "CANCELLED")
            self.assertNotEqual(position.stop_order, first)
            self.assertAlmostEqual(position.stop, 1.00)
            provider.orders[position.stop_order] = "FILLED"
            trader.step({})
            self.assertEqual(trader.state["positions"], [])
            self.assertEqual(self.drain(trader)[-1].kind, "sell")

    def test_refused_stop_is_watched_in_the_app(self):
        with TemporaryDirectory() as folder:
            quotes = [dict(q) for q in QUOTES]
            provider = FakeProvider(minute_rows([700] * 130), quotes, stop_status=400)
            trader = self.trader(folder, provider, live=True)
            self.enter(trader)
            position = trader.state["positions"][0]
            self.assertFalse(position.broker_stop)
            quotes[1]["bid"] = .75
            trader.step({})
            sells = [body for method, path, body in provider.calls if method == "POST" and body["orderSide"] == "SELL" and body["orderType"] == "LIMIT"]
            self.assertEqual(sells[0]["limitPrice"], "0.75")
            self.assertEqual(trader.state["positions"], [])

    def test_minute_bars_are_recorded_once_after_the_close(self):
        with TemporaryDirectory() as folder:
            provider = FakeProvider(minute_rows([700] * 3), QUOTES)
            trader = AutoTrader(Settings().values["autotrade"], Settings().values["alerts"], provider, Path(folder),
                                now=lambda: datetime(2026, 12, 14, 21, 5, tzinfo=UTC), watchlist=["MU", "SPY"])
            trader.state.update(day="2026-12-14", contracts=["MU261214C00820000"])
            trader.step({})
            minutes = Path(folder) / "snapshots" / "2026-12-14" / "minutes"
            self.assertEqual(sorted(p.name for p in minutes.iterdir()),
                             ["MU.json", "MU261214C00820000.json", "SPY.json"])
            self.assertEqual(len(json.loads((minutes / "MU.json").read_text())), 3)
            self.assertEqual(trader.state["recorded"], "2026-12-14")
            provider.rows = []
            (minutes / "MU.json").unlink()
            trader.step({})
            self.assertFalse((minutes / "MU.json").exists())

    def test_all_variant_trades_every_strong_pick_and_never_live(self):
        with TemporaryDirectory() as folder:
            provider = FakeProvider(minute_rows([700] * 130), QUOTES)
            options = Settings().values["autotrade"] | {"live": True}
            trader = AutoTrader(options, Settings().values["alerts"], provider, Path(folder), now=lambda: NOW,
                                wait=lambda seconds: None, variant="all", force_dry=True, quiet=True)
            picks = [("MU", "up", .9), ("AVGO", "up", .7)]
            with patch.object(at, "strong", return_value=picks), \
                    patch.object(at, "trigger", return_value=(True, None)):
                trader.step({"MU": {"spot": 760}, "AVGO": {"spot": 760}})
            self.assertEqual([p.underlying for p in trader.state["positions"]], ["MU", "AVGO"])
            self.assertEqual(provider.calls, [])
            self.assertTrue(trader.messages.empty())
            self.assertTrue((Path(folder) / "autotrade-state-all.json").exists())
            self.assertIn("[all] dry_buy MU", (Path(folder) / "autotrade.log").read_text(encoding="utf-8"))
