from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time
from functools import lru_cache
from zoneinfo import ZoneInfo
import math

from .i18n import LocalizedError, Message


NY = ZoneInfo("America/New_York")
ZERO = 1e-10
YEAR_SECONDS = 365 * 24 * 60 * 60


def number(value):
    try:
        result = float(value)
        return result if math.isfinite(result) else None
    except (TypeError, ValueError, OverflowError):
        return None


def parse_date(value):
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def quote_time(value, timezone=NY):
    if isinstance(value, (int, float)) and math.isfinite(value):
        try:
            return datetime.fromtimestamp(value / 1000 if value > 1e11 else value, UTC)
        except (OSError, OverflowError, ValueError):
            return None
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value)
            return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone)
        except ValueError:
            return None
    return None


@lru_cache(maxsize=1)
def trading_calendar():
    import exchange_calendars as xc
    year = datetime.now(NY).year
    return xc.get_calendar("XNYS", start=f"{year - 10}-01-01", end=f"{year + 10}-12-31")


def market_session(day):
    calendar = trading_calendar()
    label = day.isoformat()
    if calendar.is_session(label):
        return calendar.session_open(label).to_pydatetime(), calendar.session_close(label).to_pydatetime()
    return None


@lru_cache(maxsize=400)
def expiry_close(day):
    session = market_session(day)
    return session[1] if session else datetime.combine(day, time(16), NY)


def black_scholes_gamma(spot, strike, sigma, years, rate, yield_rate=0.0):
    if min(spot, strike, sigma, years) <= 0:
        return None
    scale = sigma * math.sqrt(years)
    d1 = (math.log(spot / strike) + (rate - yield_rate + sigma**2 / 2) * years) / scale
    density = math.exp(-.5 * d1**2) / math.sqrt(2 * math.pi)
    return math.exp(-yield_rate * years) * density / (spot * scale)


@dataclass(frozen=True)
class OptionContract:
    expiry: date
    strike: float
    side: str
    gamma: float
    open_interest: int
    multiplier: float = 100


def contract(expiry, strike, side, gamma, oi, multiplier=100):
    strike, gamma, oi, multiplier = (number(val) for val in (strike, gamma, oi, multiplier))
    if (side not in {"C", "P"} or strike is None or strike <= 0 or gamma is None or gamma < 0
            or oi is None or oi < 0 or not oi.is_integer() or multiplier is None or multiplier <= 0):
        return None
    return OptionContract(expiry, strike, side, gamma, int(oi), multiplier)


@dataclass
class ChainSnapshot:
    symbol: str
    provider: str
    spot: float
    quote_at: datetime | None
    captured: datetime
    quote_label: str
    expirations: tuple[date, ...] = ()
    loaded: tuple[date, ...] = ()
    contracts: list[OptionContract] = field(default_factory=list)
    expected: Counter = field(default_factory=Counter)
    warnings: tuple[Message, ...] = ()
    change_pct: float | None = None
    activity: dict[tuple[date, str], tuple[int | None, int | None]] = field(default_factory=dict)

    def __post_init__(self):
        if number(self.spot) is None or self.spot <= 0:
            raise LocalizedError("error.price")

    def add_activity(self, expiry, side, open_interest, volume):
        key = (expiry, side)
        totals = list(self.activity.get(key, (None, None)))
        for index, raw in enumerate((open_interest, volume)):
            value = number(raw)
            if value is not None and value >= 0 and value.is_integer():
                totals[index] = (totals[index] or 0) + int(value)
        self.activity[key] = tuple(totals)


def put_call_activity(snapshot, expiry=None):
    """Put/call totals use reported sizes, independent of gamma coverage."""
    activity = {key: values for key, values in snapshot.activity.items() if expiry is None or key[0] == expiry}
    missing_oi = defaultdict(int)
    for contract in snapshot.contracts:
        key = contract.expiry, contract.side
        if (expiry is None or contract.expiry == expiry) and activity.get(key, (None, None))[0] is None:
            missing_oi[key] += contract.open_interest
    for key, oi in missing_oi.items():
        activity[key] = (oi, activity.get(key, (None, None))[1])

    rows = defaultdict(list)
    for (_, side), values in activity.items():
        rows[side].append(values)

    def ratio(column):
        calls = [row[column] for row in rows["C"] if row[column] is not None]
        puts = [row[column] for row in rows["P"] if row[column] is not None]
        denominator = sum(calls)
        return sum(puts) / denominator if puts and denominator > 0 else None

    return {"oi": ratio(0), "volume": ratio(1)}


@dataclass(frozen=True)
class Flip:
    low: float
    high: float
    estimate: float


def flip_nearby(levels, spot):
    points = sorted(levels.items())
    nonzero = [i for i, (_, value) in enumerate(points) if abs(value) > ZERO]
    crossings = []
    for left, right in zip(nonzero, nonzero[1:]):
        k1, v1 = points[left]
        k2, v2 = points[right]
        if v1 < 0 < v2:
            if right == left + 1:
                cut = k1 - v1 * (k2 - k1) / (v2 - v1)
            else:
                cut = (points[left + 1][0] + points[right - 1][0]) / 2
            crossings.append(Flip(k1, k2, cut))
    return min(crossings, key=lambda crossing: abs(crossing.estimate - spot), default=None)


def scope(snapshot, title_key, expiry=None):
    values = defaultdict(list)
    count = 0
    spot_factor = snapshot.spot ** 2 * .01 / 1e6
    for row in snapshot.contracts:
        if expiry is None or row.expiry == expiry:
            signed = 1 if row.side == "C" else -1
            values[row.strike].append(signed * row.gamma * row.open_interest * row.multiplier * spot_factor)
            count += 1
    return {"title_key": title_key, "expiry": expiry, "levels": [(k, math.fsum(values[k])) for k in sorted(values)],
            "valid": count, "expected": snapshot.expected[expiry] if expiry else sum(snapshot.expected.values()),
            "put_call": put_call_activity(snapshot, expiry)}
