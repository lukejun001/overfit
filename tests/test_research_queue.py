"""Small offline checks for queue integrity, model routing and meter enforcement."""
from dataclasses import replace
import json

import pytest


def test_batch_rescore_matches_raw_returns():
    import pandas as pd
    from mqlab import metrics
    values = pd.Series([.01, -.02, .05, .001, -.03, .001, -.01, .012])
    summary = metrics.summarize(values, 252)
    for trials in [1, 4, 50]:
        actual = metrics.rescore_summary(summary, trials, .03)
        assert actual == pytest.approx(metrics.deflated_sharpe(values, trials, .03))

from mqlab import sessions, usage, llm, session_worker
from mqlab.engines.intraday import Bar, simulate_day
from mqlab.intraday_signals import Indicators, SETUPS
from mqlab.costs import ZERO
from tests.test_intraday import RULES, PICK, DAY, minute
from tests.test_sessions import call, start, record, isolated_lab


def test_meter_checks_both_windows_and_fails_closed(monkeypatch):
    result = {"rateLimitsByLimitId": {"codex": {
        "primary": {"usedPercent": 93, "windowDurationMins": 300},
        "secondary": {"usedPercent": 24, "windowDurationMins": 10080}}}}
    assert usage.weekly_percent(result) == 24
    with pytest.raises(RuntimeError):
        usage.weekly_percent({})
    monkeypatch.setattr(usage, "read_weekly", lambda: 50)
    monkeypatch.setenv("MQLAB_WEEKLY_STOP", "50")
    monkeypatch.setitem(llm.PROVIDERS, "codex", lambda *args: pytest.fail("model called after limit"))
    with pytest.raises(RuntimeError, match="weekly"):
        llm.complete("test", spec="codex")
    monkeypatch.setattr(usage, "read_weekly", lambda: (_ for _ in ()).throw(OSError()))
    assert usage.check(50)[1]


def test_queued_ideas_survive_pause_and_limit(tmp_path, monkeypatch):
    start("--weekly-limit", "50", "--coder", "codex:small")
    form = dict(engine="proposal", title="winter", reason="Seasonal pattern",
                instruments="all", universe="yahoo/us_sector_etfs")
    path = tmp_path / "list.json"
    path.write_text(json.dumps([form, {**form, "title":"spring"}]))
    with pytest.raises(ValueError, match="Duplicate"):
        call("session", "enqueue", str(path))
    assert not call("session", "queue")["pending"]
    path.write_text(json.dumps([form, {**form, "title":"other", "reason":"Cash rotations"}]))
    call("session", "enqueue", str(path))
    monkeypatch.setattr(usage, "read_weekly", lambda: 12)
    monkeypatch.setattr(sessions, "run_worker", lambda s, path: record(s["pending"]))
    state = call("session", "drain", "--limit", "1")
    assert state["queued"] == 1 and state["state"] == "ready" and state["round"] == 1
    monkeypatch.setattr(usage, "read_weekly", lambda: 50)
    state = call("session", "drain")
    assert state["state"] == "paused" and state["weekly_used"] == 50 and state["queued"] == 1
    assert call("session", "queue")["pending"][0]["title"] == "other"


def test_vwap_and_failed_breakout_sides_are_decided_before_fill():
    c = replace(PICK, opening_price=100, opening_close=101, opening_vwap=100.5, previous_close=98)
    ind = Indicators(c)
    ind.add(Bar(101,101,99,99,10000,100))
    assert SETUPS["vwap_reclaim"](c,ind,99)==-1
    ind.finish_window(102)
    assert SETUPS["failed_breakout"](c,ind,100)==-1
    records = [minute(m, 102 if m < 580 else 100) for m in range(575,585)]
    records.extend([minute(585,99), minute(586,98.5), minute(587,98.25)])
    r = replace(RULES,setup="failed_breakout",exit_mode="time",hold_minutes=2)
    day = simulate_day(DAY, 50000,780,r,[c],{"X":ZERO},{"X":records})
    assert len(day.trades)==1
    t = day.trades[0]
    assert (t["entry_time"], t["side"], t["entry"], t["exit_time"]) == ("09:45","short",99,"09:47")
    assert t["target"] is None and t["net"]>0


def test_strategy_roles_are_independent(monkeypatch):
    monkeypatch.setattr(session_worker,"ensure_sandbox",lambda:None)
    monkeypatch.setattr(session_worker.pipeline,"research_universes",lambda *a,**kw:({"yahoo/us_sector_etfs":{}},[]))
    monkeypatch.setattr(sessions.shutil,"which",lambda k:k)
    monkeypatch.setattr(sessions,"run_worker",lambda s,p:session_worker.run_one(s,p))
    def propose(lab, groups, **kw):
        assert kw["llm_spec"]=="codex:large" and kw["coder_spec"]=="codex:small"
        record(kw["source"])
        return [True],[]
    monkeypatch.setattr(session_worker.proposers,"propose_code",propose)
    assert start("--agent","codex","--model","large","--coder","codex:small","--max-ideas","1")["ok"]


def test_frozen_intraday_replay_rejects_overlaps_and_reuses_judge(monkeypatch):
    import pandas as pd
    from mqlab import Lab, intraday, pipeline
    from mqlab.engines import BacktestResult
    from mqlab.paths import data_dir
    lab = Lab(str(data_dir() / "test.sqlite"))
    spec = {"strategy":"gap_extension","engine":"intraday","instruments":["alpaca:TEST"],"interval":"5m"}
    hid, _ = lab.db.add_hypothesis(source="chat",family="intraday",market_type="equity",title="demo",
                                  rationale="test",spec=spec)
    eid = lab.db.add_experiment(hid,engine="intraday",fidelity="bars",strategy=spec["strategy"],
                               params={},instruments=spec["instruments"],interval="5m",start="2022-01-01",end="2025-01-01",status="ok")
    lab.db.add_verdict(hid,"promising","initial",best_experiment_id=eid)
    def replay(row, start, end):
        assert row["spec"] == spec
        idx = pd.date_range("2020-01-01", periods=150, tz="UTC")
        def outcome(signal):
            r = pd.Series(signal * 75,index=idx)
            return BacktestResult("intraday","bars",(1+r).cumprod(),r,{},n_trades=50,
                                  meta={"capital":50000,"lag":1,"periods_per_year":252})
        return outcome([.001,-.002]), outcome([.01,-.01])
    monkeypatch.setattr(intraday,"frozen_replay",replay)
    with pytest.raises(ValueError,match="overlap"):
        pipeline.replicate(lab,hid,"2021-02-01","2023-01-01")
    out = pipeline.replicate(lab,hid,"2020-01-01","2020-12-31")
    assert out["independent_dates"] and out["verdict"]=="negative" and out["days"]==149
    with pytest.raises(ValueError,match="overlap"):
        pipeline.replicate(lab,hid,"2020-01-01","2020-12-31")
    lab.db.close()
