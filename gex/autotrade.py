"""Automatic option trades from the GEX pick and the 50-indicator ensemble.

Each refresh, the trader:

1. Picks the watchlist symbol whose GEX picture is the strongest bull (calls) or strongest bear
   (puts). Only symbols whose combined bias agrees and whose gamma lean is at least
   ``strong_lean`` qualify; with none, it waits.
2. Reads that symbol's one-minute bars and the ensemble index. An entry needs the index line to
   cross its signal line in the bias direction on the last closed bar, inside the session and
   outside the blackout window (Pine defaults: 09:00-16:00, blackout 12:00-15:30 New York).
   New entries are only taken between ``entry_start`` and ``entry_end`` (09:40-12:00 by default).
3. Buys ``quantity`` contracts of the nearest-expiry call (or put) whose ask is the highest at or
   under ``max_premium``, with a DAY limit order at the ask.
4. Right after the fill, places a stop order (sell to close) ``stop_loss_pct`` under the cost. As the
   best bid since entry rises, the stop is raised along ``stop_ladder`` (gain -> locked gain, e.g.
   +10% -> cost, +15% -> +5%, +20% -> +10%), and past the last rung it trails in ``trail_step``
   steps (+25% -> +15%, ...). Positions are closed only by their stop (optionally also by the index
   crossing back, ``index_exit``). When Public refuses a stop order, the app watches the bid and
   sells at the bid once the stop is reached.

With ``live`` false (the default) nothing is sent: every order is logged as a dry run. Orders are
only placed when the user sets ``autotrade.live`` to true in their own config.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime, time
from queue import Empty, Queue
from threading import Event, Thread
from time import monotonic, sleep
import json
import logging
import math
import uuid

from . import model as g
from .ensemble import Bars, crosses, index
from .monitor import read_picture
from .snapshots import FOLDER


LOG = logging.getLogger(__name__)
STATE = "autotrade-state.json"
TRADES = "autotrade-trades.csv"
COLUMNS = "day,opened,closed,underlying,contract,side,quantity,entry,exit,gain_pct,pnl_usd,reason,live,variant"


def clock(text):
    hours, minutes = text.split(":")
    return time(int(hours), int(minutes))


@dataclass
class TradeEvent:
    """One line in the alert list: an entry, an exit, a dry run or a problem."""
    symbol: str
    direction: str          # "up" for calls, "down" for puts
    kind: str               # buy, sell, dry_buy, dry_sell, skip, error
    at: datetime
    detail: dict = field(default_factory=dict)


@dataclass
class Position:
    underlying: str
    symbol: str
    direction: str
    quantity: int
    entry: float
    opened: str
    live: bool
    stop: float = 0.0           # current stop price
    locked: float = 0.0         # stop as a gain over cost, in percent (-15, 0, 5, ...)
    peak: float = 0.0           # best bid since entry
    stop_order: str | None = None
    broker_stop: bool = True    # False once Public refused a stop order: the app watches the bid


def tick(price):
    """Round a stop down to the option tick: $0.05 under $3, $0.10 above."""
    step = .05 if price < 3 else .10
    return max(step, math.floor(round(price / step, 6)) * step)


def locked_gain(peak_gain, options):
    """The stop, as percent over cost, for the best gain reached so far (also in percent)."""
    level = -options["stop_loss_pct"]
    ladder = sorted(options["stop_ladder"])
    for reach, lock in ladder:
        if peak_gain >= reach:
            level = lock
    if ladder and peak_gain >= ladder[-1][0] and options["trail_step"]:
        steps = math.floor((peak_gain - ladder[-1][0]) / options["trail_step"] + 1e-9)
        level = ladder[-1][1] + steps * options["trail_step"]
    return level


def pick(cards, alerts, strong_lean, exclude=()):
    """The strongest GEX bull or bear on the watchlist, as (symbol, direction, lean), or None."""
    ranked = strong(cards, alerts, strong_lean, exclude)
    return ranked[0] if ranked else None


def strong(cards, alerts, strong_lean, exclude=()):
    """Every strong GEX bull or bear, strongest first, as (symbol, direction, lean)."""
    found = []
    for symbol, card in cards.items():
        if symbol in exclude or not card or not card.get("all"):
            continue
        try:
            picture = read_picture(card, alerts)
        except (KeyError, TypeError, ValueError, ZeroDivisionError):
            continue
        if picture.bias == "up" and picture.lean >= strong_lean:
            candidate = (symbol, "up", picture.lean)
        elif picture.bias == "down" and picture.lean <= -strong_lean:
            candidate = (symbol, "down", picture.lean)
        else:
            continue
        found.append(candidate)
    return sorted(found, key=lambda item: -abs(item[2]))


def choose_contract(rows, direction, max_premium, spot):
    """The call (or put) with the highest ask at or under the cap, nearest the money on ties."""
    side = "C" if direction == "up" else "P"
    usable = [row for row in rows if row["side"] == side and row["ask"] and row["bid"]
              and 0 < row["bid"] <= row["ask"] <= max_premium and row["strike"]]
    return max(usable, key=lambda row: (row["ask"], -abs(row["strike"] - spot)), default=None)


def closed_bars(rows, now):
    """Drop the bar still forming: a one-minute bar is closed a minute after its start."""
    return [row for row in rows if (now - row[0]).total_seconds() >= 60]


def trigger(rows, direction, options):
    """True when the last closed bar carries a cross in ``direction``."""
    if len(rows) < 60:
        return False, None
    bars = Bars.from_rows(rows)
    idx = index(bars)
    session = (clock(options["session_start"]), clock(options["session_end"]))
    blackout = (clock(options["blackout_start"]), clock(options["blackout_end"])) if options["use_blackout"] else None
    up, down = crosses(idx, session, blackout, options["trigger"])
    last = len(bars) - 1
    return last in (up if direction == "up" else down), idx


def still_in_zone(idx, direction):
    """A call is held while the index line stays above its signal line; a put while it stays below.

    (The Pine zone also needs the line past zero, but a cross entry often fires before zero, which
    would close the trade on the very next bar.)"""
    line, signal = idx.line[-1], idx.signal[-1]
    return line >= signal if direction == "up" else line <= signal


class AutoTrader:
    def __init__(self, options, alerts, provider, data_dir, now=lambda: datetime.now(UTC), wait=sleep,
                 watchlist=(), variant="strongest", force_dry=False, quiet=False):
        self.options = options
        self.variant = variant          # "strongest": only the top GEX pick; "all": every strong pick
        self.force_dry = force_dry      # a comparison variant never trades live
        self.quiet = quiet              # log only: no toasts for the comparison variant
        self.watchlist = list(watchlist)
        self.data_dir = data_dir
        self.alerts = alerts
        self.provider = provider
        self.path = data_dir / (STATE if variant == "strongest" else f"autotrade-state-{variant}.json")
        self.now = now
        self.wait = wait
        self.requests = Queue()
        self.messages = Queue()
        self.stop = Event()
        self.paused = False
        self.thread = Thread(target=self.run, daemon=True, name="auto-trader")
        self.state = self.load()

    # -- state -------------------------------------------------------------------------------------

    def load(self):
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            raw["positions"] = [Position(**item) for item in raw.get("positions") or ()]
            return raw
        except (OSError, ValueError, TypeError):
            return {"day": None, "trades": 0, "positions": [], "contracts": [], "recorded": None}

    def save(self):
        raw = dict(self.state)
        raw["positions"] = [asdict(position) for position in raw["positions"]]
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(json.dumps(raw, indent=2), encoding="utf-8")
        except OSError:
            LOG.exception("Could not save the auto-trade state")

    def emit(self, symbol, direction, kind, **detail):
        event = TradeEvent(symbol, direction, kind, self.now(), detail | {"variant": self.variant})
        if not self.quiet:
            self.messages.put(event)
        LOG.info("autotrade %s %s %s %s", kind, symbol, direction, detail)
        try:
            with open(self.path.parent / "autotrade.log", "a", encoding="utf-8") as log:
                log.write(f"{event.at.astimezone(g.NY):%Y-%m-%d %H:%M:%S} [{self.variant}] {kind} {symbol} {direction} "
                          f"{json.dumps(detail, default=str)}\n")
        except OSError:
            pass

    # -- loop --------------------------------------------------------------------------------------

    def submit(self, cards):
        """Called after each finished refresh with the latest cards. Paused only stops new entries."""
        self.requests.put(dict(cards))

    def run(self):
        while not self.stop.is_set():
            try:
                cards = self.requests.get(timeout=1)
            except Empty:
                continue
            while True:  # only the newest refresh matters
                try:
                    cards = self.requests.get_nowait()
                except Empty:
                    break
            try:
                self.step(cards)
            except Exception as error:  # a bad minute must never stop the trader
                LOG.exception("Auto-trade step failed")
                self.emit("—", "up", "error", reason=str(error))

    def step(self, cards):
        now = self.now()
        local = now.astimezone(g.NY)
        if self.state["day"] != local.date().isoformat():
            self.state.update(day=local.date().isoformat(), trades=0, contracts=[])
            self.save()
        hours = g.market_session(local.date())
        if hours and now > hours[1] and self.state.get("recorded") != local.date().isoformat():
            self.record_day(local.date())
        if not hours or not hours[0] <= now <= hours[1]:
            return
        for position in list(self.state["positions"]):
            self.manage(position, now)
        cap = self.options["max_trades_per_day"]
        if (not self.paused and (not cap or self.state["trades"] < cap)
                and clock(self.options["entry_start"]) <= local.time() < clock(self.options["entry_end"])):
            self.look_for_entry(cards, now)

    @property
    def live(self):
        return self.options["live"] and not self.force_dry

    def look_for_entry(self, cards, now):
        held = {position.underlying for position in self.state["positions"]}
        exclude = held if self.options["one_per_symbol"] else ()
        if self.variant == "all":
            chosen = strong(cards, self.alerts, self.options["strong_lean"], exclude)
        else:
            top = pick(cards, self.alerts, self.options["strong_lean"], exclude)
            chosen = [top] if top else []
        for candidate in chosen:
            self.try_entry(cards, now, *candidate)

    def try_entry(self, cards, now, symbol, direction, lean):
        rows = closed_bars(self.provider.minute_bars(symbol), now)
        fired, _ = trigger(rows, direction, self.options)
        if not fired:
            return
        card = cards[symbol]
        expiry = self.expiry(symbol, now)
        if expiry is None:
            self.emit(symbol, direction, "skip", reason="no expiry")
            return
        contract, filled = None, None
        for attempt in range(1, self.options["buy_attempts"] + 1):
            rows = self.provider.option_quotes(symbol, expiry)
            same = next((row for row in rows if contract and row["symbol"] == contract["symbol"]), None)
            if same and same["bid"] and same["ask"] and same["ask"] <= self.options["max_premium"]:
                contract = same  # still under the cap: try again at the new ask
            else:
                contract = choose_contract(rows, direction, self.options["max_premium"], card["spot"])
            if not contract:
                self.emit(symbol, direction, "skip", reason="no contract at or under the premium cap",
                          cap=self.options["max_premium"], expiry=expiry.isoformat())
                return
            filled = self.order(contract["symbol"], "BUY", contract["ask"], symbol, direction, quiet=True,
                                lean=round(lean, 2), strike=contract["strike"], expiry=expiry.isoformat(),
                                attempt=attempt)
            if filled is not None:
                break
        if filled is None:
            self.emit(symbol, direction, "skip", reason=f"buy not filled after {self.options['buy_attempts']} tries",
                      contract=contract["symbol"])
            return
        self.state["trades"] += 1
        self.state.setdefault("contracts", []).append(contract["symbol"])
        quantity, entry = filled
        position = Position(symbol, contract["symbol"], direction, quantity, entry, now.isoformat(),
                            self.live, peak=entry)
        self.state["positions"].append(position)
        self.set_stop(position, locked_gain(0, self.options))
        self.save()

    # -- stops -------------------------------------------------------------------------------------

    def set_stop(self, position, locked):
        """Place (or move up to) the stop for ``locked`` percent over cost."""
        price = tick(position.entry * (1 + locked / 100))
        if position.stop_order and position.live:
            if self.cancel_stop(position) == "FILLED":
                return
        position.locked, position.stop = locked, price
        detail = dict(contract=position.symbol, stop=price, locked=locked, entry=position.entry)
        if not position.live:
            self.emit(position.underlying, position.direction, "dry_stop", **detail)
            return
        if not position.broker_stop:
            self.emit(position.underlying, position.direction, "watch_stop", **detail)
            return
        body = {"orderId": str(uuid.uuid4()), "instrument": {"symbol": position.symbol, "type": "OPTION"},
                "orderSide": "SELL", "orderType": "STOP", "expiration": {"timeInForce": "DAY"},
                "quantity": str(position.quantity), "stopPrice": f"{price:.2f}", "openCloseIndicator": "CLOSE"}
        status, payload = self.provider.trading_call("POST", "/order", body)
        if status == 200:
            position.stop_order = body["orderId"]
            self.emit(position.underlying, position.direction, "stop", **detail)
        else:
            position.stop_order, position.broker_stop = None, False
            self.emit(position.underlying, position.direction, "watch_stop", response=payload, **detail)

    def cancel_stop(self, position):
        """Cancel the resting stop; returns its final status (FILLED means the position is gone)."""
        order_id, position.stop_order = position.stop_order, None
        self.provider.trading_call("DELETE", f"/order/{order_id}")
        record = self.await_fill(order_id, final=True) or {}
        if record.get("status") == "FILLED":
            self.closed(position, float(record.get("averagePrice") or position.stop), "stop")
        return record.get("status")

    def closed(self, position, price, reason):
        self.ledger(position, price, reason)
        self.emit(position.underlying, position.direction, "sell" if position.live else "dry_sell",
                  contract=position.symbol, quantity=position.quantity, price=price, reason=reason,
                  entry=position.entry, gain=round((price / position.entry - 1) * 100, 1))
        if position in self.state["positions"]:
            self.state["positions"].remove(position)
        self.save()

    def manage(self, position, now):
        if position.live and position.stop_order:
            status, record = self.provider.trading_call("GET", f"/order/{position.stop_order}")
            state = record.get("status") if status == 200 and isinstance(record, dict) else None
            if state == "FILLED":
                self.closed(position, float(record.get("averagePrice") or position.stop), "stop")
                return
            if state in ("CANCELLED", "EXPIRED", "REJECTED"):
                position.stop_order = None  # e.g. yesterday's DAY stop expired: place it again
                self.set_stop(position, position.locked)
                self.save()
        quote = self.quote(position)
        bid = quote["bid"] if quote else None
        self.record_quote(position, quote, now)
        if bid and (not position.live or not position.broker_stop) and bid <= position.stop:
            if position.live:
                sold = self.order(position.symbol, "SELL", bid, position.underlying, position.direction,
                                  live=True, quantity=position.quantity, reason="stop", entry=position.entry)
                if sold is None:
                    return
                self.ledger(position, sold[1], "stop")
                self.state["positions"].remove(position)
                self.save()
            else:
                self.closed(position, bid, "stop")
            return
        if self.options["index_exit"]:
            rows = closed_bars(self.provider.minute_bars(position.underlying), now)
            if len(rows) >= 60 and not still_in_zone(index(Bars.from_rows(rows)), position.direction) and bid:
                if position.live and position.stop_order and self.cancel_stop(position) == "FILLED":
                    return
                sold = self.order(position.symbol, "SELL", bid, position.underlying, position.direction,
                                  live=position.live, quantity=position.quantity, reason="index exit",
                                  entry=position.entry)
                if sold is not None:
                    self.ledger(position, sold[1], "index exit")
                    self.state["positions"].remove(position)
                    self.save()
                return
        if bid and bid > position.peak:
            position.peak = bid
            locked = locked_gain((bid / position.entry - 1) * 100, self.options)
            if locked > position.locked:
                self.set_stop(position, locked)
            self.save()

    # -- records -----------------------------------------------------------------------------------

    def ledger(self, position, price, reason):
        """One CSV row per closed trade, dry run or live, for the daily profit and loss."""
        path = self.data_dir / TRADES
        gain = price / position.entry - 1
        row = [self.now().astimezone(g.NY).date().isoformat(), position.opened,
               self.now().isoformat(timespec="seconds"), position.underlying, position.symbol,
               "call" if position.direction == "up" else "put", position.quantity, f"{position.entry:.2f}",
               f"{price:.2f}", f"{gain * 100:.1f}", f"{(price - position.entry) * 100 * position.quantity:.2f}",
               reason, "live" if position.live else "dry", self.variant]
        try:
            new = not path.exists()
            with open(path, "a", encoding="utf-8") as file:
                if new:
                    file.write(COLUMNS + "\n")
                file.write(",".join(str(value) for value in row) + "\n")
        except OSError:
            LOG.exception("Could not write the trade ledger")

    def day_folder(self, day):
        folder = self.data_dir / FOLDER / day.isoformat()
        folder.mkdir(parents=True, exist_ok=True)
        return folder

    def record_quote(self, position, quote, now):
        """Every refresh, the held contract's bid and ask next to its stop."""
        try:
            with open(self.day_folder(now.astimezone(g.NY).date()) / f"autotrade-quotes-{self.variant}.jsonl", "a",
                      encoding="utf-8") as file:
                file.write(json.dumps({"t": now.isoformat(timespec="seconds"), "contract": position.symbol,
                                       "bid": quote and quote["bid"], "ask": quote and quote["ask"],
                                       "stop": position.stop, "entry": position.entry}) + "\n")
        except OSError:
            LOG.exception("Could not record the option quote")

    def record_day(self, day):
        """After the close: the day's one-minute bars for the watchlist and for every traded contract."""
        folder = self.day_folder(day) / "minutes"
        folder.mkdir(exist_ok=True)
        held = [position.symbol for position in self.state["positions"]]
        jobs = [(symbol, self.provider.minute_bars) for symbol in self.watchlist]
        jobs += [(contract, self.provider.option_minute_bars)
                 for contract in dict.fromkeys(self.state.get("contracts", []) + held)]
        saved = 0
        for name, load in jobs:
            try:
                rows = load(name)
            except Exception:
                LOG.warning("No minute bars for %s", name, exc_info=True)
                continue
            if not rows:
                continue
            with open(folder / f"{name}.json", "w", encoding="utf-8") as file:
                json.dump([[row[0].isoformat(), *row[1:]] for row in rows], file)
            saved += 1
        self.state["recorded"] = day.isoformat()
        self.save()
        LOG.info("Recorded minute bars for %d of %d names", saved, len(jobs))

    # -- market data -------------------------------------------------------------------------------

    def expiry(self, symbol, now):
        listed = self.provider._listed(symbol, now)
        today = now.astimezone(g.NY).date()
        for day in listed:
            if day < today or g.expiry_close(day) <= now:
                continue
            if day == today and not self.options["allow_0dte"]:
                continue
            return day
        return None

    def quote(self, position):
        expiry = date(2000 + int(position.symbol[-15:-13]), int(position.symbol[-13:-11]), int(position.symbol[-11:-9]))
        for row in self.provider.option_quotes(position.underlying, expiry):
            if row["symbol"] == position.symbol:
                return row
        return None

    # -- orders ------------------------------------------------------------------------------------

    def order(self, contract, side, price, underlying, direction, live=None, quantity=None, quiet=False, **detail):
        """Place a DAY limit order, wait for the fill, cancel what is left. Returns (filled, price) or None."""
        live = self.live if live is None else live
        quantity = quantity or self.options["quantity"]
        body = {"orderId": str(uuid.uuid4()), "instrument": {"symbol": contract, "type": "OPTION"},
                "orderSide": side, "orderType": "LIMIT", "expiration": {"timeInForce": "DAY"},
                "quantity": str(quantity), "limitPrice": f"{price:.2f}",
                "openCloseIndicator": "OPEN" if side == "BUY" else "CLOSE"}
        kind = "buy" if side == "BUY" else "sell"
        if not live:
            self.emit(underlying, direction, f"dry_{kind}", contract=contract, quantity=quantity, price=price, **detail)
            return quantity, price
        status, payload = self.provider.trading_call("POST", "/order", body)
        if status != 200:
            self.emit(underlying, direction, "error", reason=f"order rejected ({status})", response=payload,
                      contract=contract)
            return None
        order_id = body["orderId"]
        record = self.await_fill(order_id)
        filled = int(float((record or {}).get("filledQuantity") or 0))
        if filled < quantity and (record or {}).get("status") not in ("FILLED",):
            self.provider.trading_call("DELETE", f"/order/{order_id}")
            record = self.await_fill(order_id, final=True) or record
            filled = int(float((record or {}).get("filledQuantity") or 0))
        if not filled:
            if not quiet:
                self.emit(underlying, direction, "skip", reason=f"{kind} not filled at {price:.2f}", contract=contract)
            LOG.info("autotrade %s %s not filled at %.2f", kind, contract, price)
            return None
        average = float((record or {}).get("averagePrice") or price)
        self.emit(underlying, direction, kind, contract=contract, quantity=filled, price=average, **detail)
        return filled, average

    def await_fill(self, order_id, final=False):
        deadline = monotonic() + self.options["fill_seconds"]
        record = None
        while monotonic() < deadline:
            status, payload = self.provider.trading_call("GET", f"/order/{order_id}")
            if status == 200 and isinstance(payload, dict):
                record = payload
                state = record.get("status")
                if state == "FILLED" or (final and state in ("CANCELLED", "EXPIRED", "REJECTED")):
                    return record
                if state in ("CANCELLED", "EXPIRED", "REJECTED"):
                    return record
            self.wait(1.5)
        return record
