"""Uncertainty on trading dates, and combinatorial selection bias on aligned candidate panels."""

from __future__ import annotations

from itertools import combinations
import math

import numpy as np
import pandas as pd


def daily(series):
    return (1 + series).groupby(series.index.normalize()).prod() - 1


def interval(returns, block=20, draws=2000):
    """Moving-block percentile interval for annualized arithmetic return. Never split a trading day."""
    values = np.asarray(returns, dtype=float)
    n = len(values)
    if n < 2 * block or not np.isfinite(values).all():
        return None
    rng = np.random.default_rng(1731)
    # Circular block sums avoid allocating a draws x observations matrix.
    sums = np.r_[0.0, np.cumsum(np.r_[values, values[:block]])]
    starts = rng.integers(0, n, size=(draws, math.ceil(n / block)))
    lengths = np.full(starts.shape[1], block)
    lengths[-1] = n - block * (len(lengths) - 1)
    means = (sums[starts + lengths] - sums[starts]).sum(axis=1) / n
    lo, hi = np.quantile(means * 252, [0.025, 0.975])
    return {"block_days": block, "draws": draws, "lower": float(lo), "upper": float(hi)}


def evidence(net, benchmark, decisions, cash=None):
    """Compare to a contemporaneous beta-matched investment plus the balance in the cash proxy."""
    r = daily(net)
    b = daily(benchmark).reindex(r.index)
    rf = pd.Series(0.0, index=r.index) if cash is None else cash.reindex(r.index)
    good = pd.concat([r, b, rf], axis=1).dropna()
    if len(good) < 2:
        return {"passed": False, "reason": "insufficient aligned observations", "days": len(good)}
    x = (good.iloc[:, 1] - good.iloc[:, 2]).to_numpy()
    y = (good.iloc[:, 0] - good.iloc[:, 2]).to_numpy()
    beta = float(np.cov(x, y)[0, 1] / np.var(x, ddof=1)) if np.var(x) else 0.0
    residual = y - beta * x
    moves = decisions.groupby(decisions.index.normalize()).max().reindex(good.index, fill_value=False)
    opportunities = int(moves.sum())
    block = 252 if opportunities * 252 / len(good) <= 6 else 20
    raw_ci = interval(good.iloc[:, 0], block)
    adjusted_ci = interval(residual, block)
    passed = bool(
        len(good) >= 0.95 * len(r)
        and len(good) >= 252
        and opportunities >= 20
        and raw_ci
        and adjusted_ci
        and raw_ci["lower"] > 0
        and adjusted_ci["lower"] > 0
    )
    return {
        "days": len(good),
        "decision_days": opportunities,
        "beta": beta,
        "net_ci": raw_ci,
        "excess_ci": adjusted_ci,
        "annual_excess": float(residual.mean() * 252),
        "passed": passed,
    }


def overfitting(panel, blocks=8):
    """CSCV: rank the best training Sharpe in the complementary half, across all symmetric partitions."""
    if blocks < 4 or blocks % 2:
        raise ValueError("Use an even number of blocks, at least four")
    complete = panel.sort_index().dropna()
    if complete.shape[1] < 4 or len(complete) < blocks * 20:
        return {"available": False, "days": len(complete), "candidates": complete.shape[1]}
    chunks = np.array_split(complete.to_numpy(dtype=float), blocks)
    ranks = []

    def scores(parts):
        sample = np.concatenate(parts)
        sd = sample.std(axis=0, ddof=1)
        return np.divide(sample.mean(axis=0), sd, out=np.full_like(sd, -np.inf), where=sd > 0)

    for chosen in combinations(range(blocks), blocks // 2):
        train = scores([chunks[i] for i in chosen])
        test = scores([chunk for i, chunk in enumerate(chunks) if i not in chosen])
        if not np.isfinite(train).any():
            continue
        winners = test[train == train.max()]
        ranks.append(float(np.mean([((test < w).sum() + 0.5 * (test == w).sum()) / len(test) for w in winners])))
    if not ranks:
        return {"available": False, "reason": "no variable returns"}
    return {
        "available": True,
        "pbo": float(np.mean(np.array(ranks) <= 0.5)),
        "splits": len(ranks),
        "start": str(complete.index[0].date()),
        "end": str(complete.index[-1].date()),
        "days": len(complete),
        "candidates": complete.shape[1],
        "ids": list(complete.columns),
    }
