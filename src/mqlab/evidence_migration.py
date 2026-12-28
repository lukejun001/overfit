"""Recover missing validation inputs by replaying the original, immutable sample split."""

from __future__ import annotations

import json
import math
import os
from dataclasses import replace
from tempfile import TemporaryDirectory

import pandas as pd

from mqlab import metrics, pipeline, strategies, trial_history, validation_stats
from mqlab.intraday import benchmark
from mqlab.intraday_data import Tape, sessions
from mqlab.intraday_scan import Rules, scan
from mqlab.intraday_signals import regime_days
from mqlab.engines.intraday import simulate_day
from mqlab.verification_replay import execution_case, frozen, inputs


def recover(exp, net, reference, decisions):
    """Compare aggregate checkpoints internally. Never emit returns or diagnostics from the sealed slice."""
    saved = exp["meta"]["holdout"]
    calculated = metrics.summarize(net, exp["meta"]["periods_per_year"])
    for field in ("n_periods", "total_return", "volatility", "max_drawdown"):
        if (
            field not in saved
            or field not in calculated
            or not math.isclose(calculated[field], saved[field], rel_tol=1e-7, abs_tol=1e-9)
        ):
            raise ValueError(f"Experiment {exp['id']} does not reproduce its original locked window")
    return validation_stats.evidence(net, reference, decisions)


def daily_replay(lab, cfg, exp):
    panel = inputs(lab, cfg, cfg["end"])
    weights = pipeline._frozen_weights(lab, cfg, panel)
    run = execution_case(panel, weights, cfg, "base", None)
    buy = panel.run(strategies.run("buy_and_hold", panel.prices), "buy_and_hold", {}, capital=cfg["capital"])
    n = exp["meta"]["holdout"]["n_periods"]
    if len(panel.prices) - 1 != exp["metrics_full"]["n_periods"] or n <= 0:
        raise ValueError("Unexpected sample length")
    return recover(exp, run.returns.tail(n), buy.returns.tail(n), run.turnover.tail(n) > 0.0001)


def intraday_replays(lab, jobs, tape):
    """Share the minute tape, never the portfolios. Each original holdout started at its own capital."""
    from mqlab.paths import data_dir

    grouped = {}
    for hid, cfg, exp in jobs:
        original = json.loads((data_dir() / "intraday" / str(hid) / "report.json").read_text())
        r = Rules(**original["config"])
        if (
            any(getattr(r, k) != v for k, v in cfg["params"].items())
            or r.end != cfg["end"]
            or r.start != cfg["start"]
        ):
            raise ValueError(f"Rule drift for #{hid}")
        first = str((pd.Timestamp(original["last"]) + pd.Timedelta(days=1)).date())
        key = (
            first,
            r.end,
            r.lookback,
            r.min_price,
            r.min_daily_volume,
            r.min_relative_volume,
            r.top,
            r.min_premarket_volume,
            r.min_gap,
            r.max_gap,
            r.side if r.setup == "opening_range_breakout" else "both",
        )
        grouped.setdefault(key, {})[hid] = (replace(r, start=first), exp)
    for (first, end, *_), group in grouped.items():
        dates = sessions(first, end)
        tape.prepare(dates)
        chosen = scan(tape, dates, next(iter(group.values()))[0])
        tape.prepare_replay(dates, chosen)
        idx = pd.to_datetime([max(d for d in dates if d < first), *chosen], utc=True)
        valid = {hid: regime_days(tape, dates, r.regime) for hid, (r, _) in group.items()}
        caps = {hid: r.capital for hid, (r, _) in group.items()}
        returns = {hid: [] for hid in group}
        activity = {hid: [] for hid in group}
        models = {}
        for day, candidates in chosen.items():
            names = [c.symbol for c in candidates]
            records = tape.replay(day, dates[day], names)
            for name in names:
                if name not in models:
                    models[name] = tape.adapter.cost_model(tape.adapter.instrument(name + "@2015"))
            for hid, (r, _) in group.items():
                book = simulate_day(
                    day, caps[hid], dates[day], r, candidates if day in valid[hid] else [], models, records
                )
                returns[hid].append(book.pnl / caps[hid])
                activity[hid].append(book.turnover / caps[hid] > 0.0001)
                caps[hid] += book.pnl
        for hid, (r, exp) in group.items():
            hold = benchmark(tape, dates, idx, r.capital)
            yield (
                hid,
                recover(
                    exp,
                    pd.Series(returns[hid], index=idx[1:]),
                    hold.returns.iloc[1:],
                    pd.Series(activity[hid], index=idx[1:]),
                ),
            )


def migrate(lab, ids):
    db = lab.db
    pending, updates, minute = {}, {}, []
    for hid in dict.fromkeys(ids):
        cfg, exp, v = frozen(db, hid)
        if exp["meta"].get("holdout_evidence") is not None:
            continue
        if not v["details"].get("single_setting") or not exp["meta"].get("holdout"):
            raise ValueError(f"#{hid} lacks an archived single-setting window")
        pending[hid] = (cfg, exp)
    if not pending:
        return {"migrated": 0, "already_current": len(set(ids))}
    with TemporaryDirectory(dir=trial_history.root(db)) as tmp:
        for hid, (cfg, exp) in pending.items():
            if cfg["kind"] == "intraday":
                minute.append((hid, cfg, exp))
            elif cfg["interval"] == "1d":
                updates[hid] = daily_replay(lab, cfg, exp)
            else:
                raise ValueError(f"Unsupported replay interval for #{hid}")
        if minute:
            tape = Tape(os.environ.get("MQLAB_INTRADAY_SCRATCH") or tmp)
            updates.update(intraday_replays(lab, minute, tape))
    if set(updates) != set(pending):
        raise RuntimeError("Incomplete migration")
    with db.conn:
        db.conn.execute("BEGIN IMMEDIATE")
        for hid, evidence in updates.items():
            cfg, exp = pending[hid]
            current, now, _ = frozen(db, hid)
            if current != cfg or now["meta"] != exp["meta"]:
                raise ValueError("Ledger changed during migration. Retry.")
            meta = {
                **exp["meta"],
                "holdout_evidence": evidence,
                "migration": {"source": "frozen replay", "fingerprint": trial_history.fingerprint(cfg)},
            }
            db.conn.execute(
                "UPDATE experiments SET meta=? WHERE id=?",
                (json.dumps(metrics.to_py(meta), sort_keys=True, allow_nan=False), exp["id"]),
            )
    return {"migrated": len(updates), "already_current": len(set(ids)) - len(updates)}
