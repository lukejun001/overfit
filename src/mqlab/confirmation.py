"""Prospective decision protocol. Keep the remedial holdout, paper test and monitoring dates disjoint."""

from __future__ import annotations

from contextlib import closing
from statistics import NormalDist

import numpy as np
import pandas as pd

from mqlab import power, shadow, trial_history, validation_stats
from mqlab.adapters._us_equity import NEW_YORK
from mqlab.calendar_features import trading_days, half_days
from mqlab.calibration import statistic

LOOKS = (1, 2, 4)
VERSION = 1


def critical(family):
    """A fixed calibration for up to 39 simultaneous rules, stricter for larger searches."""
    # Reproduce with calibration.reference(39, 1731, 32768). Worst critical value 4.51628.
    base = NormalDist().inv_cdf(1 - power.ALPHA / (39 * len(LOOKS)))
    analytic = NormalDist().inv_cdf(1 - power.ALPHA / (max(39, family) * len(LOOKS)))
    return 4.52 * analytic / base


def protocol(exp, verdict, audit, family):
    prior = verdict["details"].get("thresholds", {}).get("power_plan", {})
    evidence = exp["meta"].get("holdout_evidence", {})
    development = audit.get("uncertainty") or {}
    rate = prior.get("decisions_per_year")
    if not rate and development.get("days"):
        rate = 252 * development.get("decision_days", 0) / development["days"]
    rate = min(252, max(0.01, rate or 126))
    effect = prior.get("effect", 1.0)
    days = evidence.get("days", 0)
    minimum = power.plan(1, rate, effect)["minimum_days"]
    # A short window can be replaced only for structural insufficiency, never for a losing result.
    decisions = evidence.get("decision_days", 0)
    insufficient = days < 252 or decisions < 20 or (decisions * power.YEAR <= days * 6 and days < 504)
    replacement = minimum if evidence and insufficient else 0
    return dict(
        version=VERSION,
        family=family,
        minimum=minimum,
        replacement=replacement,
        decisions_per_year=rate,
        target_sharpe=effect,
        locked_days=days,
    )


