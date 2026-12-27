"""Cheap-edge study, 2026-12-19: are there ideas whose costs are near zero, and do they survive the judge?

Four parts, each run against a COPY of the experiments database given on the command line (so the scheduled research
run's ledger is never written to, and the bar later ideas must clear is not raised by this study unless the owner
re-runs it on the real ledger):

  A. trade-less overlay: every built-in-strategy experiment in the ledger is re-run gross (no costs), net (as judged),
     and net with a no-trade band. Which ones were profitable before costs and lost after, and how many of those a band
     turns positive again. Exploratory: a rule rescued here still has to pass the judge's luck test as a new idea.
  B. slow risk premia: `risk_premia_blend` (fixed literature settings, monthly) judged by the lab's own judge on the
     multi-asset ETF and futures universes.
  C. getting paid: the lab's three promising cash-and-carry ideas (BTC and ETH, Binance spot vs Hyperliquid perp,
     judged 2023-07 to 2026-11) replicated once each on venues and dates they never saw: Binance spot vs Binance USD-M
     perpetual, 2020-01 to 2023-06.
  D. futures roll yield: short the front VIX future while it is in contango (the volatility risk premium), on individual
     Cboe contracts with every roll charged, judged against holding the same contract long.

    python research/cheap_edges_2026_12_19.py <copy-of-experiments.sqlite> [--part A|B|C|D]
"""
from __future__ import annotations

import argparse
import dataclasses
import json
import sys
import time
from pathlib import Path

import numpy as np
import pandas as pd

from mqlab import strategies
from mqlab.api import Lab
from mqlab.costs import ZERO
from mqlab.experiments import workflow
from mqlab.metrics import sharpe

OUT = Path(__file__).with_suffix(".json")
BANDS = (0.02, 0.05, 0.10)


def part_a(lab: Lab) -> dict:
    rows = lab.db.rows("SELECT id, hypothesis_id, strategy, params, instruments, start, end, interval, status FROM experiments")
    rows = [r for r in rows if r["status"] == "ok" and r["strategy"] in strategies.STRATEGIES
            and strategies.STRATEGIES[r["strategy"]].family != "benchmark"]
    groups: dict[tuple, list] = {}
    for r in rows:
        groups.setdefault((tuple(r["instruments"]), str(r["start"]), str(r["end"]), r["interval"]), []).append(r)
    out, failed = [], 0
    for (instruments, start, end, interval), exps in groups.items():
        needs = any("funding" in strategies.STRATEGIES[e["strategy"]].needs for e in exps)
        try:
            data = lab.backtest_inputs(list(instruments), start, end, interval, needs_funding=needs)
        except Exception as exc:  # data no longer served: counted, not hidden
            failed += len(exps)
            print(f"  skip {len(exps)} on {instruments[:3]}: {type(exc).__name__}: {str(exc)[:80]}", file=sys.stderr)
            continue
        free = dataclasses.replace(data, models={k: ZERO.with_(has_funding=v.has_funding, max_participation=v.max_participation)
                                                 for k, v in data.models.items()}, spreads=None)
        ctx = {"periods_per_year": data.periods_per_year, "interval": interval, **({"funding": data.funding} if data.funding is not None else {})}
        for e in exps:
            try:
                w = strategies.run(e["strategy"], data.prices, ctx, **e["params"])
                net = data.run(w, e["strategy"], e["params"])
                gross = free.run(w, e["strategy"], e["params"])
                banded = {b: data.run(w, e["strategy"], e["params"], band=b) for b in BANDS}
            except Exception as exc:
                failed += 1
                print(f"  fail exp {e['id']}: {type(exc).__name__}: {str(exc)[:80]}", file=sys.stderr)
                continue
            ppy = data.periods_per_year
            late = int(len(net.returns) * 0.7)          # the last 30 %: closest to what a forward test would face
            rec = {"experiment": e["id"], "hypothesis": e["hypothesis_id"], "strategy": e["strategy"], "interval": interval,
                   "n_instruments": len(instruments), "gross_sharpe": gross.metrics["sharpe"], "net_sharpe": net.metrics["sharpe"],
                   "turnover": net.metrics.get("annual_turnover"), "cost_per_year": net.metrics["total_cost_frac_of_capital"] / max(net.metrics["years"], 1e-9),
                   "late_net_sharpe": sharpe(net.returns.iloc[late:], ppy)}
            for b, res in banded.items():
                rec[f"band{b}_sharpe"] = res.metrics["sharpe"]
                rec[f"band{b}_turnover"] = res.metrics.get("annual_turnover")
                rec[f"band{b}_late_sharpe"] = sharpe(res.returns.iloc[late:], ppy)
            out.append(rec)
    df = pd.DataFrame(out)
    killed = df[(df.gross_sharpe > 0) & (df.net_sharpe <= 0)]
    summary = {"experiments_rerun": len(df), "could_not_rerun": failed, "gross_positive": int((df.gross_sharpe > 0).sum()),
               "net_positive": int((df.net_sharpe > 0).sum()), "cost_killed": len(killed)}
    for b in BANDS:
        summary[f"cost_killed_rescued_by_band_{b}"] = int((killed[f"band{b}_sharpe"] > 0).sum())
        summary[f"cost_killed_rescued_by_band_{b}_also_last_30pct"] = int(((killed[f"band{b}_sharpe"] > 0) & (killed[f"band{b}_late_sharpe"] > 0)).sum())
        summary[f"median_turnover_cut_band_{b}"] = float((1 - df[f"band{b}_turnover"] / df.turnover.replace(0, np.nan)).median())
        summary[f"all_net_positive_with_band_{b}"] = int((df[f"band{b}_sharpe"] > 0).sum())
    summary["median_sharpe_gain_from_band_0.05"] = float((df["band0.05_sharpe"] - df.net_sharpe).median())
    summary["cost_killed_by_strategy"] = killed.strategy.value_counts().to_dict()
    best = killed.sort_values("band0.05_sharpe", ascending=False).head(12)
    summary["best_rescues_band_0.05"] = best[["experiment", "hypothesis", "strategy", "interval", "gross_sharpe", "net_sharpe",
                                              "band0.05_sharpe", "band0.05_late_sharpe"]].round(3).to_dict("records")
    df.to_csv(OUT.with_name(OUT.stem + "_overlay.csv"), index=False)
    return summary


