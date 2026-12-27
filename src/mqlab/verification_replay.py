"""Frozen rules, historical stress cases and independent execution checks on development data."""

from __future__ import annotations

from hashlib import sha256

import numpy as np

from mqlab import pipeline, strategies
from mqlab.calendar_features import calendar_frame
from mqlab.engines import nautilus, vector
from mqlab.experiments import workflow
from mqlab.historical_spreads import dated_spreads
from mqlab.metrics import to_py
from mqlab.paths import generated_code_file
from mqlab.trial_history import fingerprint
from mqlab.validation_stats import evidence


def frozen(db, hid):
    row = db.hypothesis(hid)
    v = db.latest_verdict(hid)
    if not v or not v["best_experiment_id"]:
        raise ValueError("No completed trial")
    e = db.rows("SELECT * FROM experiments WHERE id=? AND hypothesis_id=?", (v["best_experiment_id"], hid))[0]
    config = {key: e[key] for key in ("strategy", "params", "instruments", "interval", "start", "end")}
    config.update(
        kind="builtin",
        gross_limit=float(e["meta"].get("gross_target_limit", 1)),
        capital=float(e["meta"].get("capital", 50000)),
        experiment_id=e["id"],
        needs_funding=bool(row["spec"].get("has_funding")),
    )
    if e["strategy"] == "generated":
        config.update(kind="generated", code_path=e["meta"]["code_path"], code_sha256=e["meta"]["code_sha256"])
        if sha256(generated_code_file(config["code_path"]).read_bytes()).hexdigest() != config["code_sha256"]:
            raise ValueError("Frozen signal hash mismatch")
    if e["engine"] == "intraday":
        config.update(kind="intraday", rules=dict(row["spec"], title=row["title"], reason=row["rationale"]))
    return config, e, v


def inputs(lab, cfg, end, refresh=False):
    data = lab.backtest_inputs(
        cfg["instruments"], cfg["start"], end, cfg["interval"], refresh=refresh, needs_funding=cfg["needs_funding"]
    )
    if cfg["kind"] == "generated":
        source = generated_code_file(cfg["code_path"]).read_text()
        # The common price/calendar-only case avoids fetching unrelated news, filings and option series.
        if any(
            k in source for k in ("context", "fundamental", "insider", "earnings", "short_interest", "cot_", "auction")
        ):
            data.features = lab.signal_features(
                cfg["instruments"], data.prices.index, cfg["start"], end, cfg["interval"], refresh
            )
        else:
            data.features = {"calendar": calendar_frame(data.prices.index, cfg["interval"])}
            for field in ("open", "high", "low"):
                data.features[field] = lab.panel(cfg["instruments"], cfg["start"], end, cfg["interval"], field).reindex(
                    data.prices.index
                )
    return data


def crosscheck(lab, cfg, weights, data):
    if cfg["needs_funding"] or data.funding is not None:
        return {"checked": False, "reason": "Nautilus has no funding replay"}
    bars = {
        i: lab.history(i, "bars", cfg["start"], cfg["end"], cfg["interval"]).loc[: data.prices.index[-1]]
        for i in cfg["instruments"]
    }
    second = nautilus.run_weights(
        bars,
        weights,
        data.models,
        interval=cfg["interval"],
        capital=cfg["capital"],
        periods_per_year=data.periods_per_year,
    )
    return second


