"""Off-session index marks. Network I/O runs on one background thread per index."""
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from pathlib import Path
from threading import Lock, Thread
from time import monotonic
from urllib.parse import quote
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo
import json
import logging
import math
import re

NY = ZoneInfo("America/New_York")
SYMBOLS = {"SPX": ("^GSPC", "ES=F"), "NDX": ("^NDX", "NQ=F")}
LOG = logging.getLogger(__name__)


def anchor_for(now, session):
    day = now.astimezone(NY).date()
    while True:
        hours = session(day)
        if hours:
            opened, closed = hours
            if opened <= now < closed:
                return None
            if closed <= now:
                return closed
        day -= timedelta(days=1)


def positive(value):
    value = float(value)
    if not math.isfinite(value) or value <= 0:
        raise ValueError("invalid price")
    return value


def implied_price(cash, ref, latest):
    return positive(cash) * (positive(latest) / positive(ref))


def chart(symbol, interval, span):
    url = (f"https://query1.finance.yahoo.com/v8/finance/chart/{quote(symbol, safe='')}"
           f"?interval={interval}&range={span}&includePrePost=true")
    with urlopen(Request(url, headers={"User-Agent": "Mozilla/5.0"}), timeout=4) as response:
        result = json.load(response)["chart"]["result"][0]
    if result["meta"]["symbol"] != symbol:
        raise ValueError("unexpected ticker")
    return result


def cash_close(symbol, anchor):
    result = chart(symbol, "1d", "1mo")
    day = anchor.astimezone(NY).date()
    for stamp, price in zip(result["timestamp"], result["indicators"]["quote"][0]["close"]):
        if datetime.fromtimestamp(stamp, NY).date() == day:
            return positive(price)
    raise ValueError("cash close unavailable")


@lru_cache(maxsize=24)
def yahoo_anchor(contract, anchor):
    result = chart(contract, "5m", "5d")
    quotes = result["indicators"]["quote"][0]
    # Five-minute bars are start-stamped. 15:55 close is the 16:00 anchor.
    index = result["timestamp"].index(int(anchor.timestamp()) - 300)
    return positive(quotes["close"][index])


def yahoo_future(symbol, anchor):
    meta = chart(symbol, "5m", "1d")["meta"]
    # Match both legs to today's dated contract, including on quarterly rollovers.
    match = re.search(r"\b(Mar|Jun|Sep|Dec) (\d{2})$", meta.get("shortName", ""))
    if not match:
        raise ValueError("unconfirmed futures contract month")
    month = {"Mar": "H", "Jun": "M", "Sep": "U", "Dec": "Z"}[match[1]]
    contract = f"{symbol.removesuffix('=F')}{month}{match[2]}.CME"
    return yahoo_anchor(contract, anchor), positive(meta["regularMarketPrice"]), datetime.fromtimestamp(meta["regularMarketTime"], UTC)


@dataclass(frozen=True)
class Mark:
    price: float
    at: datetime
    cash: float
    source: str


def usable_tick(stamp, anchor, now):
    if not anchor <= stamp <= now + timedelta(seconds=5):
        return False
    local = now.astimezone(NY)
    weekend = local.weekday() == 5 or (local.weekday() == 6 and local.hour < 18)
    friday_close = stamp.astimezone(NY).weekday() == 4 and stamp.astimezone(NY).hour >= 16
    return now - stamp <= timedelta(minutes=25) or (weekend and friday_close) or (
        local.hour == 17 and now - stamp <= timedelta(minutes=65))


class IndexMarks:
    def __init__(self, session, directory):
        self.session = lru_cache(maxsize=32)(session)
        self.directory = Path(directory)
        self.lock = Lock()
        self.jobs = {}
        self.results = {}

    def lookup(self, ticker, now):
        if ticker not in SYMBOLS:
            return None
        anchor = anchor_for(now, self.session)
        if anchor is None:
            return None
        key = ticker, anchor
        with self.lock:
            if monotonic() >= self.jobs.get(key, 0):
                self.jobs[key] = math.inf
                Thread(target=self._refresh, args=(key, now), daemon=True).start()
            mark = self.results.get(key)
        if mark and mark.source != "close" and not usable_tick(mark.at, anchor, now):
            return Mark(mark.cash, anchor, mark.cash, "close")
        return mark

    def _cash(self, ticker, anchor):
        path = self.directory / f"{ticker}-cash-close.json"
        try:
            stamp, price = json.loads(path.read_text(encoding="utf8"))
            if stamp == anchor.isoformat():
                return positive(price)
        except (OSError, TypeError, ValueError):
            pass
        price = cash_close(SYMBOLS[ticker][0], anchor)
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps([anchor.isoformat(), price]), encoding="utf8")
            tmp.replace(path)
        except OSError:
            pass
        return price

    def _refresh(self, key, now):
        ticker, anchor = key
        _, symbol = SYMBOLS[ticker]
        mark = None
        try:
            cash = self._cash(ticker, anchor)
            mark = Mark(cash, anchor, cash, "close")
            with self.lock:
                if not self.results.get(key):
                    self.results[key] = mark
            ref, latest, stamp = yahoo_future(symbol, anchor)
            if usable_tick(stamp, anchor, now):
                mark = Mark(implied_price(cash, ref, latest), stamp, cash, "yahoo")
        except Exception:
            LOG.debug("%s cash anchor unavailable", ticker, exc_info=True)
        finally:
            with self.lock:
                self.results[key] = mark
                self.jobs[key] = monotonic() + (60 if mark and mark.source != "close" else 15)
                for old in list(self.jobs):
                    if old[0] == ticker and old[1] < anchor:
                        self.jobs.pop(old, None)
                        self.results.pop(old, None)
