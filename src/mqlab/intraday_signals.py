"""Combinable indicators evaluated only after the tape has advanced to a completed window."""
from __future__ import annotations

from math import copysign

import pandas as pd


def sign(value):
    return int(copysign(1, value)) if value else 0


class Indicators:
    def __init__(self, stock):
        self.volume = stock.opening_volume
        self.value = self.volume * stock.opening_vwap
        self.prev = stock.opening_close
        self.prev_vwap = stock.opening_vwap
        self.high = stock.high
        self.low = stock.low
        self.prior_high = stock.high
        self.prior_low = stock.low
        self.last_delta = 0
        self.last_volume = stock.opening_volume
        self.window_volume = 0
        self.window_high = float("-inf")
        self.window_low = float("inf")

    @property
    def vwap(self):
        return self.value / self.volume

    def add(self, bar):
        self.value += (bar.vwap or bar.close) * bar.volume
        self.volume += bar.volume
        self.window_volume += bar.volume
        self.high = max(self.high, bar.high)
        self.low = min(self.low, bar.low)
        self.window_high = max(self.window_high, bar.high)
        self.window_low = min(self.window_low, bar.low)

    def finish_window(self, price):
        self.last_delta = price - self.prev
        self.prev = price
        self.prev_vwap = self.vwap
        self.prior_high, self.prior_low = self.high, self.low
        self.last_volume = self.window_volume
        self.reset_window()

    def reset_window(self):
        self.window_volume = 0
        self.window_high, self.window_low = float("-inf"), float("inf")


def regime_days(tape, days, regime, *, benchmark=None):
    """Use only adjusted SPY closes available at yesterday's close."""
    if regime == "all":
        return set(days)
    history_bars = tape.benchmark(days) if benchmark is None else benchmark
    spy = pd.Series({b["t"][:10]: b["c"] for b in history_bars}).reindex(list(days))
    history = spy.shift()
    mean = history.rolling(20).mean()
    volatility = history.pct_change(fill_method=None).rolling(20).std() * 252**0.5
    active = {"uptrend": history > mean, "downtrend": history <= mean,
              "volatile": volatility >= 0.20, "quiet": volatility < 0.20}[regime]
    return set(spy.index[active])


FILTERS = {
    "all": lambda c: True,
    "premarket": lambda c: c.premarket_volume >= c.adv * .01,
    "quiet_pre": lambda c: c.premarket_volume < c.adv * .005,
    "gap": lambda c: abs(c.gap) >= .02,
    "aligned_gap": lambda c: c.gap * c.direction >= .01,
    "opposed_gap": lambda c: c.gap * c.direction <= -.01,
    "extreme_volume": lambda c: c.relative_volume >= 4,
    "compressed": lambda c: c.high - c.low <= .25 * c.atr,
    "expanded": lambda c: c.high - c.low >= .5 * c.atr,
    "liquid": lambda c: c.adv * c.opening_price >= 500_000_000,
    "small_gap": lambda c: abs(c.gap) < .005,
}


def vwap_cross(c, ind, price):
    before = ind.prev - ind.prev_vwap
    now = price - ind.vwap
    return sign(now) if before * now < 0 else 0


def failed_break(c, ind, price):
    if c.low < price < c.high:
        if ind.prev > c.high:
            return -1
        if ind.prev < c.low:
            return 1
    return 0


def gap_fade(c, ind, price):
    side = sign(c.gap)
    return -side if (price - c.opening_price) * side < 0 < (price - c.previous_close) * side else 0


def gap_recovery(c, ind, price):
    side = sign(c.gap)
    return side if side * (ind.prev - c.opening_price) < 0 < side * (price - c.opening_price) else 0


def liquidity_sweep(c, ind, price):
    top = ind.window_high > ind.prior_high and price < ind.prior_high
    bottom = ind.window_low < ind.prior_low and price > ind.prior_low
    return int(bottom) - int(top)


def relative_strength(c, ind, price):
    return (price - c.opening_price) / c.atr


def expansion(c, ind, price):
    side = sign(price - ind.prev)
    large = abs(price - ind.prev) >= .15 * c.atr
    return side if large and ind.window_volume >= 2 * ind.last_volume else 0


SETUPS = {
    "opening_range_breakout": None,  # stop and passive orders live in engines.intraday
    "vwap_reclaim": vwap_cross,
    "failed_breakout": failed_break,
    "gap_fade": gap_fade,
    "gap_recovery": gap_recovery,
    "liquidity_sweep": liquidity_sweep,
    "volume_impulse": expansion,
    "exhaustion": lambda c, i, p: -expansion(c, i, p),
    "vwap_stretch": lambda c, i, p: sign(i.vwap - p) if abs(p - i.vwap) >= .5 * c.atr else 0,
    "gap_extension": lambda c, i, p: sign(c.gap) if (p - c.opening_price) * sign(c.gap) >= .25*c.atr else 0,
    "opening_reversal": lambda c, i, p: -c.direction if (p - c.opening_price)*c.direction < 0 else 0,
    "pullback": lambda c, i, p: c.direction if vwap_cross(c, i, p) == c.direction and
                (i.prior_high > c.high if c.direction == 1 else i.prior_low < c.low) else 0,
    "late_momentum": lambda c, i, p: sign(p - c.opening_price) if abs(relative_strength(c, i, p)) >= .75 else 0,
    "range_reversion": lambda c, i, p: sign(c.opening_price - p) if abs(relative_strength(c, i, p)) >= .75 else 0,
    "momentum": lambda c, i, p: sign(p - i.prev) if (p - i.prev)*i.last_delta > 0 and abs(p-i.prev) >= .1*c.atr else 0,
    "gap_fill_rejection": lambda c, i, p: sign(c.gap) if ((i.low <= c.previous_close < p and c.gap > 0)
                                                         or (i.high >= c.previous_close > p and c.gap < 0)) else 0,
}


def signal_orders(book, minute, bars):
    from mqlab.engines.intraday import Order
    rule = book.rules
    if book.stopped or not rule.earliest <= minute < min(rule.entry_cutoff, book.close - 5):
        return
    for name, bar in bars.items():
        if name in book.completed:
            continue
        side = SETUPS[rule.setup](book.candidates[name], book.indicators[name], bar.close)
        if not side or (side < 0 and rule.side == "long") or (side > 0 and rule.side == "short"):
            continue
        book.orders[name] = Order(side, "market", bar.close, minute, minute + 1)
        book.completed.add(name)
