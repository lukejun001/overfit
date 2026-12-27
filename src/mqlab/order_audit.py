"""Reprice recorded intraday orders against source minutes, independently of the strategy simulator."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import replace
import json
import math

import pandas as pd

from mqlab.engines.intraday import minute_tape
from mqlab.intraday_data import Tape, sessions
from mqlab.intraday_scan import Rules, scan
from mqlab.paths import data_dir
from mqlab.trial_history import fingerprint
from mqlab.validation_stats import evidence
from mqlab.verification_replay import CASES, frozen


def minute(value):
    h, m = value.split(":")
    return int(h) * 60 + int(m)


def mark_cost(model, qty, price, volume, moment, close, passive, spread=None):
    base = model.fee(price, qty)
    if passive:
        return base
    half = model.half_spread_bps if spread is None else spread
    factor = 2 if moment < 600 else (1.5 if moment >= close - 30 else 1)
    friction = (half * (factor if spread is None else 1) + model.slippage_bps * factor) / 10000
    friction += model.impact_coeff * math.sqrt(qty / (390 * max(1, volume)))
    return base + price * qty * friction


def stress_trade(t, bars, candidate, model, rules, close, quotes):
    """Hold the signal schedule fixed. Never give a delayed order an exit preceding its fill."""
    a, b = minute(t.entry_time), minute(t.exit_time)
    side = 1 if t.side == "long" else -1
    if a > b or a not in bars or b not in bars or b >= close:
        raise ValueError("Trade timestamp outside the available minute tape")
    if not (bars[a].low <= t.entry <= bars[a].high and bars[b].low <= t.exit <= bars[b].high):
        raise ValueError("Reference fill outside minute range")
    if rules.entry == "confirmed" and not math.isclose(t.entry, bars[a].open):
        raise ValueError("Market entry differs from next open")
    if t.reason.startswith("stop") and (bars[b].low > t.stop if side == 1 else bars[b].high < t.stop):
        raise ValueError("Stop was never reached")
    if t.reason == "target" and (bars[b].high <= t.target if side == 1 else bars[b].low >= t.target):
        raise ValueError("Target was never crossed")

    def previous(m):
        while m > 575:
            m -= 1
            if m in bars:
                return bars[m].volume
        return candidate.opening_volume / 5

    def spread(m):
        bucket = 585 if m < 600 else (945 if m >= close - 30 else 720)
        return quotes.get(bucket, {}).get(t.symbol)

    def pnl(quantity, *, cost=1, entry=t.entry, first=a, dated=False, borrow=None):
        if quantity <= 0:
            return 0.0
        charges = mark_cost(
            model,
            quantity,
            entry,
            previous(first),
            first,
            close,
            rules.entry == "limit",
            spread(first) if dated else None,
        )
        charges += mark_cost(
            model, quantity, t.exit, previous(b), b, close, t.reason == "target", spread(b) if dated else None
        )
        if side < 0:
            charges += quantity * entry * (model.borrow_bps_annual if borrow is None else borrow) / 3_600_000
        return quantity * side * (t.exit - entry) - charges * cost

    q = t.shares
    missed = int(fingerprint([t.day, t.symbol])[:8], 16) % 10 == 0
    delayed = pnl(q, entry=bars[a + 1].open, first=a + 1) if a + 1 < b and a + 1 in bars else 0.0
    values = {
        "base": pnl(q),
        "double_cost": pnl(q, cost=2),
        "triple_cost": pnl(q, cost=3),
        "delayed": delayed,
        "partial": pnl(q // 2),
        "missed": 0.0 if missed else pnl(q),
        "no_shorts": pnl(q) if side > 0 else 0.0,
        "expensive_borrow": pnl(q, borrow=max(1000, model.borrow_bps_annual)),
        "small": 5 * pnl(q // 5),
        "large": pnl(min(5 * q, int(previous(a) * model.max_participation))) / 5,
        "observed_spreads": pnl(q, dated=True),
    }
    return values, spread(a) is not None and (t.reason == "target" or spread(b) is not None)


def audits(lab, ids, scratch, quotes, cash):
    """Share one day's parsed bars across every experiment on the same screen and window."""
    groups = defaultdict(list)
    for hid in ids:
        directory = data_dir() / "intraday" / str(hid)
        report = json.loads((directory / "report.json").read_text())
        r = Rules(**report["config"])
        group = (
            report["start"],
            report["last"],
            r.lookback,
            r.top,
            r.min_price,
            r.min_daily_volume,
            r.min_relative_volume,
            r.min_premarket_volume,
            r.min_gap,
            r.max_gap,
            r.side if r.setup == "opening_range_breakout" else "both",
        )
        groups[group].append(hid)
    tape = Tape(scratch)
    for group, cohort in groups.items():
        first, last = group[:2]
        end = (pd.Timestamp(last) + pd.Timedelta(days=1)).date().isoformat()
        dates = sessions(first, end)
        rules, daily, trades = {}, {}, defaultdict(list)
        counts, covered, failures = defaultdict(int), defaultdict(int), defaultdict(list)
        for hid in cohort:
            directory = data_dir() / "intraday" / str(hid)
            report = json.loads((directory / "report.json").read_text())
            rules[hid] = replace(Rules(**report["config"]), start=first, end=end)
            daily[hid] = pd.read_csv(directory / "daily.csv", index_col="day")
            for case in CASES:
                daily[hid][case] = 0.0
            if report["trades"]:
                for trade in pd.read_csv(directory / "trades.csv", keep_default_na=False).itertuples():
                    trades[trade.day].append((hid, trade))
        tape.prepare(dates)
        chosen = scan(tape, dates, rules[cohort[0]])
        tape.prepare_replay(dates, chosen)
        models = {}
        spreads = defaultdict(dict)
        for day, selected in chosen.items():
            candidates = {c.symbol: c for c in selected}
            close = dates[day]
            records = tape.replay(day, close, sorted(candidates))
            bars = {s: minute_tape(day, rows, close) for s, rows in records.items()}
            for key, values in sorted(quotes.items()):
                kind, date, bucket = key.split("/")
                if kind == "intraday" and date < day:
                    spreads[int(bucket)].update(values)
            for hid, trade in trades[day]:
                name = trade.symbol
                if name not in models:
                    models[name] = tape.adapter.cost_model(tape.adapter.instrument(name + "@2015"))
                try:
                    cases, used = stress_trade(
                        trade, bars[name], candidates[name], models[name], rules[hid], close, spreads
                    )
                except (KeyError, ValueError) as exc:
                    failures[hid].append(str(exc))
                    continue
                counts[hid] += 1
                covered[hid] += int(used)
                for case, value in cases.items():
                    daily[hid].at[day, case] += value
        for hid, frame in daily.items():
            frame.index = pd.to_datetime(frame.index, utc=True)
            outcomes = {case: float((1 + frame[case] / frame.capital).prod() - 1) for case in CASES}
            match = bool(counts[hid] and not failures[hid] and (frame.base - frame.pnl).abs().max() < 0.01)
            config, _, _ = frozen(lab.db, hid)
            uncertainty = evidence(frame.net_return, frame.spy_return, frame.trades > 0, cash)
            check = {
                "checked": True,
                "engine": "minute fill audit",
                "agrees": match,
                "trades_checked": counts[hid],
                "invalid_fills": len(failures[hid]),
                "examples": failures[hid][:2],
            }
            yield (
                hid,
                dict(
                    frozen=fingerprint(config),
                    kind="intraday",
                    replay_matches=match,
                    scenarios=outcomes,
                    uncertainty=uncertainty,
                    independent_engine=check,
                    quote_coverage=covered[hid] / max(counts[hid], 1),
                    original=float((1 + frame.net_return).prod() - 1),
                    start=first,
                    end=last,
                    limitation="Reprices recorded fills with a fixed exit schedule. Missed, partial and delayed entries do not regenerate signals.",
                ),
                frame.net_return,
            )
