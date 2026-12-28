"""Verification must distinguish a promising screen, a failed replication and a paper observation."""

from __future__ import annotations

from contextlib import closing
import json

import numpy as np
import pandas as pd
import pytest

from mqlab import Lab, ledger_sync, shadow, trial_history, validation_stats, verification
from mqlab.engines.vector import run_weights
from mqlab.costs import ZERO
from mqlab.verification_replay import CASES, frozen


def test_block_intervals_and_turnover_days():
    index = pd.date_range("2017-01-01", periods=1500, tz="UTC")
    market = pd.Series(np.random.default_rng(0).normal(0, 0.01, len(index)), index=index)
    active = pd.Series(True, index=index)
    one = validation_stats.evidence(0.5 * market + 0.004, market, active)
    assert one["passed"] and one["excess_ci"]["lower"] > 0
    assert not validation_stats.evidence(0.5 * market - 0.004, market, active)["passed"]
    sparse = pd.Series(False, index=index)
    sparse.iloc[::250] = True
    rare = validation_stats.evidence(0.5 * market + 0.004, market, sparse)
    assert not rare["passed"] and rare["net_ci"]["block_days"] == 252
    assert rare["decision_days"] == 6
    assert validation_stats.interval(np.zeros(30)) is None


def test_pbo_aligned_and_missing_panels():
    df = pd.DataFrame(np.random.default_rng(52).normal(size=(400, 6)), index=pd.date_range("2010-01-01", periods=400))
    df.iloc[:30, 1] = np.nan
    pbo = validation_stats.overfitting(df)
    assert pbo["splits"] == 70 and pbo["days"] == 370 and 0 <= pbo["pbo"] <= 1
    assert not validation_stats.overfitting(df.iloc[:50])["available"]
    assert not validation_stats.overfitting(df.iloc[:, :3])["available"]


def test_cross_ledger_dedup_ignores_local_ids_and_preserves_variants(tmp_path, monkeypatch):
    monkeypatch.setattr(ledger_sync, "_settings", lambda: None)
    db = Lab(str(tmp_path / "db.sqlite")).db
    spec = dict(strategy="x", instruments=["yahoo:SPY"], interval="1d")
    hid, _ = db.add_hypothesis(source="test", family="a", market_type="etf", title="one", rationale="", spec=spec)
    db.add_experiment(
        hid,
        engine="vector",
        fidelity="bars",
        strategy="x",
        params={"days": 1},
        instruments=["yahoo:SPY"],
        interval="1d",
        start="a",
        end="b",
        status="ok",
    )
    remote = trial_history.compact(
        [
            (8, "one", json.dumps(dict(spec, instruments=["alpaca:SPY"]))),
            (1, "other", json.dumps(dict(spec, strategy="z"))),
        ],
        [
            (8, "x", '{"days":1}', '["alpaca:SPY"]', "ok", "a", "b", "1d", None, 0),
            (8, "x", '{"days":2}', '["alpaca:SPY"]', "ok", "a", "b", "1d", None, 0),
            (1, "z", "{}", '["alpaca:SPY"]', "ok", "a", "b", "1d", None, 0),
        ],
    )
    trial_history.save(trial_history.root(db) / "remote.json", remote)
    history = trial_history.History(db)
    assert history.count(["tiingo:SPY"], hid) == 3 and history.summary["distinct_rules"] == 2
    db.close()


def test_partial_fill_preserves_sale():
    idx = pd.date_range("2025-01-01", periods=4, tz="UTC")
    result = run_weights(
        pd.DataFrame({"a": [10, 10, 10, 10]}, index=idx),
        pd.DataFrame({"a": [1, 0, 0, 0]}, index=idx),
        ZERO,
        fill_fraction=0.5,
    )
    assert result.weights.iloc[1, 0] == 0.5 and result.weights.iloc[2, 0] == 0


def test_qualification_fails_closed_and_rechecks_after_another_look(tmp_path, monkeypatch):
    monkeypatch.setattr(ledger_sync, "_settings", lambda: None)
    db = Lab(str(tmp_path / "db.sqlite")).db
    ids = ["yahoo:SPY"]
    spec = dict(instruments=ids, strategy="ts_momentum", interval="1d")
    hid, _ = db.add_hypothesis(source="test", family="a", market_type="etf", title="one", rationale="", spec=spec)

    def experiment(meta):
        return db.add_experiment(
            hid,
            engine="vector",
            fidelity="bars",
            strategy="ts_momentum",
            params={},
            instruments=ids,
            interval="1d",
            start="2001-01-01",
            end="2020-01-01",
            status="ok",
            meta=meta,
            metrics_test=dict(n_periods=1000, sharpe_per_period=0.4, volatility=0.2, skew=0, kurtosis=3),
        )

    eid = experiment({"holdout_evidence": {"passed": True,"days":500,"decision_days":100}, "holdout": {"total_return": 0.1}})
    db.add_verdict(hid, "promising", "candidate", best_experiment_id=eid, details={"single_setting": True})
    cfg, _, _ = frozen(db, hid)
    record = dict(
        frozen=trial_history.fingerprint(cfg),
        quote_coverage=1,
        scenarios=dict.fromkeys(CASES, 0.01),
        uncertainty={"passed": True},
        independent_engine={"checked": True, "agrees": True},
        replay_matches=True,
    )
    trial_history.save(trial_history.root(db) / f"audit-{hid}.json", record)

    def assess():
        history = trial_history.History(db)
        return verification.assess(db, hid, history, dict(history=history.key, available=True, pbo=0.1))

    first = assess()
    assert not first["eligible"] and "locked_holdout" not in first["checks"]
    experiment(dict(replication=True, of_experiment=eid, result={"independent_dates": False, "replicated": True}))
    assert not assess()["eligible"]
    experiment(dict(replication=True, of_experiment=eid, result={"independent_dates": True, "replicated": True}))
    assert assess()["eligible"]
    experiment(dict(replication=True, of_experiment=eid, result={"independent_dates": True, "replicated": False}))
    assert not assess()["eligible"]
    db.close()


def test_local_shadow_starts_prospectively_and_retries_idempotently(tmp_path, monkeypatch):
    lab = Lab(str(tmp_path / "test.sqlite"))
    cfg = {"kind": "generated", "interval": "1d", "capital": 50000, "instruments": ["yahoo:SPY"]}
    monkeypatch.setattr(shadow, "frozen", lambda db, hid: (cfg, None, None))
    monkeypatch.setattr(shadow, "daily_step", lambda *args: (50001, {}, [{"symbol": "SPY"}]))
    start = pd.Timestamp("2026-12-26T16:00Z")
    assert shadow.enroll(lab.db, [1], start)["accounts"][0]["first_day"] == "2026-12-28"
    assert shadow.step(lab, start)["updates"] == 0
    assert shadow.step(lab, pd.Timestamp("2026-12-28T21:15Z"))["updates"] == 0
    end = pd.Timestamp("2026-12-28T21:17Z")
    assert shadow.step(lab, end)["updates"] == 1
    assert shadow.step(lab, end)["updates"] == 0
    assert shadow.status(lab.db)["fills"] == 1
    with closing(shadow.connect(lab.db)) as conn:
        shadow.save_mark(conn, 2, "2026-12-28", 590, False, end, 1, {}, [{"qty": 2}])
        with pytest.raises(ValueError, match="Revised"):
            shadow.save_mark(conn, 2, "2026-12-28", 591, False, end, 1, {}, [{"qty": 1}])
    lab.db.close()