def part_b(lab: Lab) -> list[dict]:
    universes = workflow.available_universes(["yahoo"])
    results = []
    for key in ("yahoo/multi_asset_etfs", "yahoo/futures_majors"):
        u = universes[key]
        spec = {"strategy": "risk_premia_blend", "grid": {"long_only": [False, True]}, "instruments": u["instruments"],
                "start": u.get("start"), "end": u.get("end") or "2026-11-01", "interval": u["interval"]}
        hyp = {"source": "pilot", "family": "risk_premia", "market_type": u["market_type"],
               "title": f"Multi-premia blend (trend, momentum, value), monthly, inverse-vol, on {key}",
               "rationale": "Slow, published risk premia (12m trend, 12-1 momentum, 5y reversal as value), combined because they are weakly "
                            "correlated, rebalanced monthly with a 2 % no-trade band so costs stay near zero. Fixed literature settings: nothing "
                            "tuned. Falsified by no positive return after removing buy-and-hold exposure out of sample.",
               "spec": spec}
        runs = [("buy_and_hold", {})] + [("risk_premia_blend", {"long_only": lo}) for lo in (False, True)]
        trials = (workflow.backtest_trial(n, p, lambda n=n, p=p: lab.backtest(n, spec["instruments"], spec["start"], spec["end"],
                                                                              spec["interval"], p, band=0.02 if p else 0.0)) for n, p in runs)
        v = workflow.judge_trials(lab.db, hyp, trials, None, workflow.instrument_returns(lab, spec))
        m = v.get("metrics") or {}
        results.append({"universe": key, **{k: v.get(k) for k in ("verdict", "reason", "test_sharpe", "deflated_sharpe", "best_params")},
                        **{k: m.get(k) for k in ("benchmark_test_sharpe", "beats_benchmark_out_of_sample", "beta_to_buy_and_hold",
                                                 "sharpe_after_removing_market_exposure", "share_of_parameter_sets_profitable_oos", "luck_bar_sharpe",
                                                 "best_test_max_drawdown", "best_test_return")}})
    return results


def part_c(lab: Lab) -> list[dict]:
    from mqlab import pipeline
    jobs = [(51, ["binance_spot:BTCUSDT", "binance_futures:BTCUSDT"]), (52, ["binance_spot:ETHUSDT", "binance_futures:ETHUSDT"])]
    out = []
    for hid, instruments in jobs:
        try:
            r = pipeline.replicate(lab, hid, start="2020-01-01", end="2023-06-30", instruments=instruments)
            out.append({k: r.get(k) for k in ("hypothesis_id", "title", "params", "instruments", "start", "end", "days", "trades", "sharpe",
                                              "total_return", "max_drawdown", "t_stat", "t_stat_after_removing_market_exposure", "needed_t_stat",
                                              "replicated", "dates", "verdict_before", "verdict", "costs")})
        except Exception as exc:
            out.append({"hypothesis_id": hid, "instruments": instruments, "error": f"{type(exc).__name__}: {exc}"})
    return out


def vx_roll_weights(closes: pd.DataFrame, size: float, threshold: float | None, roll_days: int = 5) -> pd.DataFrame:
    """Hold `size` of equity in the front monthly VX contract (negative = short), rolled `roll_days` business days before
    expiry into the next one. With a `threshold` the short is held only while the front contract trades at least that far
    above spot VIX (contango: the future rolls down toward spot); otherwise flat. Expiries are calendar facts known in
    advance; prices are used up to the bar itself only. The VIX column is a reference and is never held."""
    vix_col = next(c for c in closes.columns if c.endswith(":VIX"))
    contracts = sorted((pd.Timestamp(c.split("VX_")[1], tz="UTC"), c) for c in closes.columns if ":VX_" in c)
    expiries = np.array([e.tz_localize(None).date() for e, _ in contracts], dtype="datetime64[D]")
    days = closes.index.tz_convert("UTC").tz_localize(None).normalize().to_numpy().astype("datetime64[D]")
    w = pd.DataFrame(0.0, index=closes.index, columns=closes.columns)
    vix = closes[vix_col].to_numpy(dtype=float)
    for t, d in enumerate(days):
        left = np.busday_count(d, expiries)
        k = np.flatnonzero(left > roll_days)
        if not len(k):
            continue
        col = contracts[k[0]][1]
        fut = closes[col].iat[t]
        if not np.isfinite(fut) or fut <= 0:
            continue
        if threshold is not None:
            if not (np.isfinite(vix[t]) and vix[t] > 0 and fut / vix[t] - 1.0 >= threshold):
                continue
        w.iat[t, w.columns.get_loc(col)] = size
    w[vix_col] = 0.0
    return w


