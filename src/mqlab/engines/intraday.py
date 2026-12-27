"""Minute-order simulator for intraday research. No broker calls or access to future bars."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from math import ceil, floor, isfinite, sqrt
from zoneinfo import ZoneInfo

from mqlab.adapters._us_equity import NEW_YORK
from mqlab.costs import CostModel
from mqlab.intraday_data import OPEN
from mqlab.intraday_scan import Candidate, Rules

NY = ZoneInfo(NEW_YORK)


def stamp(minute):
    return f"{minute // 60:02d}:{minute % 60:02d}"


@dataclass(frozen=True)
class Bar:
    open: float
    high: float
    low: float
    close: float
    volume: int
    vwap: float | None = None

    def __post_init__(self):
        if not (0 < self.low <= min(self.open, self.close) <= max(self.open, self.close) <= self.high
                and isfinite(self.high) and self.volume >= 0 and isfinite(self.volume)):
            raise ValueError("Invalid OHLCV minute")


def minute_tape(day, records, close):
    result = {}
    for row in records:
        t = datetime.fromisoformat(row["t"]).astimezone(NY)
        minute = 60 * t.hour + t.minute
        if t.date().isoformat() != day or not OPEN + 5 <= minute < close or t.second or t.microsecond:
            raise ValueError(f"Unexpected bar time {t}")
        if minute in result:
            raise ValueError(f"Duplicate minute {t}")
        if row["v"] > 0:
            result[minute] = Bar(row["o"], row["h"], row["l"], row["c"], row["v"], row.get("vw"))
    return result


@dataclass(frozen=True)
class Order:
    side: int
    kind: str
    level: float
    active: int
    expires: int

    def __post_init__(self):
        if (self.side not in (-1, 1) or self.kind not in ("market", "limit", "stop")
                or not 0 < self.level < float("inf") or self.active >= self.expires):
            raise ValueError("Invalid order")

    def fill(self, minute: int, bar: Bar):
        """Return the reference price. A limit needs a trade through it. Stops pay opening gaps."""
        if not self.active <= minute < self.expires:
            return None
        if self.kind == "market":
            return bar.open
        if self.kind == "stop":
            if self.side == 1 and bar.high >= self.level:
                return max(self.level, bar.open)
            if self.side == -1 and bar.low <= self.level:
                return min(self.level, bar.open)
        elif self.side == 1 and bar.low < self.level:
            return min(bar.open, self.level)
        elif self.side == -1 and bar.high > self.level:
            return max(bar.open, self.level)
        return None


@dataclass(frozen=True)
class Charge:
    fees: float
    friction: float

    @property
    def total(self):
        return self.fees + self.friction


def execution(model: CostModel, price, qty, minute, close, reference_volume, limit=False):
    """Charge marketable fills against recent liquidity. Model passive limits at the limit or better."""
    spread_factor = 2.0 if minute < OPEN + 30 else 1.5 if minute >= close - 30 else 1.0
    # The adapter's impact coefficient is on daily volatility. Convert it to a one-minute scale.
    participation = qty / max(1, reference_volume)
    friction = (model.half_spread_bps + model.slippage_bps) * spread_factor / 10_000
    friction += model.impact_coeff * sqrt(participation / 390)
    return Charge(model.fee(price, qty), 0.0 if limit else price * qty * friction)


@dataclass
class Position:
    entry: float
    qty: int
    minute: int
    charge: Charge
    stop: Order
    target: Order | None
    intrabar_entry: bool

    @property
    def side(self):
        return -self.stop.side

    def bracket(self, minute, bar):
        """Gaps happen first. Otherwise assume a stop before a target if OHLC cannot order the hits."""
        stop = self.stop.fill(minute, bar)
        target = self.target.fill(minute, bar) if self.target is not None else None
        if minute == self.minute and self.intrabar_entry:
            # A high/low giving a profit may have happened before entry.
            target = None
            if stop is not None:
                stop = self.stop.level
        if target is not None and self.side * (bar.open - self.target.level) > 0:
            return "target", target
        if stop is not None:
            return ("stop_both_hit" if target is not None else "stop"), stop
        if target is not None:
            return "target", target
        return None


@dataclass
class Session:
    day: str
    capital: float
    close: int
    rules: Rules
    candidates: dict[str, Candidate]
    costs: dict[str, CostModel]
    orders: dict[str, Order] = field(default_factory=dict)
    holdings: dict[str, Position] = field(default_factory=dict)
    last: dict[str, Bar] = field(default_factory=dict)
    completed: set[str] = field(default_factory=set)
    trades: list[dict] = field(default_factory=list)
    stopped: bool = False
    pnl: float = 0.0
    turnover: float = 0.0
    exposure: float = 0.0
    peak_allocated: float = 0.0
    missing_held_minutes: int = 0
    indicators: dict = field(default_factory=dict)
    exit_next: set[str] = field(default_factory=set)

    def liquidity(self, name):
        return self.last[name].volume if name in self.last else self.candidates[name].opening_volume / 5

    def enter(self, name, price, minute, bar, order, available):
        distance = ceil(self.rules.stop_atr * self.candidates[name].atr * 100) / 100
        if min(price - distance, price - self.rules.target_r * distance) <= 0:
            return
        model = self.costs[name]
        vol = self.liquidity(name)
        budget = min(available, self.rules.weight_limit * self.capital)
        risk_budget = self.capital * self.rules.risk
        if self.rules.sizing == "fixed_risk":
            risk_budget = self.rules.capital * self.rules.risk
        shares = risk_budget / distance if self.rules.sizing != "equal" else self.capital / self.rules.top / price
        qty = floor(min(shares, budget / price, model.max_participation * vol))
        if qty < 1:
            return
        charge = execution(model, price, qty, minute, self.close, vol, order.kind == "limit")
        stop_price = round(price - order.side * distance, 2)
        target_price = round(price + order.side * distance * self.rules.target_r, 2)
        stop = Order(-order.side, "stop", stop_price, minute, self.close)
        target = Order(-order.side, "limit", target_price, minute, self.close) if self.rules.exit_mode == "bracket" else None
        self.holdings[name] = Position(price, qty, minute, charge, stop, target, price != bar.open)
        self.turnover += price * qty

    def exit(self, name, reason, price, minute):
        p = self.holdings.pop(name)
        c = self.candidates[name]
        model = self.costs[name]
        charges = execution(model, price, p.qty, minute, self.close, self.liquidity(name), reason == "target")
        borrow = p.entry * p.qty * model.borrow_bps_annual / 10_000 / 360 if p.side < 0 else 0.0
        fees = charges.fees + p.charge.fees
        friction = charges.friction + p.charge.friction
        gross = p.side * (price - p.entry) * p.qty
        net = gross - fees - friction - borrow
        self.pnl += net
        self.turnover += price * p.qty
        self.trades.append(dict(day=self.day, symbol=name, side="long" if p.side > 0 else "short",
                                entry_time=stamp(p.minute), exit_time=stamp(minute), entry=p.entry, exit=price,
                                shares=p.qty, stop=p.stop.level, target=p.target.level if p.target else None, reason=reason,
                                minutes=minute - p.minute + 1, gross=gross, fees=fees, friction=friction,
                                borrow=borrow, net=net, relative_volume=c.relative_volume,
                                premarket_volume=c.premarket_volume, gap=c.gap, atr=c.atr))

    def step(self, minute, bars):
        """Advance the shared book by one minute. Orders compete for cash in the scanner's ranking order."""
        flatten = minute >= self.close - 5
        if self.stopped or flatten:
            self.orders.clear()
        allocated = sum(p.qty * p.entry for p in self.holdings.values())
        for name in list(self.orders):
            order = self.orders[name]
            if minute >= order.expires:
                del self.orders[name]
                continue
            if name not in bars:
                continue
            price = order.fill(minute, bars[name])
            if price is None:
                continue
            del self.orders[name]
            available = self.capital + min(0.0, self.pnl) - allocated
            self.enter(name, price, minute, bars[name], order, available)
            if name in self.holdings:
                allocated += self.holdings[name].qty * price
        self.peak_allocated = max(self.peak_allocated, allocated)
        self.exposure += allocated / self.capital
        for name, position in list(self.holdings.items()):
            if name not in bars:
                self.missing_held_minutes += 1
                continue
            bar = bars[name]
            if self.stopped or flatten:
                self.exit(name, "daily_loss" if self.stopped else "time", bar.open, minute)
            elif name in self.exit_next or (self.rules.exit_mode == "time" and minute - position.minute >= self.rules.hold_minutes):
                self.exit(name, self.rules.exit_mode, bar.open, minute)
            else:
                hit = position.bracket(minute, bar)
                if hit:
                    self.exit(name, *hit, minute)
                elif self.rules.exit_mode == "trailing":
                    distance = ceil(self.rules.stop_atr * self.candidates[name].atr * 100) / 100
                    level = round(bar.close - position.side * distance, 2)
                    if position.side * (level - position.stop.level) > 0:
                        position.stop = Order(-position.side, "stop", level, minute, self.close)
        self.last.update(bars)
        marked = self.pnl
        for name, p in self.holdings.items():
            last = self.last[name]
            unwind = execution(self.costs[name], last.close, p.qty, minute, self.close, last.volume)
            marked += (last.close - p.entry) * p.qty * p.side - p.charge.total - unwind.total
        if marked <= -self.capital * self.rules.daily_loss:
            self.stopped = True
            self.orders.clear()


