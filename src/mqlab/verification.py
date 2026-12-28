"""Fail-closed qualification. Original research verdicts remain an audit trail."""

from __future__ import annotations

from collections import Counter
import json
import os
import subprocess
import sys
import tempfile
import time

import pandas as pd

from mqlab import ledger_sync, metrics, sessions, trial_history, validation_stats
from mqlab.experiments import workflow
from mqlab.paths import data_dir
from mqlab.verification_replay import CASES, frozen


def read_record(db, name):
    path = trial_history.root(db) / name
    return json.loads(path.read_text()) if path.exists() else {}


def checked_score(exp, verdict, history):
    n = history.count(exp["instruments"], exp["hypothesis_id"])
    stats = exp["metrics_test"]
    # A grid's winning setting has no right to stand in for the walk-forward portfolio.
    if not verdict["details"].get("single_setting"):
        stats = dict(
            verdict["details"].get("walk_forward_summary", {}), n_periods=verdict["details"].get("oos_periods", 0)
        )
    score = metrics.rescore_summary(stats, n, workflow.luck_bar_variance(stats.get("n_periods", 0)))
    return n, score


def assess(db, hid, history, cohort=None):
    cfg, exp, verdict = frozen(db, hid)
    audit = read_record(db, f"audit-{hid}.json")
    current = trial_history.fingerprint(cfg)
    if audit.get("frozen") != current:
        audit = {}
    now = time.time()
    remote = history.summary.get("remote_as_of")
    total, score = checked_score(exp, verdict, history)
    checks = {}
    checks["screen"] = verdict["verdict"] == "promising"
    checks["history"] = not ledger_sync.configured() or bool(remote and 0 <= now - remote < 86400 and history.same_host)
    checks["multiple_testing"] = score is not None and score >= workflow.DEFAULT_THRESHOLDS["promising_dsr"]
    replicas = [
        x["meta"]["result"]
        for x in db.experiments(hid)
        if x["meta"].get("replication")
        and x["meta"].get("of_experiment") == exp["id"]
        and x["meta"].get("result", {}).get("independent_dates")
    ]
    checks["independent_dates"] = bool(replicas and all(r["replicated"] for r in replicas))
    checks["reproduced"] = audit.get("replay_matches", False)
    checks["uncertainty"] = audit.get("uncertainty", {}).get("passed", False)
    scenarios = audit.get("scenarios", {})
    checks["execution_stress"] = all(scenarios.get(k, 0) > 0 for k in CASES)
    checks["quotes"] = audit.get("quote_coverage", 0) >= 0.5
    engine = audit.get("independent_engine", {})
    checks["engine"] = bool(engine.get("checked") and engine.get("agrees"))
    cohort = cohort or read_record(db, "selection.json").get(str(hid), {})
    checks["selection"] = bool(
        cohort.get("history") == history.key and cohort.get("available") and cohort["pbo"] < 0.50
    )
    stage = "screened" if checks["screen"] else verdict["verdict"]
    if checks["screen"] and not all(checks.values()):
        stage = "unconfirmed"
    from mqlab.confirmation import assess_forward
    forward = assess_forward(db,hid,cfg,exp,verdict,audit,all(checks.values()))
    # Do not consult sealed performance until every earlier stage passed.
    if all(checks.values()):
        checks["locked_holdout"] = bool(forward.get("holdout_passed"))
        stage = "paper eligible" if checks["locked_holdout"] else "holdout insufficient"
        if forward["state"] in ("confirmed","degraded"):
            stage=forward["state"]
    return dict(
        id=hid,
        initial=verdict["verdict"],
        stage=stage,
        trials=total,
        score=score,
        checks=checks,
        eligible=all(checks.values()) and stage!="degraded",
        confirmed=stage=="confirmed",
        forward=forward,
        failed=[k for k, v in checks.items() if not v],
        independent_checks=len(replicas),
        stress=scenarios,
        uncertainty=audit.get("uncertainty"),
        engine=engine,
        coverage=audit.get("quote_coverage"),
    )


def session_ids(session_id):
    state = sessions.read(session_id)
    if not state:
        raise ValueError("No research session")
    return [e["hypothesis_id"] for e in state["events"] if e.get("hypothesis_id") and e.get("verdict") != "error"]


def review(db, ids):
    history = trial_history.History(db)
    reports, selection, rows, panels = {}, {}, [], {}
    saved = read_record(db, "selection.json")
    # A filtered review must not shrink a previously evaluated comparison group.
    cohort_ids = set(ids)
    for hid in ids:
        cohort_ids.update(saved.get(str(hid), {}).get("ids", []))
    for hid in sorted(cohort_ids):
        cfg, _, _ = frozen(db, hid)
        record = read_record(db, f"audit-{hid}.json")
        if record.get("frozen") == trial_history.fingerprint(cfg) and record.get("replay_matches"):
            values = pd.Series(record["returns"], dtype=float)
            values.index = pd.to_datetime(values.index)
            panels.setdefault(record["kind"], {})[hid] = values
    for kind, series in panels.items():
        result = validation_stats.overfitting(pd.DataFrame(series))
        reports[kind] = result
        for hid in series:
            selection[str(hid)] = {**result, "history": history.key}
    for hid in ids:
        rows.append(assess(db, hid, history, selection.get(str(hid), {"available": False})))
    saved.update(selection)
    trial_history.save(trial_history.root(db) / "selection.json", saved)
    return {
        "history": history.summary,
        "cohorts": reports,
        "stages": dict(Counter(r["stage"] for r in rows)),
        "rows": rows,
    }


