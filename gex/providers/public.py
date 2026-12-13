"""Option chains from the Public.com Trading API (https://public.com/api/docs).

Needs a personal API secret key from public.com > Settings > API. The key is read from the
PUBLIC_API_SECRET_KEY environment variable, or from ``public.secret_key`` in the user's
``~/.gex_key_levels/config.json``. It is never written to the repository.

Quotes, bids, asks and IV are real-time. Open interest is the OCC figure published once per
trading day, so it changes overnight regardless of the data source.
"""
from __future__ import annotations

from datetime import UTC, datetime, time as hour, timedelta
from threading import Lock
from time import monotonic, sleep
import os
import re

from .base import OptionChainProvider, ProviderError, ProviderUnavailable
from ..i18n import message
from ..index_futures import IndexMarks, SYMBOLS
from ..model import (
    NY, YEAR_SECONDS, ChainSnapshot, black_scholes_gamma, contract, expiry_close,
    market_session, number, parse_date, quote_time,
)

BASE_URL = "https://api.public.com"
SECRET_ENV = "PUBLIC_API_SECRET_KEY"
ACCOUNT_ENV = "PUBLIC_API_ACCOUNT_ID"
FRESH = timedelta(minutes=15)
FALLBACK_SECONDS = 60
OSI = re.compile(r"^(?P<root>[A-Z0-9.]+?)\s*(?P<date>\d{6})(?P<side>[CP])(?P<strike>\d{8})$")


