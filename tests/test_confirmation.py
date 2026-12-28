"""Offline positive and negative controls. Only the market feed is synthetic."""

from __future__ import annotations

from contextlib import closing
import json
import subprocess
import sys

import numpy as np
import pandas as pd
import pytest

from mqlab import Lab, confirmation, ledger_sync, pipeline, power, shadow, trial_history, verification
from mqlab.api import BacktestInputs
from mqlab.calendar_features import trading_days
from mqlab.costs import CostModel
from mqlab.experiments import workflow
from mqlab.verification_replay import daily_audit


class SyntheticMarket(Lab):
    """A strong persistent trend, its sign-reversed counterpart and independent noise controls."""

    def __init__(self, path):
        super().__init__(str(path))
        index = trading_days("2000-01-01", "2025-01-01").tz_localize("UTC")
        rng = np.random.default_rng(721)
        noise = rng.normal(0, 0.006, (len(index), 8))
        trend = np.where(np.arange(len(index)) // 50 % 2, 1.0, -1.0)
        noise[:, 0] += 0.005 * trend
        noise[:, 1] -= 0.005 * trend
        self.prices = pd.DataFrame(
            100 * np.cumprod(1 + noise, axis=0), index=index, columns=[f"yahoo:TEST{i}" for i in range(8)]
        )
        self.cost = CostModel(fee_bps=0.2, half_spread_bps=1, slippage_bps=0.5, max_participation=0.05)

    def backtest_inputs(self, instruments, start, end, interval, liquidity=True, costs=None, **kwargs):
        idx = self.prices.index
        prices = self.prices.loc[
            (idx >= pd.Timestamp(start, tz="UTC")) & (idx < pd.Timestamp(end, tz="UTC")), instruments
        ]
        volume = pd.DataFrame(1e6, index=prices.index, columns=prices.columns)
        return BacktestInputs(
            prices,
            volume,
            None,
            dict.fromkeys(instruments, self.cost),
            dict.fromkeys(instruments, 1.0),
            252.0,
            "1d",
        )

    def history(self, instrument, kind, start, end, interval):
        p = self.backtest_inputs([instrument], start, end, interval).prices[instrument]
        return pd.DataFrame(dict(open=p, high=p * 1.001, low=p * 0.999, close=p, volume=1e6))


def test_adaptive_window_is_chronological_and_power_requires_evidence():
    days = pd.bdate_range("2010-01-01", periods=752)
    r = power.reserve(days)
    assert r["reserved_periods"] == 300 and r["achievable"]
    assert power.plan(113, 125)["estimated_power"] == 0
    assert power.plan(504, 126)["estimated_power"] < power.plan(504, 126, 2)["estimated_power"]
    assert power.plan(504, 126, trials=20)["target_days"] > power.plan(504, 126)["target_days"]
    assert (
        power.reserve(pd.bdate_range("1990", periods=7000), 2)["days"]
        > power.reserve(pd.bdate_range("1990", periods=7000), 252)["days"]
    )
    assert not power.plan(500, 2)["achievable"]
    repeated = days.repeat(3)
    assert power.reserve(repeated)["reserved_periods"] == 3 * r["reserved_periods"]


def run_audit(path, hid):
    lab = SyntheticMarket(path)
    cash = pd.Series(0.0, index=lab.prices.index)
    quotes = {"daily/1999-12-15/945": {s.split(":")[1]: 1.0 for s in lab.prices}}
    record, net = daily_audit(lab, hid, quotes, cash)
    record.update(kind="daily", returns={str(k.date()): float(v) for k, v in net.items()})
    trial_history.save(trial_history.root(lab.db) / f"audit-{hid}.json", record)
    lab.db.close()


def test_real_judge_with_planted_edge_to_confirmation(tmp_path, monkeypatch):
    """Feed generated prices through actual execution, judge, stress, independent replay and paper decisions."""
    pytest.importorskip("nautilus_trader")
    monkeypatch.setattr(ledger_sync, "_settings", lambda: None)
    monkeypatch.setenv("MQLAB_DATA_DIR", str(tmp_path))
    lab = SyntheticMarket(tmp_path / "test.sqlite")
    db = lab.db
    ids = []
    for i in range(4):
        pair = list(lab.prices.columns[2 * i : 2 * i + 2])
        idea = dict(
            title=f"synthetic {i}",
            source="control",
            family="trend",
            market_type="equity",
            rationale="known process",
            spec=dict(
                strategy="ts_momentum",
                grid={"lookback": [20], "allow_short": [False]},
                instruments=pair,
                start="2006-01-01",
                end="2018-01-01",
                interval="1d",
                decisions_per_year=126,
            ),
        )
        judged = workflow.run_hypothesis(lab, idea)
        hid = judged["hypothesis_id"]
        ids.append(hid)
        result = pipeline.replicate(lab, hid, "2000-01-01", "2006-01-01")
        if i == 0:
            assert judged["verdict"] == "promising"
            assert result["replicated"] and result["independent_dates"]
        subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys; from tests.test_confirmation import run_audit; run_audit(sys.argv[1],int(sys.argv[2]))",
                str(db.path),
                str(hid),
            ],
            check=True,
        )
    r = verification.review(db, ids)
    assert r["rows"][0]["stage"] == "paper eligible", r["rows"][0]
    assert not any(x["confirmed"] for x in r["rows"])
    shadow.enroll(db, ids, pd.Timestamp("2017-12-31T12:00:00Z"))
    dates = lab.prices.index[lab.prices.index.year >= 2018][:1008]
    # Use the same paper order and account accounting code. Feed a completed bar at a time.
    with closing(shadow.connect(db)) as conn:
        for hid in ids:
            cfg, _, _ = verification.frozen(db, hid)
            equity, held = cfg["capital"], {}
            for day in dates:
                key = str(day.date())
                clock = day + pd.Timedelta(hours=22)
                equity, held, fills = shadow.daily_step(lab, cfg, key, equity, held)
                with conn:
                    market = lab.prices[cfg["instruments"]].iloc[
                        lab.prices.index.get_loc(day) - 1 : lab.prices.index.get_loc(day) + 1
                    ]
                    benchmark = market.pct_change().iloc[-1].mean()
                    conn.execute(
                        "INSERT OR IGNORE INTO market_marks VALUES(?,?,?,?)",
                        (key, benchmark, 0.0, clock.isoformat()),
                    )
                shadow.save_mark(conn, hid, key, 960, True, clock, equity, held, fills)
    rows = verification.review(db, ids)["rows"]
    print(
        json.dumps(
            [
                {"id": x["id"], "stage": x["stage"], "checks": x["checks"], "forward": x["forward"].get("checks")}
                for x in rows
            ]
        )
    )
    assert [x["confirmed"] for x in rows] == [True, False, False, False]
    assert verification.review(db, ids[:1])["rows"][0]["confirmed"]
    assert len(rows[0]["forward"]["checks"]) == 3
    assert not rows[0]["forward"]["checks"][0]["passed"]
    db.close()


