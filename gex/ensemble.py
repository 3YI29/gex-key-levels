"""Python port of Wei's Pine script "Enhanced 50-Indicator Short-Term Ensemble Buy/Sell Counter".

Each of 50 short-term indicators is squashed to -100..+100, then weighted into a normalized index.
The index is scaled by its rolling 200-bar peak, smoothed with WMA(5) (``idx_wma``) and again with
WMA(5) (``idx_signal``, the Pine script's ``idx_ema``). Signals come from ``idx_wma`` crossing its
signal line on 1-minute bars, inside the trading session and outside the blackout window.

Indicator semantics follow TradingView's ``ta.*`` functions: RMA (Wilder) for ATR, RSI and DMI,
population standard deviation, and EMAs seeded with an SMA of their first ``length`` values.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import time
import math

import numpy as np


WEIGHTS = (1.5, 1.2, 1.5, 1.0, 1.0, 0.8, 1.2, 0.5, 1.0, 0.8,
           0.8, 1.0, 1.2, 1.0, 1.0, 1.0, 1.0, 2.0, 2.0, 1.5,
           1.5, 1.5, 1.5, 2.0, 1.2, 1.0, 1.2, 1.2, 1.2, 1.2,
           1.5, 1.5, 1.2, 1.2, 1.2, 1.0, 1.5, 1.2, 1.2, 1.2,
           1.2, 1.2, 1.2, 1.2, 1.2, 1.2, 1.0, 1.2, 1.2, 1.0)
EPS = 1e-5
NAN = float("nan")


# -- TradingView primitives ------------------------------------------------------------------------

def shift(x, n=1):
    out = np.full_like(x, np.nan, dtype=float)
    if n < len(x):
        out[n:] = x[:-n] if n else x
    return out


def nz(x, value=0.0):
    return np.where(np.isnan(x), value, x)


def rolling(x, n, fn):
    out = np.full(len(x), np.nan)
    for i in range(n - 1, len(x)):
        window = x[i - n + 1:i + 1]
        if not np.isnan(window).any():
            out[i] = fn(window)
    return out


def sma(x, n):
    return rolling(x, n, np.mean)


def total(x, n):
    return rolling(x, n, np.sum)


def stdev(x, n):
    return rolling(x, n, np.std)  # population, like ta.stdev


def highest(x, n):
    return rolling(x, n, np.max)


def lowest(x, n):
    return rolling(x, n, np.min)


def wma(x, n):
    weights = np.arange(1, n + 1, dtype=float)
    return rolling(x, n, lambda w: float(np.dot(w, weights) / weights.sum()))


def _smooth(x, n, alpha):
    """EMA/RMA seeded with the SMA of the first n valid values, as Pine does."""
    out = np.full(len(x), np.nan)
    start = None
    for i, value in enumerate(x):
        if np.isnan(value):
            if start is not None and i > 0:
                out[i] = out[i - 1]
            continue
        if start is None:
            start = i
        if i - start + 1 < n:
            continue
        if i - start + 1 == n:
            out[i] = np.nanmean(x[start:i + 1])
        else:
            out[i] = alpha * value + (1 - alpha) * out[i - 1]
    return out


def ema(x, n):
    return _smooth(x, n, 2 / (n + 1))


def rma(x, n):
    return _smooth(x, n, 1 / n)


def hma(x, n):
    return wma(2 * wma(x, n // 2) - wma(x, n), int(math.floor(math.sqrt(n))))


def true_range(high, low, close):
    previous = shift(close)
    tr = np.maximum(high - low, np.maximum(np.abs(high - previous), np.abs(low - previous)))
    tr[0] = high[0] - low[0]
    return tr


def atr(high, low, close, n):
    return rma(true_range(high, low, close), n)


def rsi(x, n):
    change = x - shift(x)
    up = rma(np.where(change > 0, change, 0.0) * np.where(np.isnan(change), np.nan, 1), n)
    down = rma(np.where(change < 0, -change, 0.0) * np.where(np.isnan(change), np.nan, 1), n)
    with np.errstate(divide="ignore", invalid="ignore"):
        value = np.where(down == 0, 100.0, np.where(up == 0, 0.0, 100 - 100 / (1 + up / down)))
    return np.where(np.isnan(up) | np.isnan(down), np.nan, value)


def stoch(source, high, low, n):
    hh, ll = highest(high, n), lowest(low, n)
    with np.errstate(divide="ignore", invalid="ignore"):
        return np.where(hh - ll == 0, np.nan, 100 * (source - ll) / (hh - ll))


def linreg(x, n, offset=0):
    def fit(window):
        index = np.arange(n, dtype=float)
        slope, intercept = np.polyfit(index, window, 1)
        return intercept + slope * (n - 1 - offset)
    return rolling(x, n, fit)


def supertrend(high, low, close, factor, period):
    a = atr(high, low, close, period)
    mid = (high + low) / 2
    line, direction = np.full(len(close), np.nan), np.full(len(close), np.nan)
    upper_prev = lower_prev = None
    prev_line = None
    for i in range(len(close)):
        if np.isnan(a[i]):
            continue
        upper, lower = mid[i] + factor * a[i], mid[i] - factor * a[i]
        if lower_prev is not None:
            lower = lower if lower > lower_prev or close[i - 1] < lower_prev else lower_prev
            upper = upper if upper < upper_prev or close[i - 1] > upper_prev else upper_prev
        if prev_line is None:
            d = 1
        elif prev_line == upper_prev:
            d = -1 if close[i] > upper else 1
        else:
            d = 1 if close[i] < lower else -1
        line[i] = lower if d == -1 else upper
        direction[i] = d
        lower_prev, upper_prev, prev_line = lower, upper, line[i]
    return line, direction


def tanh100(x):
    return np.tanh(x) * 100


def clamp100(x):
    return np.clip(x, -100, 100)


# -- inputs ----------------------------------------------------------------------------------------

@dataclass
class Bars:
    """One-minute OHLCV bars, oldest first; ``times`` are timezone-aware New York datetimes."""
    times: list
    open: np.ndarray
    high: np.ndarray
    low: np.ndarray
    close: np.ndarray
    volume: np.ndarray

    @classmethod
    def from_rows(cls, rows):
        rows = sorted(rows, key=lambda row: row[0])
        times = [row[0] for row in rows]
        columns = np.array([row[1:6] for row in rows], dtype=float).T if rows else np.zeros((5, 0))
        return cls(times, *columns)

    def __len__(self):
        return len(self.times)


# -- the 50 features -------------------------------------------------------------------------------

def features(b):
    o, h, l, c, v = b.open, b.high, b.low, b.close, b.volume
    n = len(c)
    atr14 = atr(h, l, c, 14)
    src = c
    hl2, hlc3, ohlc4 = (h + l) / 2, (h + l + c) / 3, (o + h + l + c) / 4
    rsi14 = rsi(c, 14)
    f = {}

    # f1 Ehlers Voss predictive filter on a band-pass of WMA(5)
    wma_p = wma(src, 5)
    alpha = 4.0 * math.asin(1.0) / 20
    gamma = math.cos(alpha * .25)
    delta = 1.0 / gamma - math.sqrt(1.0 / gamma ** 2 - 1.0)
    bp, voss = np.zeros(n), np.zeros(n)
    for i in range(n):
        s0 = wma_p[i]
        if np.isnan(s0):
            continue
        s2 = wma_p[i - 2] if i >= 2 and not np.isnan(wma_p[i - 2]) else (wma_p[i - 1] if i >= 1 and not np.isnan(wma_p[i - 1]) else s0)
        whiten = .5 * (s0 - s2)
        bp[i] = (1 - delta) * whiten + math.cos(alpha) * (1 + delta) * (bp[i - 1] if i else 0) - delta * (bp[i - 2] if i > 1 else 0)
        e = sum(voss[i - k] * (10 - k) / 9 for k in range(1, 10) if i - k >= 0)
        voss[i] = 6.0 * bp[i] - e
    voss_diff = np.where(np.isnan(wma_p), np.nan, voss - bp)
    f[1] = tanh100(voss_diff / (stdev(voss_diff, 50) + EPS))

    # f2 signed volume ratio
    f[2] = tanh100(ema(np.sign(c - o) * v, 8) / (ema(v, 8) + EPS) * 2.0)

    # f3 Kalman filter around price
    vol = atr(h, l, c, 20)
    est, p_err = np.full(n, np.nan), 1.0
    k_est = None
    for i in range(n):
        if k_est is None:
            k_est = src[i]
        if np.isnan(vol[i]):
            est[i] = k_est
            continue
        r, q = vol[i] ** 2, (.1 * vol[i]) ** 2
        predicted = p_err + q
        gain = predicted / (predicted + r)
        k_est += gain * (src[i] - k_est)
        p_err = (1 - gain) * predicted
        est[i] = k_est
    f[3] = tanh100((src - est) / (vol + EPS))

    st_val, _ = supertrend(h, l, c, 3, 10)
    f[4] = tanh100((src - st_val) / (atr14 + EPS))

    # f5 rational quadratic kernel, lookback 8, relative weight 8, 26 bars
    weights = np.array([(1 + i ** 2 / (2 * 8 * 8 ** 2)) ** -8 for i in range(26)])
    kernel = rolling(src, 26, lambda w: float(np.dot(w[::-1], weights) / weights.sum()))
    f[5] = tanh100((ohlc4 - kernel) / (atr14 + EPS))

    obv = np.cumsum(np.sign(nz(c - shift(c))) * v)
    obv_diff = obv - ema(obv, 14)
    f[6] = tanh100(obv_diff / (stdev(obv_diff, 50) + EPS))

    hh10, ll10 = highest(h, 10), lowest(l, 10)
    smi_rel = ema(ema(c - (hh10 + ll10) / 2, 3), 3)
    smi_rng = ema(ema(hh10 - ll10, 3), 3)
    with np.errstate(divide="ignore", invalid="ignore"):
        f[7] = np.where(smi_rng != 0, clamp100(200 * smi_rel / smi_rng), 0)

    tr = true_range(h, l, c)
    with np.errstate(divide="ignore", invalid="ignore"):
        ci = 100 * np.log10(total(tr, 14) / (highest(h, 14) - lowest(l, 14))) / math.log10(14)
    ci_trend = np.clip((61.8 - nz(ci, 50)) / (61.8 - 38.2), .25, 1.0)
    f[8] = np.tanh((rsi14 - 50) / 5) * 100 * ci_trend

    zlema = ema(c + (c - np.where(np.isnan(shift(c, 4)), c, shift(c, 4))), 10)
    f[9] = tanh100((c - zlema) / (atr14 * .5 + EPS))

    f[10] = ott_feature(h, l, c, atr14)

    ssp, _ = supertrend(h, l, c, 4, 10)
    f[11] = tanh100(((c - st_val) + (c - ssp)) / 2 / (atr14 + EPS))

    srsi_k = sma(stoch(rsi14, rsi14, rsi14, 14), 3)
    srsi_d = sma(srsi_k, 3)
    f[12] = ((srsi_k + srsi_d) / 2 - 50) * 2

    f[13] = clamp100((rsi(c, 2) - 50) * 2)
    f[14] = cmo(c, 5)
    f[15] = tanh100(tsi(c, 5, 10) * 2.5)
    macd_line = ema(c, 5) - ema(c, 13)
    hist = macd_line - ema(macd_line, 4)
    f[16] = tanh100(hist / (stdev(hist, 50) + EPS))
    er = ema(c, 13)
    f[17] = tanh100(((h - er) + (l - er)) / (atr14 * 1.5 + EPS))
    f[18] = (sma(stoch(c, h, l, 5), 3) - 50) * 2
    f[19] = (connors_rsi(c) - 50) * 2
    f[20] = tanh100((c - sma(c, 10)) / (stdev(c, 10) * 1.5 + EPS))
    session_vwap = vwap_by_day(b.times, hlc3, v)
    f[21] = tanh100((c - np.where(np.isnan(session_vwap), c, session_vwap)) / (atr14 + EPS))
    with np.errstate(divide="ignore", invalid="ignore"):
        body = np.where(h - l > 0, (c - o) / (h - l), 0.0)
    f[22] = tanh100(ema(body, 3) * 3)
    efi = ema((c - shift(c)) * v, 2)
    f[23] = tanh100(efi / (stdev(efi, 50) + EPS))
    hma9 = hma(c, 9)
    f[24] = tanh100((hma9 - shift(hma9)) / (atr14 * .3 + EPS))
    vwma8 = total(c * v, 8) / total(v, 8)
    f[25] = tanh100((c - vwma8) / (atr14 * .5 + EPS))
    vpt = np.cumsum(nz(v * (c - shift(c)) / shift(c)))
    vpt_diff = vpt - ema(vpt, 8)
    f[26] = tanh100(vpt_diff / (stdev(vpt_diff, 50) + EPS))
    rv = v / (sma(v, 20) + EPS)
    f[27] = tanh100(ema(np.sign(c - o) * rv, 3) * .8)
    f[28] = tanh100((c - ema(c, 10)) / (atr(h, l, c, 10) * .8 + EPS))
    f[29] = tanh100((c - linreg(c, 10, 0)) / (stdev(c, 10) + EPS))
    ha_o = np.zeros(n)
    for i in range(n):
        ha_o[i] = (o[i] + c[i]) / 2 if i == 0 else (ha_o[i - 1] + ohlc4[i - 1]) / 2
    f[30] = tanh100(ema(ohlc4 - ha_o, 3) / (atr14 * .5 + EPS))
    hh7, ll7 = highest(h, 7), lowest(l, 7)
    with np.errstate(divide="ignore", invalid="ignore"):
        wpr = 100 * (c - hh7) / (hh7 - ll7)
    f[31] = (wpr + 50) * 2
    f[32] = fisher_feature(h, l, hl2)
    f[33] = (mfi(hlc3, v, 10) - 50) * 2
    f[34] = tanh100((c - day_open(b.times, o)) / (atr14 * 2 + EPS))
    fast_st, _ = supertrend(h, l, c, 1.5, 7)
    f[35] = tanh100((src - fast_st) / (atr14 * .75 + EPS))
    f[36] = tanh100((sma(hl2, 3) - sma(hl2, 10)) / (atr14 + EPS))
    f[37] = clamp100((rsi(c, 5) - 50) * 2)
    f[38] = tanh100(cci(hlc3, 10) / 150)
    roc3 = 100 * (c - shift(c, 3)) / shift(c, 3)
    f[39] = tanh100(roc3 / (stdev(roc3, 50) + EPS))
    f[40] = tanh100((c - ema(c, 5)) / (atr14 * .5 + EPS))
    f[41] = tanh100((ema(c, 5) - ema(c, 13)) / (atr14 + EPS))
    f[42] = tanh100((c - sma(c, 20)) / (stdev(c, 20) * 1.5 + EPS))
    dc_rng = np.maximum(hh10 - ll10, atr14)
    f[43] = clamp100((c - (hh10 + ll10) / 2) / (dc_rng / 2) * 100)
    with np.errstate(divide="ignore", invalid="ignore"):
        mfm = np.where(h - l > 0, ((c - l) - (h - c)) / (h - l), 0.0)
    f[44] = tanh100(ema(mfm, 5) * 4)
    f[45] = tanh100((c - shift(c, 5)) / (atr14 * 2 + EPS))
    plus, minus = dmi(h, l, c, 7)
    f[46] = tanh100((plus - minus) / 20)
    obv5 = obv - ema(obv, 5)
    f[47] = tanh100(obv5 / (stdev(obv5, 50) + EPS))
    f[48] = tanh100((linreg(c, 10, 0) - linreg(c, 10, 1)) / (atr14 * .2 + EPS))
    sqm = linreg(c - ((highest(h, 20) + lowest(l, 20)) / 2 + sma(c, 20)) / 2, 20, 0)
    f[49] = tanh100(sqm / (atr14 + EPS))
    f[50] = total(np.sign(c - shift(c)), 5) / 5 * 100
    return np.vstack([f[i] for i in range(1, 51)])


def cmo(x, n):
    change = x - shift(x)
    up = total(np.where(change > 0, change, 0.0), n)
    down = total(np.where(change < 0, -change, 0.0), n)
    with np.errstate(divide="ignore", invalid="ignore"):
        return np.where(up + down == 0, 0.0, 100 * (up - down) / (up + down))


def tsi(x, short, long):
    pc = x - shift(x)
    with np.errstate(divide="ignore", invalid="ignore"):
        return ema(ema(pc, long), short) / ema(ema(np.abs(pc), long), short)


def connors_rsi(c):
    streak = np.zeros(len(c))
    for i in range(1, len(c)):
        if c[i] > c[i - 1]:
            streak[i] = streak[i - 1] + 1 if streak[i - 1] > 0 else 1
        elif c[i] < c[i - 1]:
            streak[i] = streak[i - 1] - 1 if streak[i - 1] < 0 else -1
    roc1 = 100 * (c - shift(c)) / shift(c)
    rank = np.full(len(c), np.nan)
    for i in range(100, len(c)):
        past = roc1[i - 100:i]
        if not np.isnan(past).any() and not np.isnan(roc1[i]):
            rank[i] = 100 * np.sum(past <= roc1[i]) / 100
    return (rsi(c, 3) + rsi(streak, 2) + rank) / 3


def cci(x, n):
    mean = sma(x, n)
    deviation = rolling(x, n, lambda w: float(np.mean(np.abs(w - w.mean()))))
    with np.errstate(divide="ignore", invalid="ignore"):
        return (x - mean) / (.015 * deviation)


def mfi(x, v, n):
    change = x - shift(x)
    flow = x * v
    up = total(np.where(change > 0, flow, 0.0), n)
    down = total(np.where(change < 0, flow, 0.0), n)
    with np.errstate(divide="ignore", invalid="ignore"):
        return np.where(down == 0, 100.0, 100 - 100 / (1 + up / down))


def dmi(h, l, c, n):
    up, down = h - shift(h), shift(l) - l
    plus_dm = np.where((up > down) & (up > 0), up, 0.0)
    minus_dm = np.where((down > up) & (down > 0), down, 0.0)
    tr = rma(true_range(h, l, c), n)
    with np.errstate(divide="ignore", invalid="ignore"):
        return 100 * rma(plus_dm, n) / tr, 100 * rma(minus_dm, n) / tr


def vwap_by_day(times, price, v):
    out, day, pv, vol = np.full(len(price), np.nan), None, 0.0, 0.0
    for i, moment in enumerate(times):
        if moment.date() != day:
            day, pv, vol = moment.date(), 0.0, 0.0
        pv += price[i] * v[i]
        vol += v[i]
        out[i] = pv / vol if vol else np.nan
    return out


def day_open(times, o):
    """The day's 9:30 open once the session has started; before that, the day's first bar."""
    out, day, first, regular = np.full(len(o), np.nan), None, NAN, None
    for i, moment in enumerate(times):
        if moment.date() != day:
            day, first, regular = moment.date(), o[i], None
        if regular is None and moment.time() >= time(9, 30):
            regular = o[i]
        out[i] = regular if regular is not None else first
    return out


def ott_feature(h, l, c, atr14):
    n = len(c)
    percent = 100 * .5 * np.where(np.isnan(atr14), h - l, atr14) / c

    def var_func(s, length):
        valpha = 2 / (length + 1)
        up = np.where(s > shift(s), s - shift(s), 0.0)
        down = np.where(s < shift(s), shift(s) - s, 0.0)
        su, sd = total(up, 9), total(down, 9)
        with np.errstate(divide="ignore", invalid="ignore"):
            cmo_v = nz((su - sd) / (su + sd))
        out = np.zeros(n)
        for i in range(n):
            value = s[i] if not np.isnan(s[i]) else 0.0
            out[i] = valpha * abs(cmo_v[i]) * value + (1 - valpha * abs(cmo_v[i])) * (out[i - 1] if i else 0.0)
        return out

    def ott(ma):
        long_stop, short_stop, result = np.zeros(n), np.zeros(n), np.zeros(n)
        direction = 1
        for i in range(n):
            fark = ma[i] * percent[i] * .01 if not np.isnan(percent[i]) else 0.0
            ls, ss = ma[i] - fark, ma[i] + fark
            if i:
                ls = max(ls, long_stop[i - 1]) if ma[i] > long_stop[i - 1] else ls
                ss = min(ss, short_stop[i - 1]) if ma[i] < short_stop[i - 1] else ss
                if direction == -1 and ma[i] > short_stop[i - 1]:
                    direction = 1
                elif direction == 1 and ma[i] < long_stop[i - 1]:
                    direction = -1
            long_stop[i], short_stop[i] = ls, ss
            mt = ls if direction == 1 else ss
            pct = percent[i] if not np.isnan(percent[i]) else 0.0
            result[i] = mt * (200 + pct) / 200 if ma[i] > mt else mt * (200 - pct) / 200
        return result

    hott = ott(var_func(highest(h, 10), 2))
    lott = ott(var_func(lowest(l, 10), 2))
    mid = (shift(hott, 2) + shift(lott, 2)) / 2
    return tanh100((c - mid) / (atr14 + EPS))


def fisher_feature(h, l, hl2):
    hi9, lo9 = highest(h, 9), lowest(l, 9)
    out = np.full(len(h), np.nan)
    value = 0.0
    for i in range(len(h)):
        if np.isnan(hi9[i]):
            continue
        rng = hi9[i] - lo9[i]
        raw = 2 * ((hl2[i] - lo9[i]) / rng - .5) if rng else 0.0
        value = float(np.clip(.33 * raw + .67 * value, -.999, .999))
        fisher = .5 * math.log((1 + value) / (1 - value))
        out[i] = math.tanh(fisher / .6) * 100
    return out


# -- index and signals -----------------------------------------------------------------------------

@dataclass
class Index:
    times: list
    norm: np.ndarray        # weighted average of the 50 features, -100..100
    scaled: np.ndarray      # norm divided by its rolling 200-bar peak, -100..100
    line: np.ndarray        # idx_wma = WMA5(scaled)
    signal: np.ndarray      # WMA5(idx_wma)
    buy_count: np.ndarray
    sell_count: np.ndarray


def index(b, peak_bars=200):
    f = features(b)
    weights = np.array(WEIGHTS)[:, None]
    norm = (nz(f) * weights).sum(axis=0) / weights.sum()
    peak = np.array([np.max(np.abs(norm[max(0, i - peak_bars + 1):i + 1])) for i in range(len(norm))])
    with np.errstate(divide="ignore", invalid="ignore"):
        scaled = np.where(peak > 0, norm / peak * 100, 0.0)
    line = wma(scaled, 5)
    return Index(b.times, norm, scaled, line, wma(line, 5), (f > 0).sum(axis=0), (f < 0).sum(axis=0))


def in_window(moment, start, end):
    return start <= moment.time() < end


def crosses(idx, session=(time(9), time(16)), blackout=(time(12), time(15, 30)), mode="cross"):
    """Bar indexes where a long or short trigger fires, on closed bars inside the allowed hours.

    mode "cross": idx_wma crosses its signal line (Wei's rule).
    mode "zone":  the Pine script's labels, entering zone +1 (above the signal and above 0) or -1.
    """
    up, down = [], []
    pos = 0
    for i in range(1, len(idx.line)):
        a, b, a0, b0 = idx.line[i], idx.signal[i], idx.line[i - 1], idx.signal[i - 1]
        if np.isnan(a) or np.isnan(b) or np.isnan(a0) or np.isnan(b0):
            continue
        moment = idx.times[i]
        allowed = in_window(moment, *session) and not (blackout and in_window(moment, *blackout))
        if mode == "zone":
            zone = 1 if a >= b and a > 0 else -1 if a < b and a < 0 else 0
            if allowed:
                if zone == 1 and pos != 1:
                    up.append(i)
                elif zone == -1 and pos != -1:
                    down.append(i)
                pos = zone
        elif allowed:
            if a0 <= b0 and a > b:
                up.append(i)
            elif a0 >= b0 and a < b:
                down.append(i)
    return up, down