class PublicProvider(OptionChainProvider):
    """Real-time option chains via Public.com's official REST API."""

    def __init__(self, options, analysis, session=None, cache_dir=None, fallback_quote=None):
        self.options = options
        self.analysis = analysis
        self.secret = (os.environ.get(SECRET_ENV) or options.get("secret_key") or "").strip()
        if not self.secret:
            raise ProviderUnavailable("error.public_key")
        self.account_id = (os.environ.get(ACCOUNT_ENV) or options.get("account_id") or "").strip() or None
        if session is None:
            from requests import Session
            session = Session()
            session.headers["User-Agent"] = "gex-key-levels"
        self.session = session
        self.token = None
        self.token_expires = 0.0
        self.expirations = {}
        self.last_request = None
        self.rate_limited_until = 0.0
        self._lock = Lock()
        self.marks = IndexMarks(market_session, cache_dir) if cache_dir else None
        self.fallback_quote = fallback_quote or yahoo_quote
        self.fallbacks = {}

    # -- transport -----------------------------------------------------------------------------

    def close(self):
        self.session.close()

    def clear_rate_limit(self):
        with self._lock:
            self.rate_limited_until = 0.0

    def _pace(self):
        if self.last_request is not None:
            remaining = self.options["request_interval_seconds"] - (monotonic() - self.last_request)
            if remaining > 0:
                sleep(remaining)
        self.last_request = monotonic()

    def _send(self, method, path, body=None, auth=True):
        self._pace()
        headers = {"Content-Type": "application/json"}
        if auth:
            headers["Authorization"] = f"Bearer {self.token}"
        try:
            response = self.session.request(method, BASE_URL + path, json=body, headers=headers,
                                            timeout=self.options["timeout_seconds"])
        except Exception as error:
            raise ProviderError("error.public_unavailable") from error
        if response.status_code == 429:
            self.rate_limited_until = monotonic() + 60
            raise ProviderUnavailable("error.public_rate")
        return response

    def _authorize(self):
        if self.token and monotonic() < self.token_expires:
            return
        validity = self.options["token_validity_minutes"]
        response = self._send("POST", "/userapiauthservice/personal/access-tokens",
                              {"secret": self.secret, "validityInMinutes": validity}, auth=False)
        token = response.json().get("accessToken") if response.ok else None
        if not token:
            self.token = None
            raise ProviderUnavailable("error.public_auth")
        self.token = token
        # Renew a minute early so a long refresh never runs on an expiring token.
        self.token_expires = monotonic() + max(60, validity * 60 - 60)

    def _call(self, method, path, body=None):
        with self._lock:
            if monotonic() < self.rate_limited_until:
                raise ProviderUnavailable("error.public_rate")
            self._authorize()
            response = self._send(method, path, body)
            if response.status_code in (401, 403):
                self.token = None
                self._authorize()
                response = self._send(method, path, body)
            if response.status_code in (401, 403):
                raise ProviderUnavailable("error.public_auth")
            if response.status_code in (400, 404):
                raise ProviderError("error.public_chain")
            if not response.ok:
                raise ProviderError("error.public_unavailable")
            try:
                return response.json()
            except ValueError as error:
                raise ProviderError("error.public_unavailable") from error

    def _account(self):
        if self.account_id:
            return self.account_id
        accounts = self._call("GET", "/userapigateway/trading/account").get("accounts") or []
        preferred = [a for a in accounts if a.get("accountType") == "BROKERAGE"] or accounts
        if not preferred or not preferred[0].get("accountId"):
            raise ProviderUnavailable("error.public_account")
        self.account_id = preferred[0]["accountId"]
        return self.account_id

    # -- data ----------------------------------------------------------------------------------

    @staticmethod
    def _instrument(ticker):
        return {"symbol": ticker, "type": "INDEX" if ticker in SYMBOLS else "EQUITY"}

    def _listed(self, ticker, now):
        key = (ticker, now.astimezone(NY).date())
        if key not in self.expirations:
            self.expirations = {k: v for k, v in self.expirations.items() if k[1] == key[1]}
            payload = self._call("POST", f"/userapigateway/marketdata/{self._account()}/option-expirations",
                                 {"instrument": self._instrument(ticker)})
            listed = tuple(sorted({d for raw in payload.get("expirations") or () if (d := parse_date(raw))}))
            if not listed:
                raise ProviderError("error.public_chain")
            self.expirations[key] = listed
        return self.expirations[key]

    def _quote(self, ticker, now):
        if self.marks is not None and ticker in SYMBOLS:
            try:
                mark = self.marks.lookup(ticker, now)
            except (OSError, ValueError, KeyError, TypeError, IndexError):
                mark = None
            if mark:
                return mark.price, mark.at, f"quote.{mark.source}_{ticker.lower()}", (mark.price / mark.cash - 1) * 100
        payload = self._call("POST", f"/userapigateway/marketdata/{self._account()}/quotes",
                             {"instruments": [self._instrument(ticker)]})
        found = None
        for row in payload.get("quotes") or ():
            if (row.get("instrument") or {}).get("symbol") != ticker or row.get("outcome") not in (None, "SUCCESS"):
                continue
            price, stamp = number(row.get("last")), quote_time(row.get("lastTimestamp"))
            bid, ask = number(row.get("bid")), number(row.get("ask"))
            recent = now.astimezone(NY)
            extended = not (hour(9, 30) <= recent.time() < hour(16))
            if (not price or price <= 0 or extended) and bid and ask and 0 < bid <= ask:
                # Outside regular hours the midpoint tracks the extended session better than a stale last.
                price, stamp = (bid + ask) / 2, quote_time(row.get("bidTimestamp")) or stamp
            if price and price > 0:
                found = price, stamp, "quote.public", None
                break
        if found and not stale(found[1], now):
            return found
        # Public sometimes serves a quote frozen hours earlier (seen after the close: a 4 AM
        # premarket bid/ask at 8 PM). Its price would misplace every level, so use a fresher one.
        backup = self._fallback(ticker, now)
        if backup and (not found or not found[1] or (backup[1] and backup[1] > found[1])):
            return backup[0], backup[1], "quote.public_stale_yahoo", None
        if found:
            return found[0], found[1], "quote.public_stale", None
        raise ProviderError("error.public_price")

    # -- minute bars, option quotes and orders (used by the auto-trader) ------------------------------

    def minute_bars(self, ticker):
        """Today's one-minute bars, premarket included, as (time, open, high, low, close, volume)."""
        payload = self._call("GET", f"/userapigateway/historicdata/EQUITY/{ticker}/DAY/ONE_MINUTE")
        rows = []
        for part in ("preMarket", "regularMarket"):
            for bar in (payload.get(part) or {}).get("bars") or ():
                values = [number(bar.get(key)) for key in ("open", "high", "low", "close")]
                if None in values:
                    continue
                rows.append((datetime.fromisoformat(bar["timestamp"]).astimezone(NY), *values,
                             number(bar.get("volume")) or 0.0))
        return rows

    def option_minute_bars(self, contract):
        """Today's one-minute bars of one option contract, as (time, open, high, low, close, volume)."""
        payload = self._call("GET", f"/userapigateway/historicdata/OPTION/{contract}/DAY/ONE_MINUTE")
        rows = []
        for bar in (payload.get("regularMarket") or {}).get("bars") or ():
            values = [number(bar.get(key)) for key in ("open", "high", "low", "close")]
            if None not in values:
                rows.append((datetime.fromisoformat(bar["timestamp"]).astimezone(NY), *values,
                             number(bar.get("volume")) or 0.0))
        return rows

    def option_quotes(self, ticker, expiry):
        """Every standard contract of one expiry with its bid and ask."""
        chain = self._chain(ticker, expiry)
        rows = []
        for side, items in (("C", chain.get("calls") or ()), ("P", chain.get("puts") or ())):
            for row in items:
                symbol = (row.get("instrument") or {}).get("symbol")
                if not self._standard(symbol, ticker):
                    continue
                strike = number((row.get("optionDetails") or {}).get("strikePrice"))
                if strike is None and symbol and (match := OSI.match(symbol.upper())):
                    strike = int(match["strike"]) / 1000
                rows.append({"symbol": symbol, "side": side, "strike": strike, "expiry": expiry,
                             "bid": number(row.get("bid")), "ask": number(row.get("ask"))})
        return rows

    def trading_call(self, method, path, body=None):
        """A trading request; returns (status code, parsed JSON or text). Never retried with new ids."""
        url = f"/userapigateway/trading/{self._account()}{path}"
        with self._lock:
            self._authorize()
            response = self._send(method, url, body)
            if response.status_code in (401, 403):
                self.token = None
                self._authorize()
                response = self._send(method, url, body)
        try:
            payload = response.json()
        except ValueError:
            payload = getattr(response, "text", "")
        return response.status_code, payload

    def _fallback(self, ticker, now):
        cached = self.fallbacks.get(ticker)
        if cached and monotonic() - cached[0] < FALLBACK_SECONDS:
            return cached[1]
        try:
            quote = self.fallback_quote(ticker, now)
        except Exception:  # the backup source is best effort; the Public quote is still shown
            quote = None
        self.fallbacks[ticker] = monotonic(), quote
        return quote

    def _chain(self, ticker, expiry):
        return self._call("POST", f"/userapigateway/marketdata/{self._account()}/option-chain",
                          {"instrument": self._instrument(ticker), "expirationDate": expiry.isoformat()})

    @staticmethod
    def _standard(symbol, ticker):
        """Skip adjusted deliverables (e.g. SPY1) the way Yahoo's REGULAR filter does."""
        match = OSI.match((symbol or "").upper())
        if not match:
            return True
        root = match["root"].replace(".", "")
        base = ticker.replace(".", "")
        return root in {base, base + "W", base[:-1] + "P"} if ticker in SYMBOLS else root == base

    def snapshot(self, ticker, now, coverage="near"):
        listed = self._listed(ticker, now)
        date_here = now.astimezone(NY).date()
        dates = tuple(d for d in listed if d >= date_here and expiry_close(d) > now)
        if not dates:
            raise ProviderError("error.public_future")
        spot, quote_at, quote_label, change = self._quote(ticker, now)
        result = ChainSnapshot(ticker, "public", spot, quote_at, datetime.now(UTC), quote_label, dates,
                               change_pct=change)
        limit = self.options["max_expirations"]
        selected = dates[:1] if coverage == "near" else dates[:limit] if limit else dates
        use_greeks = self.options["use_public_gamma"]
        warnings, loaded = [], []
        for expiry in selected:
            try:
                chain = self._chain(ticker, expiry)
            except ProviderError:
                if expiry == selected[0]:
                    raise
                warnings.append(message("warning.public_expiry", date=f"{expiry:%m-%d}"))
                break
            loaded.append(expiry)
            years = (expiry_close(expiry) - now).total_seconds() / YEAR_SECONDS
            for side, rows in (("C", chain.get("calls") or ()), ("P", chain.get("puts") or ())):
                seen = set()
                for row in rows:
                    identifier = (row.get("instrument") or {}).get("symbol")
                    if identifier in seen or not self._standard(identifier, ticker):
                        continue
                    if identifier:
                        seen.add(identifier)
                    details = row.get("optionDetails") or {}
                    greeks = details.get("greeks") or {}
                    strike = number(details.get("strikePrice"))
                    if strike is None and identifier and (match := OSI.match(identifier.upper())):
                        strike = int(match["strike"]) / 1000
                    result.expected[expiry] += 1
                    result.add_activity(expiry, side, row.get("openInterest"), row.get("volume"))
                    sigma = number(greeks.get("impliedVolatility"))
                    if sigma and sigma > 5:
                        sigma /= 100  # tolerate IV reported in percent
                    gamma = number(greeks.get("gamma")) if use_greeks else None
                    if gamma is None and strike and sigma:
                        gamma = black_scholes_gamma(spot, strike, sigma, years,
                                                   self.analysis["risk_free_rate"], self.analysis["dividend_yield"])
                    parsed = contract(expiry, strike, side, gamma, row.get("openInterest"), 100, sigma)
                    if parsed:
                        result.contracts.append(parsed)
        if not result.contracts:
            raise ProviderError("error.public_fields")
        result.loaded = tuple(loaded)
        result.warnings = tuple(warnings)
        return result


