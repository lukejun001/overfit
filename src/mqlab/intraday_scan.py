"""Opening cross-section. The screen sees yesterday's history and the first completed five minutes only."""
from __future__ import annotations

from dataclasses import dataclass, asdict
from datetime import date, time
import math

import numpy as np
import pandas as pd

from mqlab.adapters._index_members import BAD_BARS, CUT, ENDED
from mqlab.intraday_data import OPEN, SYMBOLS, instant


@dataclass(frozen=True)
class Rules:
    engine: str
    title: str
    reason: str
    universe: str
    start: str
    end: str
    capital: float = 50_000
    lookback: int = 20
    min_price: float = 5
    min_daily_volume: int = 1_000_000
    min_relative_volume: float = 2
    top: int = 20
    min_premarket_volume: int = 0
    min_gap: float = 0
    max_gap: float = 0.35
    stop_atr: float = 0.1
    target_r: float = 2
    risk: float = 0.001
    weight_limit: float = 0.1
    daily_loss: float = 0.01
    last_entry: str = "11:30"
    entry: str = "confirmed"
    side: str = "both"
    setup: str = "opening_range_breakout"
    condition: str = "all"
    regime: str = "all"
    sizing: str = "atr"
    exit_mode: str = "bracket"
    start_entry: str = "09:35"
    hold_minutes: int = 45

    def __post_init__(self):
        if self.engine != "intraday" or self.universe != "alpaca/sp500_2015":
            raise ValueError("The opening-range scanner uses alpaca/sp500_2015")
        if not self.title.strip() or not self.reason.strip() or date.fromisoformat(self.start) >= date.fromisoformat(self.end):
            raise ValueError("Give a title, a reason and increasing ISO dates")
        if self.entry not in ("confirmed", "stop", "limit") or self.side not in ("both", "long", "short"):
            raise ValueError("Use confirmed, stop or limit entries and long, short or both sides")
        from mqlab.intraday_signals import SETUPS, FILTERS
        if self.setup not in SETUPS or self.condition not in FILTERS:
            raise ValueError("Unknown setup or stock filter")
        if self.regime not in ("all", "uptrend", "downtrend", "volatile", "quiet"):
            raise ValueError("Unknown SPY regime")
        if self.setup != "opening_range_breakout" and self.entry != "confirmed":
            raise ValueError("Stop and limit entries need an opening range breakout")
        if self.sizing not in ("atr", "fixed_risk", "equal") or self.exit_mode not in ("bracket", "trailing", "time", "vwap"):
            raise ValueError("Unknown sizing or exit rule")
        if not isinstance(self.hold_minutes, int) or self.hold_minutes < 1 or not 575 <= self.earliest < self.entry_cutoff:
            raise ValueError("Check start_entry and hold_minutes")
        if not (isinstance(self.top, int) and 1 <= self.top <= len(SYMBOLS)
                and isinstance(self.lookback, int) and 2 <= self.lookback <= 30):
            raise ValueError("Check top and lookback (2 to 30 trading days)")
        for key, value in asdict(self).items():
            if key in ("title", "reason", "universe", "engine", "start", "end", "entry", "side", "last_entry",
                       "start_entry", "setup", "condition", "regime", "sizing", "exit_mode"):
                continue
            if not math.isfinite(value) or value < 0:
                raise ValueError(f"Invalid {key}")
        if not (0 < self.risk <= self.daily_loss <= 1 and 0 < self.weight_limit <= 1
                and min(self.capital, self.stop_atr, self.target_r) > 0 and self.min_gap <= self.max_gap
                and 580 <= self.entry_cutoff < 955):
            raise ValueError("Check risk limits, capital, gap range, stop, target and last entry")

    @property
    def earliest(self):
        t = time.fromisoformat(self.start_entry)
        return t.hour * 60 + t.minute

    @property
    def entry_cutoff(self):
        t = time.fromisoformat(self.last_entry)
        return t.hour * 60 + t.minute


@dataclass(frozen=True)
class Candidate:
    symbol: str
    high: float
    low: float
    direction: int
    relative_volume: float
    atr: float
    gap: float
    premarket_volume: int
    opening_volume: int
    adv: float
    opening_price: float = 0
    opening_close: float = 0
    opening_vwap: float = 0
    previous_close: float = 0


def eligible_history(symbol, day):
    dated = symbol + "@2015"
    return (day <= CUT.get(dated, "9999-12-31") and day <= ENDED.get(dated, "9999-12-31")
            and day not in BAD_BARS.get(dated, ()))


def trailing(daily, days, lookback):
    """Rolling volume, previous close and simple 14-session true range. Reset after potential splits."""
    history = {}
    for symbol, rows in daily.items():
        if not rows:
            continue
        df = pd.DataFrame(rows)
        df.index = df["t"].str[:10]
        df = df.reindex(days)
        close = df.c.shift()
        jump = (df.o / close - 1).abs() > 0.35
        tr = np.maximum(df.h, close) - np.minimum(df.l, close)
        history[symbol] = pd.DataFrame({
            "adv": df.v.mask(jump).rolling(lookback).mean().shift(),
            "atr": tr.mask(jump).rolling(14).mean().shift(),
            "previous": close,
        })
    return {name: pd.DataFrame({s: frame[name] for s, frame in history.items()})
            for name in ("adv", "atr", "previous")}


def scan(tape, days, rules, *, daily_history=None):
    hist = trailing(tape.daily(days) if daily_history is None else daily_history, list(days), rules.lookback)
    openings, volumes = {}, {}
    for day in days:
        at_open = instant(day, OPEN)
        pre = instant(day, 540)
        openings[day], volumes[day] = {}, {}
        for symbol, rows in tape.morning(day).items():
            if symbol not in hist["adv"] or not eligible_history(symbol, day):
                continue
            first = next((b for b in rows if b["t"] == at_open), None)
            if not first or first["v"] <= 0:
                continue
            premkt = sum(b["v"] for b in rows if pre <= b["t"] < at_open)
            openings[day][symbol] = first, premkt
            volumes[day][symbol] = first["v"]
    previous = pd.DataFrame.from_dict(volumes, orient="index").reindex(list(days)).rolling(rules.lookback).mean().shift()
    selected = {}
    for day, morning in openings.items():
        if day < rules.start:
            continue
        ranked = []
        for symbol, (bar, pre) in morning.items():
            adv, atr, last = (hist[k].at[day, symbol] for k in ("adv", "atr", "previous"))
            normal = previous.at[day, symbol]
            if not (adv > rules.min_daily_volume and atr > 0 and last > 0 and normal > 0):
                continue
            gap = bar["o"] / last - 1
            relative = bar["v"] / normal
            if (bar["o"] <= rules.min_price or relative <= rules.min_relative_volume
                    or pre < rules.min_premarket_volume or not rules.min_gap <= abs(gap) <= rules.max_gap):
                continue
            direction = int(bar["c"] > bar["o"]) - int(bar["c"] < bar["o"])
            if not direction:
                continue
            if rules.setup == "opening_range_breakout" and ((direction < 0 and rules.side == "long") or (direction > 0 and rules.side == "short")):
                continue
            ranked.append(Candidate(symbol, bar["h"], bar["l"], direction, relative, atr, gap, pre, bar["v"], adv,
                                    bar["o"], bar["c"], bar.get("vw") or bar["c"], last))
        ranked.sort(key=lambda item: (-item.relative_volume, item.symbol))
        selected[day] = ranked[:rules.top]
    return selected