def execution_case(data, weights, cfg, case, history):
    models = data.models
    spreads = data.spreads
    capital = cfg["capital"]
    delay, fraction = 1, 1.0
    if case in ("double_cost", "triple_cost"):
        x = 2 if case == "double_cost" else 3
        fields = (
            "fee_bps",
            "fee_per_unit",
            "min_fee",
            "half_spread_bps",
            "half_spread_abs",
            "impact_coeff",
            "slippage_bps",
            "borrow_bps_annual",
            "financing_bps_annual",
        )
        models = {s: m.with_(**{k: getattr(m, k) * x for k in fields}) for s, m in models.items()}
        if spreads is not None:
            spreads = spreads * x
    elif case == "delayed":
        delay = 2
    elif case == "partial":
        fraction = 0.5
    elif case == "missed":
        weights = weights.copy()
        rng = np.random.default_rng(742)
        # Withdraw 10% of entry instructions, keeping exits.
        weights = weights.mask((weights.abs() > 0) & (rng.random(weights.shape) < 0.1))
    elif case == "no_shorts":
        weights = weights.clip(lower=0)
    elif case == "expensive_borrow":
        models = {s: m.with_(borrow_bps_annual=max(m.borrow_bps_annual, 1000)) for s, m in models.items()}
    elif case == "observed_spreads":
        spreads = history
    elif case in ("small", "large"):
        capital *= 0.2 if case == "small" else 5
    elif case != "base":
        raise ValueError("Unknown execution case")
    return vector.run_weights(
        data.prices,
        weights,
        models,
        volumes=data.volumes,
        funding=data.funding,
        multipliers=data.multipliers,
        capital=capital,
        periods_per_year=data.periods_per_year,
        lag=delay,
        gross_target_limit=cfg["gross_limit"] if cfg["kind"] == "generated" else None,
        bars_per_day=data.bars_per_day,
        spreads=spreads,
        fill_fraction=fraction,
    )


CASES = (
    "base",
    "double_cost",
    "triple_cost",
    "delayed",
    "partial",
    "missed",
    "no_shorts",
    "expensive_borrow",
    "small",
    "large",
    "observed_spreads",
)


def daily_audit(lab, hid, quotes, cash):
    cfg, exp, v = frozen(lab.db, hid)
    if cfg["kind"] == "intraday" or cfg["interval"] != "1d" or not v["details"].get("single_setting"):
        raise ValueError("Use a single frozen daily rule for this replay")
    full = inputs(lab, cfg, cfg["end"])
    edges, dev = workflow.sample_plan(len(full.prices) - 1, v["details"]["thresholds"], full.periods_per_year, True)
    data = full.head(dev + 1)
    index = data.prices.index[edges[0] + 1 :]
    weights = pipeline._frozen_weights(lab, cfg, data)
    benchmark = data.run(strategies.run("buy_and_hold", data.prices), "buy_and_hold", {}, capital=cfg["capital"])
    history = dated_spreads(quotes, data.prices, data.models)
    outcomes = {}
    for key in CASES:
        result = execution_case(data, weights, cfg, key, history)
        segment = result.returns.loc[index]
        outcomes[key] = float((1 + segment).prod() - 1)
        if key == "base":
            base = result
    realized = base.returns.loc[index]
    benchmark_r = benchmark.returns.loc[index]
    inactive = 1 - base.weights.abs().sum(axis=1).shift().reindex(index).clip(upper=1)
    funded = realized + inactive * cash.reindex(index).fillna(0)
    decisions = base.turnover.loc[index] > 0.0001
    uncertainty = evidence(funded, benchmark_r, decisions, cash)
    try:
        second = crosscheck(lab, cfg, weights, data)
        if isinstance(second, dict):
            comparison = second
        else:
            other = second.returns.reindex(index)
            second_return = float((1 + other).prod() - 1)
            corr = float(realized.corr(other))
            comparison = {
                "checked": True,
                "engine": "NautilusTrader",
                "return": second_return,
                "correlation": corr,
                "agrees": bool(corr >= 0.95 and second_return > 0 and outcomes["base"] > 0),
                "limitations": second.meta.get("not_modelled", []),
            }
    except Exception as exc:
        comparison = {"checked": False, "reason": type(exc).__name__}
    original = exp["metrics_test"]["total_return"]
    match = abs(original - outcomes["base"]) < 0.0001
    record = dict(
        frozen=fingerprint(cfg),
        replay_matches=match,
        scenarios=outcomes,
        uncertainty=uncertainty,
        independent_engine=comparison,
        quote_coverage=float(history.loc[index].notna().mean().mean()),
        benchmark_return=float((1 + benchmark_r).prod() - 1),
        original=original,
        start=str(index[0].date()),
        end=str(index[-1].date()),
        cash_proxy="SHY",
        net_with_cash=float((1 + funded).prod() - 1),
    )
    return to_py(record), realized