def audit(lab, ids, refresh=False):
    from mqlab import historical_spreads, order_audit

    db = lab.db
    folder = trial_history.root(db)
    if ledger_sync.configured():
        trial_history.refresh(db)
    names, native, daily = set(), [], []
    for hid in ids:
        cfg, _, _ = frozen(db, hid)
        if cfg["kind"] == "intraday":
            native.append(hid)
        elif cfg["interval"] == "1d" and all(
            k.startswith(("alpaca:", "yahoo:", "tiingo:")) for k in cfg["instruments"]
        ):
            daily.append(hid)
            names.update(i.split(":")[1].split("@")[0] for i in cfg["instruments"])
        else:
            raise ValueError(f"#{hid} requires a different market or interval")
    quotes = historical_spreads.collect(folder, names)

    def needed(hid):
        cfg, _, _ = frozen(db, hid)
        return refresh or read_record(db, f"audit-{hid}.json").get("frozen") != trial_history.fingerprint(cfg)

    errors = {}
    for hid in filter(needed, daily):
        try:
            subprocess.run(
                [sys.executable, "-m", "mqlab.verification_worker", str(db.path), str(hid)],
                timeout=600,
                check=True,
                capture_output=True,
            )
        except subprocess.SubprocessError as exc:
            errors[hid] = type(exc).__name__
    native = list(filter(needed, native))
    if native:
        with tempfile.TemporaryDirectory(dir=folder) as scratch:
            cash = lab.history("yahoo:SHY", start="2002-08-01", end=None).close.pct_change(fill_method=None)
            for hid, record, net in order_audit.audits(lab, native, scratch, quotes, cash):
                record["returns"] = {str(k.date()): float(v) for k, v in net.items()}
                trial_history.save(folder / f"audit-{hid}.json", metrics.to_py(record))
    return {**review(db, ids), "errors": errors}


def command(args, display):
    from mqlab import Lab, paths, pipeline, shadow
    from contextlib import closing

    paths.load_env()
    if args.action=="power":
        from mqlab import power
        display(power.plan(args.days,args.decisions_per_year,args.effect,trials=args.trials))
        return 0
    if args.action=="calibrate":
        from mqlab.calibration import calibrate
        display(calibrate(args.simulations,args.seed))
        return 0
    lab = Lab(str(data_dir() / "experiments.sqlite"))
    db = lab.db
    if args.watch is not None and (args.action != "step" or args.watch < 60):
        raise ValueError("Use --watch with step and a polling interval of at least 60 seconds")
    if args.action == "status":
        status=shadow.status(db)
        history=trial_history.History(db)
        for account in status["accounts"]:
            try:
                result=assess(db,account["hid"],history)
                account.update(stage=result["stage"], confirmed=result["confirmed"], forward=result["forward"])
            except (ValueError,KeyError,OSError) as exc:
                account.update(stage="unconfirmed",reason=type(exc).__name__)
        display(status)
        return 0
    if args.action == "step":
        with pipeline._one_at_a_time(trial_history.root(db) / "watch.lock") as mine:
            if not mine:
                raise ValueError("A paper observer is already running")
            return shadow.watch(lab, args.watch, display)
    ids = args.ids or session_ids(args.session)
    if not ids:
        raise ValueError("No completed strategies for this session")
    if args.action=="migrate":
        from mqlab.evidence_migration import migrate
        with pipeline._one_at_a_time(data_dir()/"research/run.lock") as mine:
            if not mine:
                raise RuntimeError("A research worker is active")
            with tempfile.TemporaryDirectory(dir=trial_history.root(db)) as work:
                old, old_temp=os.environ.get("MQLAB_ROUND_CACHE"),tempfile.tempdir
                os.environ["MQLAB_ROUND_CACHE"]=work
                tempfile.tempdir=work
                try:
                    result=migrate(lab,ids)
                finally:
                    tempfile.tempdir=old_temp
                    if old is None:
                        os.environ.pop("MQLAB_ROUND_CACHE",None)
                    else:
                        os.environ["MQLAB_ROUND_CACHE"]=old
            shadow.register_accounts(db,ids,pd.Timestamp.now(tz="UTC"))
            if ledger_sync.configured():
                trial_history.refresh(db)
            review(db,ids)
    elif args.action in ("enroll", "stop"):
        with pipeline._one_at_a_time(trial_history.root(db) / "paper.lock") as mine:
            if not mine:
                raise ValueError("A paper update is in progress")
            if args.action == "enroll":
                result = shadow.enroll(db, ids, pd.Timestamp.now(tz="UTC"))
            else:
                with closing(shadow.connect(db)) as conn, conn:
                    conn.executemany("UPDATE accounts SET enabled=0 WHERE hid=?", [(hid,) for hid in ids])
                result = shadow.status(db)
    elif args.action == "audit":
        with pipeline._one_at_a_time(data_dir() / "research/run.lock") as mine:
            if not mine:
                raise ValueError("Another research worker is active")
            result = audit(lab, ids, args.refresh)
    else:
        if args.refresh and ledger_sync.configured():
            trial_history.refresh(db)
        result = review(db, ids)
    display(result)
    return int(bool(result.get("errors")))
