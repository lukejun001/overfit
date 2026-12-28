"""Run one registered intraday experiment and save only the walk-forward trace."""
from __future__ import annotations

import hashlib
import json
import os
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory

import pandas as pd

from mqlab.engines import BacktestResult, vector
from mqlab.engines.intraday import simulate_day
from mqlab.experiments import workflow
from mqlab.intraday_data import SYMBOLS, OPEN, Tape, sessions
from mqlab.intraday_scan import Candidate, Rules, scan
from mqlab.intraday_signals import regime_days
from mqlab.metrics import max_drawdown, summarize, to_py
from mqlab.paths import data_dir

def benchmark(tape, days, index, capital):
    closes = {bar["t"][:10]: bar["c"] for bar in tape.benchmark(days)}
    series = pd.DataFrame({"SPY": [closes[d.date().isoformat()] for d in index]}, index=index)
    weights = pd.DataFrame(float("nan"), columns=series.columns, index=index)
    weights.iloc[0] = 1.0
    cost = tape.adapter.cost_model(tape.adapter.instrument("SPY"))
    return vector.run_weights(series, weights, cost, capital=capital, lag=0, periods_per_year=252)


def replay(tape, rules, days, selected, progress, *, replication=False, thresholds=None):
    """Compound within each evaluation period. Start the walk-forward sample at the specified capital."""
    edges, boundary = workflow.sample_plan(len(selected), thresholds or workflow.DEFAULT_THRESHOLDS, 252, single_setting=True)
    if replication:
        edges, boundary = [0, len(selected)], len(selected)
    seed = max(d for d in days if d < rules.start)
    index = pd.to_datetime([seed, *selected], utc=True)
    spy = benchmark(tape, days, index, rules.capital)
    models = {s: tape.adapter.cost_model(tape.adapter.instrument(s + "@2015")) for s in SYMBOLS}
    net, stats, trades = [0.0], [], []
    digest = hashlib.sha256()
    capital = rules.capital
    active_days = regime_days(tape, days, rules.regime)
    for i, (day, candidates) in enumerate(selected.items()):
        if i in (edges[0], boundary):
            capital = rules.capital
        close = days[day]
        records = tape.replay(day, close, [c.symbol for c in candidates])
        if candidates and not records:
            raise ValueError(f"Missing session history on {day}")
        digest.update(day.encode())
        digest.update(json.dumps([asdict(c) for c in candidates], sort_keys=True).encode())
        digest.update(json.dumps(records, sort_keys=True, separators=(",", ":")).encode())
        book = simulate_day(day, capital, close, rules, candidates if day in active_days else [], models, records)
        net.append(book.pnl / capital)
        trades.extend(book.trades)
        stats.append(dict(day=day, candidates=len(book.candidates), trades=len(book.trades),
                          gross=sum(t["gross"] for t in book.trades),
                          missing_symbols=sum(not records.get(c.symbol) for c in candidates),
                          missing_held_minutes=book.missing_held_minutes, halted=book.stopped,
                          turnover=book.turnover / capital, exposure=book.exposure / (close - OPEN),
                          capital=capital, pnl=book.pnl, ending=capital + book.pnl, net_return=net[-1],
                          spy_return=spy.returns.iloc[i+1]))
        capital += book.pnl
        if capital <= 0:
            raise ValueError("Portfolio exhausted before the end of the test")
        if (i + 1) % 100 == 0:
            progress(f"Replayed {i+1} of {len(selected)} sessions")

    daily = pd.DataFrame(stats)
    returns = pd.Series(net, index=index)
    equity = rules.capital * (1 + returns).cumprod()
    totals = {k: sum(t[k] for t in trades) for k in ("fees", "friction", "borrow")}
    meta = dict(capital=rules.capital, lag=1, periods_per_year=252, liquidity_constrained=True, funding_applied=False,
                data_manifests=[dict(adapter="alpaca", feed="sip", adjustment="raw", interval="1m",
                                     sha256=digest.hexdigest(), asof="2015-12-31")])
    metrics = summarize(returns.iloc[1:], 252, daily.turnover, daily.exposure)
    metrics["average_holding_minutes"] = sum(t["minutes"] for t in trades) / max(1, len(trades))
    result = BacktestResult("intraday", "minute OHLCV", equity, returns, metrics, costs=totals,
                            n_trades=len(trades), trades=pd.DataFrame(trades), meta=meta,
                            turnover=pd.Series([0., *daily.turnover], index=index))
    test = daily.iloc[edges[0]:boundary].copy()
    test["fold"] = [n for n, (a, b) in enumerate(zip(edges, edges[1:]), 1) for _ in range(a, b)]
    test_dates = set(test.day)
    return result, spy, test, [t for t in trades if t["day"] in test_dates]


def frozen_replay(row, start, end):
    """Unchanged setup on a separate time window. Price data uses only stocks the frozen screen can trade."""
    spec = row["spec"]
    rules = Rules(engine="intraday", title=row["title"], reason=row["rationale"], universe=spec["universe"],
                  start=str(start), end=str(end), **spec["params"])
    days = sessions(rules.start, rules.end)
    if sum(d >= rules.start for d in days) < 60:
        raise ValueError("Replication needs at least 60 trading days")
    from mqlab.intraday_signals import FILTERS
    with TemporaryDirectory(prefix="mqlab-replication-", dir=data_dir()) as tmp:
        tape = Tape(os.environ.get("MQLAB_INTRADAY_SCRATCH") or tmp)
        tape.prepare(days)
        active = regime_days(tape, days, rules.regime)
        watch = scan(tape, days, rules)
        selected = {day: [c for c in group if day in active and FILTERS[rules.condition](c)]
                    for day, group in watch.items()}
        tape.prepare_replay(days, selected)
        result, spy, _, _ = replay(tape, rules, days, selected, lambda msg: None, replication=True)
    return result, spy


