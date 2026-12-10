from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from queue import Queue
from threading import Event, Thread
from urllib.request import Request, urlopen
import json
import logging

from .config import write_json
from .i18n import LocalizedError, catalog
from .model import number, quote_time

LOG = logging.getLogger(__name__)
RATINGS = ("extreme_fear", "fear", "neutral", "greed", "extreme_greed")
INDICATORS = (
    "market_volatility_vix",
    "put_call_options",
    "market_momentum_sp500",
    "stock_price_strength",
    "stock_price_breadth",
    "junk_bond_demand",
    "safe_haven_demand",
)


def make_score(value):
    result = number(value)
    return result if result is not None and 0 <= result <= 100 else None


def rating(value):
    raw = str(value or "").strip()
    key = "_".join(raw.lower().replace("-", " ").replace("_", " ").split())
    code = f"cnn.rating.{key.removeprefix('cnn.rating.')}"
    if code in {f"cnn.rating.{entry}" for entry in RATINGS}:
        return code
    # v1 caches stored already translated Simplified Chinese labels.
    for entry in RATINGS:
        code = f"cnn.rating.{entry}"
        if raw == catalog("zh-CN")[code]:
            return code
    return "cnn.unknown"


@dataclass
class Sentiment:
    score: float
    rating: str
    previous_close: float | None
    previous_week: float | None
    previous_month: float | None
    updated: str | None
    fetched: str
    indicators: list

    @property
    def change(self):
        return None if self.previous_close is None else self.score - self.previous_close


def parse_feed(payload, fetched=None):
    current = payload.get("fear_and_greed")
    if not isinstance(current, dict) or (score := make_score(current.get("score"))) is None:
        raise LocalizedError("error.cnn_score")
    indicators = []
    for key in INDICATORS:
        raw = payload.get(key)
        raw = raw if isinstance(raw, dict) else {}
        indicators.append([key, rating(raw.get("rating")), make_score(raw.get("score"))])
    stamp = quote_time(current.get("timestamp"), UTC)
    return Sentiment(
        score, rating(current.get("rating")), make_score(current.get("previous_close")),
        make_score(current.get("previous_1_week")), make_score(current.get("previous_1_month")),
        stamp.isoformat() if stamp else None, (fetched or datetime.now(UTC)).isoformat(), indicators,
    )


def read_cache(path):
    try:
        cached = Sentiment(**json.loads(path.read_text(encoding="utf-8")))
        score = make_score(cached.score)
        if score is None or not quote_time(cached.fetched, UTC) or not isinstance(cached.rating, str):
            return None
        if not isinstance(cached.indicators, list) or len(cached.indicators) != len(INDICATORS):
            return None
        if any(not isinstance(row, list) or len(row) != 3 or not isinstance(row[1], str)
               for row in cached.indicators):
            return None
        cached.score = score
        cached.previous_close = make_score(cached.previous_close)
        cached.previous_week = make_score(cached.previous_week)
        cached.previous_month = make_score(cached.previous_month)
        cached.rating = rating(cached.rating)
        cached.indicators = [[key, rating(row[1]), make_score(row[2])] for key, row in zip(INDICATORS, cached.indicators)]
        if not quote_time(cached.updated, UTC):
            cached.updated = None
        return cached
    except (OSError, TypeError, ValueError):
        pass
    return None


def fetch(options):
    req = Request(options["url"], headers={"User-Agent": options["user_agent"],
                                           "Referer": options["referer"], "Accept": "application/json"})
    with urlopen(req, timeout=options["timeout_seconds"]) as response:
        return parse_feed(json.loads(response.read(4 * 1024 * 1024)))


class SentimentFeed:
    def __init__(self, options, cache):
        self.options = options
        self.cache = cache
        self.messages = Queue()
        self.stop = Event()
        self.thread = Thread(target=self.run, daemon=True, name="cnn-sentiment")

    def run(self):
        last = read_cache(self.cache)
        if last:
            self.messages.put((last, "cnn.cached"))
        while not self.stop.is_set():
            try:
                fresh = fetch(self.options)
            except (OSError, ValueError, LookupError, AttributeError):
                LOG.info("CNN response unavailable", exc_info=True)
                self.messages.put((last, "cnn.cached" if last else "cnn.unavailable"))
            else:
                last = fresh
                self.messages.put((fresh, "CNN"))
                try:
                    write_json(self.cache, asdict(fresh))
                except OSError:
                    LOG.info("Could not cache CNN data", exc_info=True)
            self.stop.wait(self.options["refresh_minutes"] * 60)