def test_paper_dates_and_independent_replacement(tmp_path):
    db = Lab(str(tmp_path / "paper.sqlite")).db
    dates = trading_days("2020-01-02", "2024-01-01").tz_localize("UTC")
    cfg = {"kind": "daily", "end": "2019-12-31"}
    sig = trial_history.fingerprint(cfg)
    exp = {"meta": {"holdout_evidence": {"days": 113, "decision_days": 63, "passed": False}}}
    verdict = {"details": {}}
    with closing(shadow.connect(db)) as conn, conn:
        conn.execute(
            "INSERT INTO accounts VALUES(1,?,?,?,?,?,1)", ("2020-01-01", "2020-01-02", "daily", sig, 100.0)
        )
    confirmation.register(db, 1, cfg, exp, verdict, {}, pd.Timestamp("2020-01-01T12:00Z"))

    def check():
        return confirmation.assess_forward(db, 1, cfg, exp, verdict, {}, True)

    capital = 100.0
    rng = np.random.default_rng(3)
    with closing(shadow.connect(db)) as conn, conn:
        for i, day in enumerate(dates[:761]):
            key = str(day.date())
            clock = day + pd.Timedelta(hours=22)
            capital *= 1 + rng.normal(0.005 if i < 509 else -0.009, 0.007)
            # A backfill, an absent benchmark, a partial close and the day after the gap.
            if i != 1:
                conn.execute(
                    "INSERT INTO market_marks VALUES(?,?,?,?)", (key, rng.normal(0, 0.01), 0.0, clock.isoformat())
                )
            conn.commit()
            if i == 0:
                clock += pd.Timedelta(days=1)
            shadow.save_mark(conn, 1, key, 950 if i == 2 else 960, i != 2, clock, capital, {}, [{}])
            if i == 255:
                result = check()
                assert result["holdout_passed"] and result["replacement_collected"] == 252
                assert result["days"] == 0 and result["excluded"] == 3 and not result["confirmed"]
            if i == 506:
                assert check()["days"] == 251 and not check()["confirmed"]
            if i == 507:
                assert check()["confirmed"]
        result = check()
        assert result["state"] == "degraded" and not result["confirmed"]
        assert not confirmation.assess_forward(db, 1, {**cfg, "changed": True}, exp, verdict, {}, True)[
            "confirmed"
        ]
    db.close()


def test_migration_refuses_changed_checkpoint():
    from mqlab.evidence_migration import recover
    from mqlab import metrics

    index = pd.bdate_range("2019-01-01", periods=300, tz="UTC")
    net = pd.Series(np.random.default_rng(42).normal(0.001, 0.01, 300), index=index)
    exp = {"id": 1, "meta": {"holdout": metrics.summarize(net, 252), "periods_per_year": 252}}
    assert recover(exp, net, net, net != 0)["days"] == 300
    with pytest.raises(ValueError, match="reproduce"):
        recover(exp, net + 0.0001, net, net != 0)