def part_d(lab: Lab) -> dict:
    """Futures roll yield: short the front VIX future (the volatility risk premium), individual contracts, rolls charged."""
    vx = lab.adapter("cboe_vx")
    start, end = "2013-06-01", "2026-11-01"
    instruments = ["cboe_vx:VIX"] + [f"cboe_vx:{s}" for s in vx.contract_symbols("2013-06-15", "2027-01-01")]
    data = lab.backtest_inputs(instruments, start, end, "1d", liquidity=True)
    size = 0.25          # a quarter of the account short: the front contract has risen ~100 % in a day (5 Feb 2018)
    grid = [("vx_roll_carry", {"size": -size, "contango_threshold": th}) for th in (0.0, 0.05)]
    spec = {"strategy": "vx_roll_carry", "grid": {"size": [-size], "contango_threshold": [0.0, 0.05]}, "instruments": instruments,
            "start": start, "end": end, "interval": "1d"}
    hyp = {"source": "pilot", "family": "carry", "market_type": "volatility",
           "title": "VIX futures roll-down: short the front monthly VX while it trades above spot VIX, rolled 5 days before expiry",
           "rationale": "Volatility risk premium: VX futures sit above spot VIX most of the time and roll down toward it, because buyers pay for "
                        "crash insurance. Short a quarter of the account in the front contract only while it is in contango by the threshold; "
                        "individual contracts, rolls and fees charged. Benchmark: the same contract held LONG and rolled (the market here). "
                        "Falsified by no positive return after costs, or nothing left after removing exposure to the front contract.",
           "spec": spec}
    trials = [workflow.backtest_trial("buy_and_hold", {}, lambda: data.run(vx_roll_weights(data.prices, size, None), "buy_and_hold", {}),
                                      meta={"benchmark": "front VX held long and rolled (not equal-weight buy-and-hold of every contract)"})]
    for name, p in grid:
        trials.append(workflow.backtest_trial(name, p, lambda p=p: data.run(vx_roll_weights(data.prices, p["size"], p["contango_threshold"]), name, p)))
    always_short = data.run(vx_roll_weights(data.prices, -size, None), "always_short", {})
    v = workflow.judge_trials(lab.db, hyp, trials, None, None)
    m = v.get("metrics") or {}
    return {**{k: v.get(k) for k in ("verdict", "reason", "test_sharpe", "deflated_sharpe", "best_params")},
            **{k: m.get(k) for k in ("benchmark_test_sharpe", "beta_to_buy_and_hold", "sharpe_after_removing_market_exposure", "luck_bar_sharpe")},
            "always_short_unfiltered": {k: always_short.metrics.get(k) for k in ("sharpe", "cagr", "max_drawdown", "annual_turnover", "worst_day")}
            | {"cost_per_year": always_short.metrics["total_cost_frac_of_capital"] / always_short.metrics["years"],
               "worst_day": float(always_short.returns.min()), "worst_day_date": str(always_short.returns.idxmin().date())},
            "trials": [{"params": t.params, **({k: t.result.metrics.get(k) for k in ("sharpe", "cagr", "max_drawdown", "annual_turnover")}
                                                 | {"cost_per_year": t.result.metrics["total_cost_frac_of_capital"] / t.result.metrics["years"],
                                                    "worst_day": float(t.result.returns.min())} if t.result else {"error": t.error})}
                       for t in trials]}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("db")
    ap.add_argument("--part", choices=["A", "B", "C", "D"], action="append")
    args = ap.parse_args()
    if Path(args.db).resolve() == (Path(__file__).parents[1] / "data" / "experiments.sqlite").resolve():
        sys.exit("give a copy of the experiments database, not the live one")
    lab = Lab(args.db)
    for part, fn in (("A", part_a), ("B", part_b), ("C", part_c), ("D", part_d)):
        if args.part and part not in args.part:
            continue
        t = time.time()
        print(f"part {part} ...", file=sys.stderr)
        result = fn(lab)
        print(f"part {part} done in {time.time() - t:.0f}s", file=sys.stderr)
        report = json.loads(OUT.read_text()) if OUT.exists() else {}     # re-read: parts may run in parallel processes
        report[part] = result
        OUT.write_text(json.dumps(report, indent=2, default=str))
    print(json.dumps({k: report[k] for k in (args.part or report)}, indent=2, default=str)[:20000])


if __name__ == "__main__":
    main()
