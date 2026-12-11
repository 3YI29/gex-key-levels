"""Public short-flow and positioning data, fetched independently of GEX."""
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import lru_cache
import json
import logging
from pathlib import Path
from queue import Queue
from threading import Condition, Thread
from time import time
from urllib.parse import urlencode

import requests

from .config import normalize_symbol, write_json
from .model import NY, number, parse_date, quote_time

LOG = logging.getLogger(__name__)
FINRA = "https://api.finra.org/data/group/otcMarket/name/"
CFTC = "https://publicreporting.cftc.gov/resource/gpe5-46if.json"
YAHOO = "https://query2.finance.yahoo.com/v10/finance/quoteSummary/"
TIMEOUT = 8
CACHE_DIR = Path.home() / ".gex_key_levels" / "cache"
TTLS = {"volume": 4 * 3600, "interest": 4 * 3600, "yahoo": 4 * 3600, "cot": 12 * 3600}
PROXIES = {"SPX": "SPY", "NDX": "QQQ"}
FUTURES = {"SPX": "ES", "SPY": "ES", "NDX": "NQ", "QQQ": "NQ"}
CFTC_CODES = {"ES": "13874A", "NQ": "209742"}
NMS_FACILITIES = {"ADF", "NCTRF", "NQTRF", "NYTRF"}


def source_keys(symbol):
    if not symbol:
        return {}
    symbol = normalize_symbol(symbol)
    equity = PROXIES.get(symbol, symbol)
    keys = dict.fromkeys(("volume", "interest", "yahoo"), equity)
    if symbol in FUTURES:
        keys["cot"] = FUTURES[symbol]
    return keys


def percentile(current, history):
    """Rank vs previous observations, counting ties at half weight."""
    if current is None or not history:
        return None
    return 100 * sum((x < current) + 0.5 * (x == current) for x in history) / len(history)


def parse_short_volume(rows, symbol):
    facilities = defaultdict(dict)
    for row in rows:
        day = parse_date(row.get("tradeReportDate"))
        venue = row.get("reportingFacilityCode")
        short, total = number(row.get("shortParQuantity")), number(row.get("totalParQuantity"))
        if (row.get("securitiesInformationProcessorSymbolIdentifier") == symbol and day
                and venue in NMS_FACILITIES and short is not None and total is not None
                and 0 <= short <= total and total > 0):
            facilities[day][venue, row.get("marketCode")] = (short, total)
    history = []
    for day, records in sorted(facilities.items())[-30:]:
        short, total = map(sum, zip(*records.values()))
        history.append([day.isoformat(), short / total * 100])
    if not history:
        raise ValueError("FINRA did not return NMS short volume")
    values = [row[1] for row in history]
    return {"date": history[-1][0], "history": history,
            "average": sum(values[-5:]) / 5 if len(values) >= 5 else None,
            "percentile": percentile(values[-1], values[:-1])}


def parse_short_interest(rows, symbol):
    reports = []
    for row in rows:
        day, shares = parse_date(row.get("settlementDate")), number(row.get("currentShortPositionQuantity"))
        if row.get("symbolCode") == symbol and day and shares is not None and shares >= 0 and shares.is_integer():
            reports.append((day, str(row.get("revisionFlag") or "").upper() == "Y", int(shares)))
    if not reports:
        raise ValueError("FINRA did not return short interest")
    day, _, shares = max(reports, key=lambda row: row[:2])
    return {"date": day.isoformat(), "shares": shares}


def parse_yahoo_statistics(payload):
    results = payload["quoteSummary"]["result"]
    statistics = results[0]["defaultKeyStatistics"]

    def raw(key):
        field = statistics.get(key)
        result = number(field.get("raw") if isinstance(field, dict) else field)
        return result if result is not None and result >= 0 else None

    fraction, days = raw("shortPercentOfFloat"), raw("shortRatio")
    if fraction is None and days is None:
        raise ValueError("Yahoo did not return short statistics")
    date_field = statistics.get("dateShortInterest")
    stamp = quote_time(date_field.get("raw") if isinstance(date_field, dict) else date_field, UTC)
    return {"date": stamp.date().isoformat() if stamp else None,
            "float_pct": fraction * 100 if fraction is not None else None, "days": days}


def parse_cot(rows, future):
    history = {}
    for row in rows:
        day = parse_date(row.get("report_date_as_yyyy_mm_dd"))
        if not day or row.get("cftc_contract_market_code") != CFTC_CODES[future]:
            continue
        parts = {}
        for category, prefix in (("leveraged", "lev_money"), ("manager", "asset_mgr")):
            long = number(row.get(f"{prefix}_positions_long"))
            short = number(row.get(f"{prefix}_positions_short"))
            if long is not None and short is not None and long >= 0 and short >= 0:
                parts[category] = int(long - short)
        if len(parts) == 2:
            history.setdefault(day, parts)
    if not history:
        raise ValueError("CFTC did not return the requested market")
    days = sorted(history)[-53:]
    latest = history[days[-1]]
    result = {"date": days[-1].isoformat(), "weeks": len(days) - 1}
    for key, net in latest.items():
        rank = percentile(net, [history[day][key] for day in days[:-1]]) if len(days) == 53 else None
        result[key] = {"net": net, "percentile": rank, "short_percentile": 100 - rank if rank is not None else None}
    return result