def register(db, hid, cfg, exp, verdict, audit, now):
    """Pin the policy before accepting future data. An enrollment cannot be reset by a review."""
    signature = trial_history.fingerprint(cfg)
    with closing(shadow.connect(db)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        account = conn.execute("SELECT * FROM accounts WHERE hid=?", (hid,)).fetchone()
        if not account or account["signature"] != signature:
            raise ValueError("Enrollment required for this frozen experiment")
        family = conn.execute("SELECT count(*) FROM accounts").fetchone()[0]
        p = protocol(exp, verdict, audit, family)
        start = now.tz_convert(NEW_YORK).normalize().tz_localize(None)
        local = now.tz_convert(NEW_YORK)
        if (local.hour, local.minute) >= (9, 30):
            start += pd.Timedelta(days=1)
        start = max(start, pd.Timestamp(account["first_day"]))
        if cfg.get("end") and cfg["end"] != "None":
            start = max(start, pd.Timestamp(cfg["end"]).tz_localize(None))
        first = trading_days(start, start + pd.Timedelta(days=14))[0].date().isoformat()
        # A legacy observer may have been enrolled before its sealed evidence was restored.
        conn.execute(
            """INSERT INTO protocols
            (hid,signature,registered,first_day,version,family,minimum,replacement,frequency,effect,locked_days)
            VALUES(?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(hid) DO UPDATE SET registered=excluded.registered, first_day=excluded.first_day,
            version=excluded.version, family=excluded.family, minimum=excluded.minimum,
            replacement=excluded.replacement, frequency=excluded.frequency, effect=excluded.effect,
            locked_days=excluded.locked_days
            WHERE protocols.signature=excluded.signature AND protocols.locked_days=0 AND excluded.locked_days>0""",
            (
                hid,
                signature,
                now.isoformat(),
                first,
                VERSION,
                family,
                p["minimum"],
                p["replacement"],
                p["decisions_per_year"],
                p["target_sharpe"],
                p["locked_days"],
            ),
        )


def capture_reference(db, now):
    """Record a market and cash proxy only after the regular close and the SIP delay."""
    from mqlab import adapters
    from mqlab.types import DataKind

    local = now.tz_convert(NEW_YORK)
    date = local.tz_localize(None).normalize()
    day = str(date.date())
    with closing(shadow.connect(db)) as conn, conn:
        if not conn.execute("SELECT 1 FROM protocols WHERE first_day<=?", (day,)).fetchone():
            return
        if conn.execute("SELECT 1 FROM market_marks WHERE day=?", (day,)).fetchone():
            return
        if not conn.execute("SELECT 1 FROM observations WHERE day=? AND complete=1", (day,)).fetchone():
            return
        previous = trading_days(date - pd.Timedelta(days=12), date)[-2:]
        if len(previous) != 2 or previous[-1] != date:
            return
        values = []
        for symbol in ("SPY", "SHY"):
            bars = adapters.get("yahoo").fetch(
                symbol,
                DataKind.BARS,
                previous[0].tz_localize("UTC"),
                (date + pd.Timedelta(days=1)).tz_localize("UTC"),
                "1d",
            )
            prices = bars.close.reindex(previous.tz_localize("UTC"))
            if prices.isna().any() or not (prices > 0).all():
                return
            values.append(float(prices.iloc[-1] / prices.iloc[0] - 1))
        conn.execute("INSERT OR IGNORE INTO market_marks VALUES(?,?,?,?)", (day, *values, now.isoformat()))
        return True


def forward_test(net, market, cash, decisions, family):
    """Prespecified one-sided tests on net and beta-adjusted performance, with HAC errors."""
    evidence = validation_stats.evidence(net, market, decisions, cash)
    if "beta" not in evidence:
        return {"passed": False, "reason": "insufficient benchmark data"}
    residual = (net - cash) - evidence["beta"] * (market - cash)
    cutoff = critical(family)
    t_net, t_excess = float(statistic(net)), float(statistic(residual))
    return dict(
        days=len(net),
        decision_days=evidence["decision_days"],
        t_net=t_net,
        t_excess=t_excess,
        critical=cutoff,
        passed=bool(evidence["passed"] and min(t_net, t_excess) >= cutoff),
        annual_excess=evidence["annual_excess"],
    )


def read_observations(conn, account, p):
    """Ignore partial, stale, backfilled and pre-registration data. Never bridge unobserved returns."""
    rows = conn.execute(
        """SELECT o.day,o.captured,o.equity,json_array_length(o.fills) AS trades,
        m.spy,m.cash,m.captured AS reference_time FROM observations o
        LEFT JOIN market_marks m ON m.day=o.day WHERE o.hid=? AND o.complete=1 ORDER BY o.day""",
        (p["hid"],),
    ).fetchall()
    if not rows:
        return pd.DataFrame(), 0
    dates = trading_days(account["first_day"], rows[-1]["day"])
    early = set(half_days(dates))
    timeline = {str(d.date()): i for i, d in enumerate(dates)}
    previous = -1
    capital = account["capital"]
    values = []
    excluded = 0
    for row in rows:
        day = row["day"]
        i = timeline.get(day)
        if i is None:
            excluded += 1
            continue
        close = dates[i].tz_localize(NEW_YORK) + pd.Timedelta(hours=13 if dates[i] in early else 16)
        stamp = pd.Timestamp(row["captured"])
        reference = pd.Timestamp(row["reference_time"]) if row["reference_time"] else None
        timely = all(
            t is not None and close + pd.Timedelta(minutes=16) <= t < close + pd.Timedelta(hours=6)
            for t in [stamp, reference]
        )
        if (
            day >= p["first_day"]
            and previous == i - 1
            and timely
            and stamp >= pd.Timestamp(p["registered"])
            and all(np.isfinite(v) for v in (row["equity"], row["spy"], row["cash"]))
        ):
            values.append((day, row["equity"] / capital - 1, row["spy"], row["cash"], row["trades"] > 0))
        else:
            excluded += 1
        capital = row["equity"]
        previous = i
    frame = pd.DataFrame(values, columns=["day", "net", "market", "cash", "decisions"]).set_index("day")
    frame.index = pd.to_datetime(frame.index, utc=True)
    return frame, excluded


def assess_forward(db, hid, cfg, exp, verdict, audit, prequalified):
    """Reporting cannot create observations, unseal a failed screen or upgrade a mismatched account."""
    plan = protocol(exp, verdict, audit, 1)
    info = {
        "state": "not enrolled",
        "days": 0,
        "excluded": 0,
        "locked_days": plan["locked_days"],
        "replacement_days": plan["replacement"],
        "confirmed": False,
    }
    with closing(shadow.connect(db)) as conn:
        p = conn.execute("SELECT * FROM protocols WHERE hid=?", (hid,)).fetchone()
        account = conn.execute("SELECT * FROM accounts WHERE hid=?", (hid,)).fetchone()
        if p and account:
            if (
                account["signature"] != p["signature"]
                or p["signature"] != trial_history.fingerprint(cfg)
                or p["version"] != VERSION
                or p["locked_days"] != plan["locked_days"]
            ):
                return {**info, "state": "signature or evidence changed", "holdout_passed": False}
            frame, excluded = read_observations(conn, account, p)
            family = max(p["family"], conn.execute("SELECT count(*) FROM accounts").fetchone()[0])
            plan.update(
                family=family,
                minimum=p["minimum"],
                replacement=p["replacement"],
                decisions_per_year=p["frequency"],
                target_sharpe=p["effect"],
            )
            info.update(
                state="accumulating", excluded=excluded, first_day=p["first_day"], enabled=bool(account["enabled"])
            )
        else:
            frame = pd.DataFrame()
    minimum, extra = plan["minimum"], plan["replacement"]
    looks = [minimum * i for i in LOOKS]
    info["replacement_days"] = extra
    info["replacement_collected"] = min(extra, len(frame))
    info["days"] = max(0, len(frame) - extra)
    info["checkpoints"] = looks
    info["next_checkpoint"] = next((d for d in looks if d > info["days"]), None)
    info["power"] = power.plan(
        max(1, info["days"]),
        plan["decisions_per_year"],
        plan["target_sharpe"],
        trials=plan["family"] * len(looks),
        critical_value=critical(plan["family"]),
    )
    if not info["days"]:
        info["power"].update(
            days=0,
            expected_decisions=0,
            minimum_detectable_sharpe=None,
            additional_days=info["power"]["target_days"],
        )
    info["power"]["target_within_schedule"] = info["power"]["target_days"] <= looks[-1]
    if not prequalified:
        return info
    if extra:
        if len(frame) < extra:
            return {**info, "holdout_passed": False, "state": "awaiting independent replacement"}
        sample = frame.iloc[:extra]
        locked = validation_stats.evidence(sample.net, sample.market, sample.decisions, sample.cash)
        info["holdout_passed"] = bool(locked["passed"] and (1 + sample.net).prod() > 1)
    else:
        info["holdout_passed"] = bool(
            exp["meta"].get("holdout_evidence", {}).get("passed")
            and (exp["meta"].get("holdout", {}).get("total_return") or 0) > 0
        )
    if not info["holdout_passed"]:
        return info
    if info.get("enabled") is False:
        return {**info, "state": "paused"}
    checks = []
    for n in looks:
        if info["days"] < n:
            break
        test = frame.iloc[extra : extra + n]
        checks.append(forward_test(test.net, test.market, test.cash, test.decisions, plan["family"]))
    if checks:
        confirmed = checks[-1]["passed"]
        state = "confirmed" if confirmed else "degraded" if any(x["passed"] for x in checks) else "inconclusive"
        info.update(checks=checks, confirmed=confirmed, state=state)
    return info
