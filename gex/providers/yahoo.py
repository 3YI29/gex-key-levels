from __future__ import annotations

from collections import Counter
from datetime import UTC, datetime, time as hour
from functools import lru_cache
from pathlib import Path
from shutil import copyfile
from tempfile import TemporaryDirectory
from threading import Lock
from time import monotonic, sleep
import os

from .base import OptionChainProvider, ProviderError, ProviderUnavailable
from ..i18n import message
from ..index_futures import IndexMarks, SYMBOLS, anchor_for, cash_close, chart
from ..model import (
    NY, YEAR_SECONDS, ChainSnapshot, black_scholes_gamma, contract, expiry_close,
    market_session, number, parse_date, quote_time,
)


@lru_cache(maxsize=1)
def _ascii_certificate(source):
    directory = TemporaryDirectory(prefix="gex-ca-")
    target = Path(directory.name) / "cacert.pem"
    if not str(target).isascii():
        directory.cleanup()
        raise OSError("Certificate temporary path is not ASCII")
    copyfile(source, target)
    return directory, target


class YahooProvider(OptionChainProvider):
    """Unofficial, permission-gated access via the yfinance package."""

    def __init__(self, options, analysis, ticker_factory=None, cache_dir=None):
        self.options = options
        self.analysis = analysis
        self._yf = None
        self._certificate_repaired = False
        if not options["allow_network"]:
            raise ProviderUnavailable("error.config_enable")
        if ticker_factory is None:
            try:
                import yfinance as yf
            except ImportError as error:
                raise ProviderUnavailable("error.yahoo_sdk") from error
            self._yf = yf
            ticker_factory = yf.Ticker
        self.ticker_factory = ticker_factory
        self.cache = {}
        self.last_request = None
        self.rate_limited_until = 0.0
        self._request_lock = Lock()
        self.marks = IndexMarks(market_session, cache_dir or Path.home() / ".gex_key_levels" / "data")

    def _repair_certificate(self, function, error):
        if os.name != "nt" or self._yf is None or self._certificate_repaired:
            return False
        detail = str(error).lower()
        if "(77)" not in detail and "error adding trust anchors" not in detail:
            return False
        from certifi import where

        source = where()
        if source.isascii():
            return False
        try:
            from curl_cffi.requests import Session
            _, certificate = _ascii_certificate(source)
            session = Session(impersonate="chrome", verify=str(certificate))
        except (ImportError, OSError):
            from requests import Session
            session = Session()
        # yfinance shares the transport across existing Ticker instances.
        self._yf.Ticker(function.__self__.ticker, session=session)
        self._certificate_repaired = True
        return True

    def clear_rate_limit(self):
        with self._request_lock:
            self.rate_limited_until = 0.0

    def _paced_call(self, function, *args, **kwargs):
        if self.last_request is not None:
            remaining = self.options["request_interval_seconds"] - (monotonic() - self.last_request)
            if remaining > 0:
                sleep(remaining)
        self.last_request = monotonic()
        return function(*args, **kwargs)

    def _request(self, function, *args, **kwargs):
        with self._request_lock:
            if monotonic() < self.rate_limited_until:
                raise ProviderUnavailable("error.yahoo_rate")
            try:
                try:
                    return self._paced_call(function, *args, **kwargs)
                except Exception as error:
                    if not self._repair_certificate(function, error):
                        raise
                    return self._paced_call(function, *args, **kwargs)
            except Exception as error:
                message = str(error).lower()
                response = getattr(error, "response", None)
                if getattr(response, "status_code", None) == 429 or "429" in message or "rate limit" in message:
                    self.rate_limited_until = monotonic() + 60
                    raise ProviderUnavailable("error.yahoo_rate") from error
                if "not found" in message or "404" in message:
                    raise ProviderError("error.yahoo_chain") from error
                raise ProviderError("error.yahoo_unavailable") from error

    def _quote(self, ticker, first, now):
        raw = first.underlying or {}
        if raw.get("currency") not in {None, "", "USD"}:
            raise ProviderError("error.yahoo_currency")
        recent = now.astimezone(NY)
        if hour(4) <= recent.time() < hour(9, 30):
            pre_price = number(raw.get("preMarketPrice"))
            pre_time = quote_time(raw.get("preMarketTime"))
            if pre_price and pre_price > 0 and pre_time and pre_time.astimezone(NY).date() == recent.date():
                return pre_price, pre_time, "quote.premarket"
        if hour(16) <= recent.time() < hour(20):
            post_price = number(raw.get("postMarketPrice"))
            post_time = quote_time(raw.get("postMarketTime"))
            if post_price and post_price > 0 and post_time and post_time.astimezone(NY).date() == recent.date():
                return post_price, post_time, "quote.yahoo_latest"
        price = number(raw.get("regularMarketPrice"))
        at = quote_time(raw.get("regularMarketTime"))
        if price and price > 0:
            return price, at, "quote.yahoo"
        history = self._request(ticker.history, period="5d", interval="5m", prepost=True,
                                auto_adjust=False, timeout=8)
        prices = history["Close"].dropna() if "Close" in history else []
        if len(prices):
            price = number(prices.iloc[-1])
            timestamp = prices.index[-1].to_pydatetime()
            if price and price > 0:
                if not timestamp.tzinfo:
                    timestamp = timestamp.replace(tzinfo=NY)
                return price, timestamp, "quote.yahoo_latest"
        raise ProviderError("error.yahoo_price")

    def _first_chain(self, ticker, now):
        key = (ticker, now.astimezone(NY).date())
        cached = self.cache.get(key)
        if cached and cached[0] > monotonic():
            return cached[1:]
        self.cache = {k: v for k, v in self.cache.items() if v[0] > monotonic()}
        symbol = ticker.replace(".", "-")
        handle = self.ticker_factory(symbol)
        first = self._request(handle.option_chain)
        try:
            listed = tuple(sorted({expiry for raw in handle.options if (expiry := parse_date(raw))}))
        except Exception as error:
            raise ProviderUnavailable("error.yahoo_expiries") from error
        if not listed or first.calls is None or first.puts is None:
            raise ProviderError("error.yahoo_chain")
        self.cache[key] = (monotonic() + self.options["cache_seconds"], handle, listed, {listed[0]: first})
        return self.cache[key][1:]

    def _index_quote(self, ticker, now):
        mark = self.marks.lookup(ticker, now)
        if mark:
            return mark.price, mark.at, f"quote.{mark.source}_{ticker.lower()}", (mark.price / mark.cash - 1) * 100
        cash_symbol, _ = SYMBOLS[ticker]
        anchor = anchor_for(now, market_session)
        if anchor:
            price = cash_close(cash_symbol, anchor)
            return price, anchor, f"quote.close_{ticker.lower()}", 0.0
        meta = chart(cash_symbol, "5m", "1d")["meta"]
        return number(meta["regularMarketPrice"]), quote_time(meta["regularMarketTime"]), "quote.yahoo", None

    def snapshot(self, ticker, now, coverage="near"):
        index = ticker in SYMBOLS
        upstream = {"SPX": "^SPX", "NDX": "^NDX"}.get(ticker, ticker)
        if index:
            self.marks.lookup(ticker, now)
        try:
            handle, listed, chains = self._first_chain(upstream, now)
        except (ProviderUnavailable, ProviderError):
            if not index:
                raise
            try:
                spot, stamp, label, change = self._index_quote(ticker, now)
                return ChainSnapshot(ticker, "yahoo", spot, stamp, datetime.now(UTC), label,
                                     warnings=(message("error.yahoo_index", ticker=ticker),), change_pct=change)
            except (OSError, ValueError, KeyError, TypeError, IndexError) as error:
                raise ProviderError("error.yahoo_index", ticker=ticker) from error
        date_here = now.astimezone(NY).date()
        dates = tuple(d for d in listed if d >= date_here and expiry_close(d) > now)
        if not dates:
            raise ProviderError("error.yahoo_future")
        first_chain = chains[listed[0]]
        if index:
            try:
                spot, quote_at, quote_label, change = self._index_quote(ticker, now)
            except (OSError, ValueError, KeyError, TypeError, IndexError):
                spot, quote_at, quote_label = self._quote(handle, first_chain, now)
                change = None
        else:
            spot, quote_at, quote_label = self._quote(handle, first_chain, now)
            change = None
        result = ChainSnapshot(ticker, "yahoo", spot, quote_at, datetime.now(UTC), quote_label, dates, change_pct=change)
        limit = self.options["max_expirations"]
        selected = dates[:1] if coverage == "near" else dates[:limit] if limit else dates
        warnings, loaded = [], []
        for expiry in selected:
            try:
                if expiry not in chains:
                    chains[expiry] = self._request(handle.option_chain, expiry.isoformat())
                chain = chains[expiry]
                if chain.calls is None or chain.puts is None:
                    raise ProviderError("error.chain_empty")
            except ProviderError:
                if expiry == selected[0]:
                    raise
                warnings.append(message("warning.yahoo_expiry", date=f"{expiry:%m-%d}"))
                break
            loaded.append(expiry)
            years = (expiry_close(expiry) - now).total_seconds() / YEAR_SECONDS
            for side, table in (("C", chain.calls), ("P", chain.puts)):
                rows = table.to_dict("records")
                seen = set()
                for row in rows:
                    identifier = row.get("contractSymbol")
                    if identifier and identifier in seen:
                        continue
                    if identifier:
                        seen.add(identifier)
                    if row.get("contractSize") not in {"REGULAR", None}:
                        continue
                    result.expected[expiry] += 1
                    result.add_activity(expiry, side, row.get("openInterest"), row.get("volume"))
                    gamma = number(row.get("gamma"))
                    strike, sigma = number(row.get("strike")), number(row.get("impliedVolatility"))
                    if gamma is None and strike and sigma:
                        gamma = black_scholes_gamma(spot, strike, sigma, years,
                                                   self.analysis["risk_free_rate"], self.analysis["dividend_yield"])
                    parsed = contract(expiry, strike, side, gamma, row.get("openInterest"), row.get("multiplier", 100))
                    if parsed:
                        result.contracts.append(parsed)
        if not result.contracts:
            raise ProviderError("error.yahoo_fields")
        result.loaded = tuple(loaded)
        result.warnings = tuple(warnings)
        return result