def finra_rows(dataset, symbol_field, symbol, date_field, days):
    end = datetime.now(NY).date()
    body = {"compareFilters": [{"fieldName": symbol_field, "compareType": "EQUAL", "fieldValue": symbol}],
            "dateRangeFilters": [{"fieldName": date_field, "startDate": (end - timedelta(days=days)).isoformat(),
                                  "endDate": end.isoformat()}], "limit": 500}
    response = requests.post(FINRA + dataset, json=body, headers={"Accept": "application/json"}, timeout=TIMEOUT)
    response.raise_for_status()
    return response.json()


def fetch_short_volume(symbol):
    rows = finra_rows("regShoDaily", "securitiesInformationProcessorSymbolIdentifier", symbol, "tradeReportDate", 65)
    return parse_short_volume(rows, symbol)


def fetch_short_interest(symbol):
    rows = finra_rows("consolidatedShortInterest", "symbolCode", symbol, "settlementDate", 90)
    return parse_short_interest(rows, symbol)


@lru_cache(maxsize=1)
def yahoo_transport():
    from yfinance.data import YfData

    class PositioningData(YfData):
        """Keep cookie negotiation and its lock separate from the GEX option-chain client."""

    return PositioningData()


def fetch_yahoo(symbol):
    symbol = symbol.replace(".", "-")
    transport = yahoo_transport()
    params = {"modules": "defaultKeyStatistics", "formatted": "false"}
    try:
        payload = transport.get_raw_json(YAHOO + symbol, params=params, timeout=TIMEOUT)
    except Exception as error:
        from certifi import where

        certificate = where()
        if certificate.isascii() or "(77)" not in str(error):
            raise
        from curl_cffi.requests import Session
        from .providers.yahoo import _ascii_certificate

        _, ascii_copy = _ascii_certificate(certificate)
        transport._set_session(Session(impersonate="chrome", verify=str(ascii_copy)))
        payload = transport.get_raw_json(YAHOO + symbol, params=params, timeout=TIMEOUT)
    return parse_yahoo_statistics(payload)


def fetch_cot(future):
    params = {"cftc_contract_market_code": CFTC_CODES[future], "$order": "report_date_as_yyyy_mm_dd DESC",
              "$limit": 53}
    response = requests.get(f"{CFTC}?{urlencode(params)}", timeout=TIMEOUT)
    response.raise_for_status()
    return parse_cot(response.json(), future)


@dataclass(frozen=True)
class Reading:
    data: dict | None = None
    stale: bool = False


def cached_fetch(path, ttl, fetch, now=time, on_stale=None):
    cached = None
    checked = now()
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
        fetched = number(record.get("fetched"))
        if fetched is not None and isinstance(record.get("data"), dict):
            if 0 <= checked - fetched < ttl:
                return Reading(record["data"])
            cached = Reading(record["data"], stale=True)
            if on_stale:
                on_stale(cached)
    except (OSError, ValueError, AttributeError):
        pass
    try:
        fresh = fetch()
    except Exception:
        # Vendor clients raise their own timeout, transport and malformed-data errors.
        LOG.debug("Crowding feed unavailable: %s", path.stem, exc_info=True)
        return cached or Reading()
    try:
        write_json(path, {"fetched": now(), "data": fresh})
    except OSError:
        LOG.debug("Could not write crowding cache", exc_info=True)
    return Reading(fresh)


class CrowdingFeed:
    """One isolated daemon per source; supersede queued work on symbol changes."""
    def __init__(self, cache=CACHE_DIR, fetchers=None):
        self.cache = cache
        self.fetchers = fetchers if fetchers is not None else {
            "volume": fetch_short_volume, "interest": fetch_short_interest, "yahoo": fetch_yahoo, "cot": fetch_cot,
        }
        self.messages = Queue()
        self.condition = Condition()
        self.pending = {}
        self.active = {}
        self.threads = {}
        self.last = {}
        self.closed = False

    def request(self, symbol):
        keys = source_keys(symbol)
        with self.condition:
            if self.closed:
                return
            self.pending = {source: key for source, key in keys.items() if source in self.fetchers
                            and self.active.get(source) != key and time() - self.last.get((source, key), 0) >= 60}
            for source in self.pending:
                if source not in self.threads:
                    self.threads[source] = Thread(target=self.run, args=(source,), daemon=True,
                                                  name=f"crowding-{source}")
                    self.threads[source].start()
            self.condition.notify_all()

    def close(self):
        with self.condition:
            self.closed = True
            self.condition.notify_all()

    def run(self, source):
        while True:
            with self.condition:
                self.condition.wait_for(lambda: self.closed or source in self.pending)
                if self.closed:
                    return
                key = self.active[source] = self.pending.pop(source)

            def publish(reading):
                self.messages.put((source, key, reading))

            path = self.cache / f"crowding-{source}-{key}.json"
            reading = cached_fetch(path, TTLS[source], lambda: self.fetchers[source](key), on_stale=publish)
            with self.condition:
                self.active.pop(source)
                self.last[source, key] = time()
                if self.closed:
                    return
            publish(reading)