def breakout_orders(book, minute, bars):
    """At a complete five-minute close, decide orders for the next bar. At most one attempt per name."""
    cutoff = min(book.rules.entry_cutoff, book.close - 5)
    if book.stopped or minute >= cutoff or minute < book.rules.earliest:
        return
    for name, c in book.candidates.items():
        if name in book.completed:
            continue
        side = c.direction
        level = c.high if side == 1 else c.low
        if book.rules.entry == "stop":
            order = Order(side, "stop", round(level + side * 0.01, 2), minute, cutoff)
        else:
            if name not in bars or (bars[name].close - level) * side <= 0:
                continue
            kind = "market" if book.rules.entry == "confirmed" else "limit"
            order = Order(side, kind, level, minute, minute + 1 if kind == "market" else cutoff)
        book.orders[name] = order
        book.completed.add(name)


def simulate_day(day, capital, close, rules, candidates, costs, records, signal=breakout_orders, *, through=None):
    """Replay one regular session. A callback can submit orders from completed bars only."""
    from mqlab.intraday_signals import FILTERS, Indicators, signal_orders
    watch = {c.symbol: c for c in candidates if FILTERS[rules.condition](c)}
    if rules.setup != "opening_range_breakout" and signal is breakout_orders:
        signal = signal_orders
    book = Session(day, capital, close, rules, watch, costs)
    if not watch:
        return book
    book.indicators = {s: Indicators(c) for s, c in watch.items()}
    tape = {name: minute_tape(day, records.get(name, []), close) for name in watch}
    signal(book, OPEN + 5, {})
    until = close if through is None else min(through, close)
    for minute in range(OPEN + 5, until):
        bars = {s: series[minute] for s, series in tape.items() if minute in series}
        book.step(minute, bars)
        for name, bar in bars.items():
            ind = book.indicators[name]
            ind.add(bar)
            position = book.holdings.get(name)
            if position and rules.exit_mode == "vwap" and position.side * (bar.close - ind.vwap) < 0:
                book.exit_next.add(name)
        if (minute + 1) % 5 == 0 and minute + 1 < rules.entry_cutoff:
            complete = {s: b for s, b in bars.items() if all(t in tape[s] for t in range(minute - 4, minute + 1))}
            signal(book, minute + 1, complete)
            for name, bar in complete.items():
                book.indicators[name].finish_window(bar.close)
            for name in book.indicators.keys() - complete.keys():
                book.indicators[name].reset_window()
        if not book.holdings and (book.stopped or minute >= rules.entry_cutoff):
            break
    if until == close and book.holdings:
        raise ValueError(f"Unresolved closing halt or missing exit bars on {day}: {sorted(book.holdings)}")
    return book