def last_close(now):
    """The most recent regular-session close at or before ``now``."""
    day = now.astimezone(NY).date()
    for back in range(10):
        hours = market_session(day - timedelta(days=back))
        if hours and hours[1] <= now:
            return hours[1]
    return None


def stale(stamp, now):
    """A quote is stale when it is over 15 minutes old and older than the last regular close.

    In the session that means anything 15 minutes behind. Overnight and on weekends, any quote
    from after the last close (the extended session) still counts as current.
    """
    if stamp is None:
        return True
    if now - stamp <= FRESH:
        return False
    hours = market_session(now.astimezone(NY).date())
    if hours and hours[0] <= now <= hours[1]:
        return True
    close = last_close(now)
    return close is None or stamp < close


def yahoo_quote(ticker, now):
    """Yahoo's newest price for ``ticker`` (regular, premarket or after hours), or None."""
    import yfinance as yf
    info = yf.Ticker(ticker).info
    best = None
    for price_key, time_key in (("regularMarketPrice", "regularMarketTime"), ("preMarketPrice", "preMarketTime"),
                                ("postMarketPrice", "postMarketTime")):
        price, stamp = number(info.get(price_key)), quote_time(info.get(time_key))
        if price and price > 0 and stamp and (best is None or stamp > best[1]):
            best = price, stamp
    return best
