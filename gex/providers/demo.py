from collections import Counter
from datetime import timedelta
import hashlib
import math

from .base import OptionChainProvider
from ..model import NY, ChainSnapshot, OptionContract, expiry_close, market_session


class DemoProvider(OptionChainProvider):
    def snapshot(self, ticker, now, coverage="near"):
        seed = int.from_bytes(hashlib.sha256(ticker.encode()).digest()[:4], "big")
        prices = {"SPY": 610, "QQQ": 520, "SMH": 265, "MU": 145, "NVDA": 155, "SPX": 6100, "NDX": 22500}
        center = prices.get(ticker, 45 + seed % 230)
        step = 50 if center > 10000 else 10 if center > 2000 else max(1, round(center / 220))
        spot = round(center + ((seed % 9) - 4) * step * .3, 2)
        day = now.astimezone(NY).date()
        dates = []
        offset = int(ticker in {"SMH", "MU"})
        while len(dates) < 4:
            expiry = day + timedelta(days=offset)
            if market_session(expiry) and now < expiry_close(expiry):
                dates.append(expiry)
            offset += 1
        selected = tuple(dates[:1] if coverage == "near" else dates)
        items = []
        for horizon, expiry in enumerate(selected, 1):
            for index in range(-35, 36):
                strike = center + index * step
                modifier = index + (seed % 5) - 2
                gamma = .017 * math.exp(-index**2 / 170) / math.sqrt(horizon)
                for side in ("C", "P"):
                    wing = max(0, modifier if side == "C" else -modifier)
                    oi = horizon * (100 + wing**2 * (9 + seed % 4))
                    items.append(OptionContract(expiry, strike, side, gamma, oi))
        snapshot = ChainSnapshot(ticker, "demo", spot, None, now, "quote.demo", tuple(dates), selected,
                                 items, Counter(item.expiry for item in items))
        for item in items:
            snapshot.add_activity(item.expiry, item.side, item.open_interest, item.open_interest // 12)
        return snapshot
