"""Local, prospective paper observations. These accounts never enter the portfolio allocator."""

from __future__ import annotations

from contextlib import closing
from dataclasses import asdict
import json
from pathlib import Path
import sqlite3
import tempfile

import numpy as np
import pandas as pd

from mqlab import pipeline, trial_history
from mqlab.adapters._us_equity import NEW_YORK
from mqlab.calendar_features import trading_days, half_days
from mqlab.engines.intraday import simulate_day
from mqlab.intraday_data import Tape
from mqlab.intraday_scan import Rules, scan
from mqlab.intraday_signals import regime_days
from mqlab.metrics import to_py
from mqlab.verification_replay import frozen, inputs


def connect(db):
    conn = sqlite3.connect(trial_history.root(db) / "shadow.sqlite", timeout=10)
    conn.row_factory = sqlite3.Row
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS accounts(
        hid INTEGER PRIMARY KEY, enrolled TEXT NOT NULL, first_day TEXT NOT NULL, kind TEXT NOT NULL,
        signature TEXT NOT NULL, capital REAL NOT NULL, enabled INTEGER NOT NULL DEFAULT 1);
    CREATE TABLE IF NOT EXISTS observations(
        hid INTEGER NOT NULL, day TEXT NOT NULL, through INTEGER NOT NULL, complete INTEGER NOT NULL,
        captured TEXT NOT NULL, equity REAL NOT NULL, positions TEXT NOT NULL, fills TEXT NOT NULL,
        PRIMARY KEY(hid,day));
    CREATE TABLE IF NOT EXISTS protocols(
        hid INTEGER PRIMARY KEY, signature TEXT NOT NULL, registered TEXT NOT NULL, first_day TEXT NOT NULL,
        version INTEGER NOT NULL, family INTEGER NOT NULL, minimum INTEGER NOT NULL, replacement INTEGER NOT NULL,
        frequency REAL NOT NULL, effect REAL NOT NULL, locked_days INTEGER NOT NULL);
    CREATE TABLE IF NOT EXISTS market_marks(
        day TEXT PRIMARY KEY, spy REAL NOT NULL, cash REAL NOT NULL, captured TEXT NOT NULL);""")
    return conn


def enroll(db, ids, now):
    # Start at the first complete session after enrollment. Never label a prior return as forward.
    local = now.tz_convert(NEW_YORK)
    start = local.tz_localize(None).normalize()
    if (local.hour, local.minute) >= (9, 30):
        start += pd.Timedelta(days=1)
    first = trading_days(start, start + pd.Timedelta(days=14))[0].date().isoformat()
    with closing(connect(db)) as conn, conn:
        for hid in ids:
            cfg, _, _ = frozen(db, hid)
            if cfg["kind"] != "intraday" and (
                cfg["interval"] != "1d" or not all(s.startswith("yahoo:") for s in cfg["instruments"])
            ):
                raise ValueError("Shadow accounts currently take US daily Yahoo stocks/ETFs and the intraday scanner")
            old = conn.execute("SELECT signature FROM accounts WHERE hid=?", (hid,)).fetchone()
            if old and old[0] != trial_history.fingerprint(cfg):
                raise ValueError(f"#{hid} has changed since enrollment")
            conn.execute(
                "INSERT OR IGNORE INTO accounts(hid,enrolled,first_day,kind,signature,capital) VALUES(?,?,?,?,?,?)",
                (hid, now.isoformat(), first, cfg["kind"], trial_history.fingerprint(cfg), cfg["capital"]),
            )
            conn.execute("UPDATE accounts SET enabled=1 WHERE hid=?", (hid,))
    register_accounts(db,ids,now)
    return status(db)


def register_accounts(db,ids,now):
    from mqlab import confirmation, verification
    with closing(connect(db)) as conn:
        enrolled = {r[0] for r in conn.execute("SELECT hid FROM accounts WHERE enabled=1")}
    for hid in sorted(enrolled.intersection(ids)):
        cfg,exp,v=frozen(db,hid)
        if not exp or not v:
            continue
        audit=verification.read_record(db,f"audit-{hid}.json")
        if audit.get("frozen") != trial_history.fingerprint(cfg):
            audit={}
        confirmation.register(db,hid,cfg,exp,v,audit,now)


def status(db):
    with closing(connect(db)) as conn:
        rows = conn.execute("""SELECT a.hid, a.kind, a.first_day, a.enabled, a.capital, max(o.day) last_date,
                sum(coalesce(o.complete,0)) days, sum(coalesce(json_array_length(o.fills),0)) fills,
                coalesce((SELECT equity FROM observations WHERE hid=a.hid ORDER BY day DESC LIMIT 1),a.capital) equity
                FROM accounts a LEFT JOIN observations o ON o.hid=a.hid GROUP BY a.hid""").fetchall()
    return {
        "mode": "local paper observation",
        "active": sum(r["enabled"] for r in rows),
        "completed_account_days": sum(r["days"] for r in rows),
        "fills": sum(r["fills"] for r in rows),
        "accounts": [dict(r) for r in rows],
    }


def save_mark(conn, hid, day, through, complete, now, equity, positions, fills):
    if not np.isfinite(equity) or equity <= 0:
        raise ValueError("Invalid paper equity")
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        prior = conn.execute("SELECT * FROM observations WHERE hid=? AND day=?", (hid, day)).fetchone()
        if prior:
            if prior["complete"] or prior["through"] >= through:
                return False
            old = json.loads(prior["fills"])
            if old != fills[: len(old)]:
                raise ValueError(f"Revised minute tape changes an observed fill on {day}")
        conn.execute(
            "INSERT OR REPLACE INTO observations VALUES(?,?,?,?,?,?,?,?)",
            (
                hid,
                day,
                through,
                int(complete),
                now.isoformat(),
                equity,
                json.dumps(to_py(positions)),
                json.dumps(to_py(fills)),
            ),
        )
    return True


def daily_step(lab, cfg, day, capital, held):
    # Today's completed close marks positions and fills yesterday's instructions.
    end = str((pd.Timestamp(day) + pd.Timedelta(days=1)).date())
    data = inputs(lab, cfg, end)
    if str(data.prices.index[-1].date()) != day:
        raise ValueError("Waiting for a complete daily close")
    targets = pipeline._frozen_weights(lab, cfg, data.head(len(data.prices) - 1)).iloc[-1]
    previous, current = data.prices.iloc[-2], data.prices.iloc[-1]
    returns = current / previous - 1
    if any(not np.isfinite(returns[s]) for s in held):
        raise ValueError("Missing price for an open position")
    values = {s: w * capital * (1 + returns[s]) for s, w in held.items()}
    marked = capital + sum(values[s] - w * capital for s, w in held.items())
    costs = sum(-w * capital * data.models[s].borrow_bps_annual / 252 / 10000 for s, w in held.items() if w < 0)
    fills = []
    for s, w in targets.dropna().items():
        change = w * marked - values.get(s, 0.0)
        if abs(change) < marked * 0.0001:
            continue
        price = current[s]
        if not np.isfinite(price) or price <= 0:
            raise ValueError("Missing execution price")
        model = data.models[s]
        volume = float(data.volumes[s].iloc[-1]) if data.volumes is not None else 0.0
        if not np.isfinite(volume) or volume <= 0:
            raise ValueError("Missing execution volume")
        quantity = float(np.clip(change / price, -model.max_participation * volume, model.max_participation * volume))
        cost = abs(price * quantity) * model.trade_cost_frac(price, abs(price * quantity), abs(quantity) / volume)
        values[s] = values.get(s, 0.0) + price * quantity
        costs += cost
        fills.append(dict(symbol=s, quantity=quantity, price=price, cost=cost))
    equity = marked - costs
    return equity, {s: amount / equity for s, amount in values.items() if abs(amount) > 0.01}, fills


def intraday_step(tape, cfg, day, through, close, capital, shared):
    raw = cfg["rules"]
    rules = Rules(
        title=raw["title"],
        reason=raw["reason"],
        universe=raw["universe"],
        engine="intraday",
        start=day,
        end=str((pd.Timestamp(day) + pd.Timedelta(days=1)).date()),
        **raw["params"],
    )
    d = pd.Timestamp(day)
    days = [x.date().isoformat() for x in trading_days(d - pd.Timedelta(days=50), d)]
    if day not in shared:
        shared[day] = (tape.daily(days[:-1]), tape.benchmark(days[:-1]), {})
    daily, spy, scans = shared[day]
    if day not in regime_days(tape, days, rules.regime, benchmark=spy):
        return capital, {}, []
    key = (
        rules.lookback,
        rules.min_price,
        rules.min_daily_volume,
        rules.min_relative_volume,
        rules.top,
        rules.min_premarket_volume,
        rules.min_gap,
        rules.max_gap,
        rules.side if rules.setup == "opening_range_breakout" else "both",
    )
    if key not in scans:
        if not tape.morning(day):
            raise ValueError("Waiting for the first complete five-minute bar")
        candidates = scan(tape, days, rules, daily_history=daily)[day]
        records = tape.replay(day, through, [c.symbol for c in candidates])
        if candidates and through > 575 and not records:
            raise ValueError("No minute tape for selected stocks")
        models = {c.symbol: tape.adapter.cost_model(tape.adapter.instrument(c.symbol + "@2015")) for c in candidates}
        scans[key] = (candidates, models, records)
    candidates, models, records = scans[key]
    book = simulate_day(day, capital, close, rules, candidates, models, records, through=through)
    equity = capital + book.pnl
    positions = {}
    fills = []
    for t in book.trades:
        signed = t["shares"] if t["side"] == "long" else -t["shares"]
        fills.append(dict(symbol=t["symbol"], minute=t["entry_time"], price=t["entry"], qty=signed, kind="entry"))
        fills.append(
            dict(
                symbol=t["symbol"], minute=t["exit_time"], price=t["exit"], qty=-signed, kind=t["reason"], net=t["net"]
            )
        )
    for name, p in book.holdings.items():
        positions[name] = asdict(p)
        equity += p.qty * p.side * (book.last[name].close - p.entry) - p.charge.total
        fills.append(
            dict(
                symbol=name,
                minute=f"{p.minute // 60:02d}:{p.minute % 60:02d}",
                price=p.entry,
                qty=p.qty * p.side,
                kind="entry",
            )
        )
    fills.sort(key=lambda f: (f["minute"], f["symbol"], f["kind"] != "entry"))
    return equity, positions, fills


def step(lab, now=None, market_cache=None):
    now = now if now is not None else pd.Timestamp.now(tz="UTC")
    delayed = (now - pd.Timedelta(minutes=16)).tz_convert(NEW_YORK)
    today = delayed.tz_localize(None).normalize()
    db = lab.db
    updates, errors = 0, {}
    with pipeline._one_at_a_time(trial_history.root(db) / "paper.lock") as mine:
        if not mine:
            return {"busy": True}
        with closing(connect(db)) as conn, tempfile.TemporaryDirectory(dir=trial_history.root(db)) as tmp:
            accounts = conn.execute("SELECT * FROM accounts WHERE enabled=1").fetchall()
            shared = {}
            tape = None
            for a in accounts:
                hid = a["hid"]
                try:
                    prior = conn.execute(
                        "SELECT * FROM observations WHERE hid=? AND complete=1 ORDER BY day DESC LIMIT 1", (hid,)
                    ).fetchone()
                    equity, held = (prior["equity"], json.loads(prior["positions"])) if prior else (a["capital"], {})
                    first = pd.Timestamp(prior["day"]) + pd.Timedelta(days=1) if prior else pd.Timestamp(a["first_day"])
                    if first > today:
                        continue
                    cfg, _, _ = frozen(db, hid)
                    if trial_history.fingerprint(cfg) != a["signature"]:
                        raise ValueError("Frozen rule changed")
                    dates = trading_days(first, today)
                    early = set(half_days(dates))
                    for d in dates:
                        day = d.date().isoformat()
                        close = 780 if d in early else 960
                        through = min(close, delayed.hour * 60 + delayed.minute) if d == today else close
                        if through < 575 or (cfg["kind"] != "intraday" and through < close):
                            break
                        if cfg["kind"] == "intraday":
                            if tape is None:
                                tape = Tape(market_cache or tmp)
                            equity, held, fills = intraday_step(tape, cfg, day, through, close, equity, shared)
                        else:
                            equity, held, fills = daily_step(lab, cfg, day, equity, held)
                        updates += int(save_mark(conn, hid, day, through, through == close, now, equity, held, fills))
                except Exception as exc:
                    errors[hid] = f"{type(exc).__name__}: {exc}"[:160]
        from mqlab.confirmation import capture_reference
        try:
            captured = capture_reference(db,now)
            if captured:
                from mqlab import ledger_sync, verification
                if ledger_sync.configured():
                    trial_history.refresh(db)
                enrolled=[a["hid"] for a in accounts]
                if enrolled:
                    summary=verification.review(db,enrolled)
                    trial_history.save(trial_history.root(db)/"forward-review.json",to_py(summary))
        except Exception as exc:
            # Keep the observer alive during provider outages. Never invent a reference return.
            errors["forward_review"] = type(exc).__name__
    return {"updates": updates, "errors": errors, "as_of": now.isoformat(), **status(db)}


def watch(lab, seconds, display):
    """Use a single temporary tape during a market day. Never duplicate a supervisor."""
    import os
    import time

    last = None
    while True:
        now = pd.Timestamp.now(tz="UTC")
        session = now.tz_convert(NEW_YORK).date()
        with tempfile.TemporaryDirectory(dir=trial_history.root(lab.db)) as tmp:
            while now.tz_convert(NEW_YORK).date() == session:
                old_cache = os.environ.get("MQLAB_ROUND_CACHE")
                old_temp = tempfile.tempdir
                os.environ["MQLAB_ROUND_CACHE"] = str(Path(tmp) / "cache")
                tempfile.tempdir = tmp
                try:
                    result = step(lab, now, Path(tmp) / "tape")
                finally:
                    tempfile.tempdir = old_temp
                    if old_cache is None:
                        os.environ.pop("MQLAB_ROUND_CACHE", None)
                    else:
                        os.environ["MQLAB_ROUND_CACHE"] = old_cache
                if not seconds:
                    display(result)
                    return int(bool(result.get("errors") or result.get("busy")))
                compact = {k: v for k, v in result.items() if k not in ("accounts", "as_of")}
                if compact != last or result.get("updates"):
                    display({**compact, "as_of": result.get("as_of")})
                    last = compact
                if result.get("active") == 0:
                    return 0
                time.sleep(seconds)
                now = pd.Timestamp.now(tz="UTC")