def prepare_inputs(tape, days, rules, progress):
    """Reuse only identical scans within this batch. Execution, exits and sizing use independent books."""
    shared = os.environ.get("MQLAB_INTRADAY_SCRATCH")
    if shared:
        keys = ("start", "end", "lookback", "min_price", "min_daily_volume", "min_relative_volume",
                "min_premarket_volume", "min_gap", "max_gap", "top")
        selection = {k: getattr(rules, k) for k in keys}
        selection["side"] = rules.side if rules.setup == "opening_range_breakout" else "both"
        signature = hashlib.sha256(json.dumps([SYMBOLS, selection], sort_keys=True).encode()).hexdigest()
        path = Path(shared) / f"selection-{signature}.json"
        if path.exists():
            progress("Reusing the batch's opening scan and minute histories")
            cached = json.loads(path.read_text(encoding="utf-8"))
            return {day: [Candidate(**row) for row in group] for day, group in cached.items()}
    progress("Collecting premarket and opening bars")
    tape.prepare(days)
    progress("Ranking stocks using completed opening ranges")
    selected = scan(tape, days, rules)
    progress("Fetching one-minute bars for selected stocks")
    tape.prepare_replay(days, selected)
    if shared:
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(selected, default=asdict), encoding="utf-8")
        tmp.replace(path)
    return selected


def run(lab, config, source, progress):
    from mqlab import power
    config = dict(config)
    frequency = config.pop("decisions_per_year", 126)
    try:
        rules = Rules(**config)
    except (TypeError, AttributeError) as exc:
        raise ValueError("Invalid intraday config. See examples/opening_range.json") from exc
    days = sessions(rules.start, rules.end)
    if sum(d >= rules.start for d in days) < 60:
        raise ValueError("Select at least 60 trading dates")
    params = {k: v for k, v in asdict(rules).items() if k not in ("title", "reason", "engine", "universe", "start", "end")}
    spec = dict(strategy=rules.setup, engine="intraday", universe=rules.universe, start=rules.start, end=rules.end,
                interval="5m", instruments=[f"alpaca:{s}@2015" for s in SYMBOLS], params=params)
    for old in lab.db.hypotheses():
        prior = old["spec"]
        if prior.get("engine") == "intraday" and prior["start"] == rules.start and prior["end"] == rules.end and all(
                prior["params"].get(k, Rules.__dataclass_fields__[k].default) == v for k, v in params.items()):
            raise ValueError(f"This exact experiment is already in the ledger as #{old['id']}.")
    spec["decisions_per_year"] = frequency
    th = {**workflow.DEFAULT_THRESHOLDS, **power.thresholds([d for d in days if d>=rules.start],spec)}
    hypothesis = dict(title=rules.title, rationale=rules.reason, source=source, family="intraday",
                      market_type="equity", spec=spec)
    with TemporaryDirectory(prefix="mqlab-intraday-", dir=data_dir()) as tmp:
        tape = Tape(os.environ.get("MQLAB_INTRADAY_SCRATCH") or tmp)
        selected = prepare_inputs(tape, days, rules, progress)
        result, spy, test, trades = replay(tape, rules, days, selected, progress, thresholds=th)
    trials = [workflow.Trial("buy_and_hold", {}, spy, meta={"benchmark": "SPY"}),
              workflow.Trial(rules.setup, params, result, meta={"signal": "5m", "execution": "1m"})]
    verdict = workflow.judge_trials(lab.db, hypothesis, trials, th)
    dest = data_dir() / "intraday" / str(verdict["hypothesis_id"])
    dest.mkdir(parents=True, exist_ok=True)
    test.to_csv(dest / "daily.csv", index=False)
    pd.DataFrame(trades).to_csv(dest / "trades.csv", index=False)
    report = dict(config=asdict(rules), hypothesis_id=verdict["hypothesis_id"], verdict=verdict["verdict"],
                  drawdown_from_initial_balance=max_drawdown(pd.concat([test.capital.iloc[:1], test.ending])),
                  reason=verdict["reason"], start=test.day.iloc[0], last=test.day.iloc[-1], sessions=len(test),
                  selected=int(test.candidates.sum()), trades=len(trades), winning=sum(t["net"] > 0 for t in trades),
                  gross=sum(t["gross"] for t in trades), net=test.pnl.sum(), ending=test.ending.iloc[-1],
                  costs={k: sum(t[k] for t in trades) for k in result.costs}, risk_halts=int(test.halted.sum()),
                  missing_held_minutes=int(test.missing_held_minutes.sum()), missing_symbols=int(test.missing_symbols.sum()),
                  metrics=summarize(test.net_return, 252), spy=summarize(test.spy_return, 252),
                  trials=verdict["n_trials"], deflated_sharpe=verdict.get("deflated_sharpe"),
                  input_digest=result.meta["data_manifests"][0]["sha256"])
    (dest / "report.json").write_text(json.dumps(to_py(report), indent=2), encoding="utf-8")
    write_dashboard(dest, report, test, trades)
    return {**report, "directory": str(dest)}


def write_dashboard(dest, report, daily, trades):
    page = Path(__file__).with_name("intraday.html").read_text(encoding="utf-8")
    data = {"report": report, "days": daily.to_dict("records"), "trades": trades}
    payload = json.dumps(to_py(data), allow_nan=False, separators=(",", ":")).replace("<", "\\u003c")
    temp = dest / "report.tmp"
    temp.write_text(page.replace("__EXPERIMENT__", payload), encoding="utf-8")
    temp.replace(dest / "report.html")
