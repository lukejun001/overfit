"""Seeded controls for the prospective rule. No market data, account, or live ledger writes."""

from __future__ import annotations

from math import sqrt
import numpy as np

from mqlab import power


def statistic(series):
    """Newey-West t-statistic of a mean, one row per candidate."""
    values = np.asarray(series, dtype=float)
    centered = values - values.mean(axis=-1, keepdims=True)
    n = values.shape[-1]
    lag = min(n - 1, ceil_lag(n))
    variance = (centered**2).sum(axis=-1)
    for k in range(1, lag + 1):
        variance += 2 * (1 - k / (lag + 1)) * (centered[..., k:] * centered[..., :-k]).sum(axis=-1)
    return np.divide(
        values.sum(axis=-1), np.sqrt(np.maximum(variance, 0)), out=np.zeros_like(variance), where=variance > 0
    )


def ceil_lag(n):
    return int(np.ceil(4 * (n / 100) ** (2 / 9)))


def histories(rng, count, rho, length):
    while count:
        size = min(count, 256)
        x = rng.standard_normal((size, length + 32))
        # MA(20) approximation to a stationary Gaussian AR(1) with unit unconditional variance.
        noise = x[:, 32:].copy()
        if rho:
            for k in range(1, 21):
                noise += rho**k * x[:, 32 - k : -k]
            noise *= sqrt(1 - rho**2)
        yield noise
        count -= size


def reference(family=39, seed=1731, simulations=32768):
    """Worst-of-three temporal dependence settings, with each path taking all scheduled looks."""
    from mqlab.confirmation import LOOKS

    rng = np.random.default_rng(seed)
    cuts = {}
    for rho in (0.0, 0.3, 0.6):
        maxima = []
        for noise in histories(rng, simulations, rho, 252 * max(LOOKS)):
            maxima.extend(np.maximum.reduce([statistic(noise[:, : 252 * k]) for k in LOOKS]))
        cuts[str(rho)] = float(np.quantile(maxima, 1 - power.ALPHA / family, method="higher"))
    return cuts


def calibrate(simulations=2000, seed=1731):
    from mqlab.confirmation import LOOKS, critical

    if simulations < 100 or seed < 0:
        raise ValueError("Supply at least 100 simulations and a nonnegative seed")
    rng = np.random.default_rng(seed + 1)
    family = 39
    cutoff = critical(family)
    rows = []
    # Passing this statistic is necessary but not sufficient. The other gates can only reduce acceptance.
    for rho in (0.0, 0.3, 0.6):
        for effect in (0.0, 0.5, 1.0, 2.0, 4.0):
            accepted = last = 0
            for noise in histories(rng, simulations, rho, 252 * max(LOOKS)):
                values = noise + effect / sqrt(252)
                tests = np.array([statistic(values[:, : 252 * k]) for k in LOOKS])
                accepted += int((tests.max(axis=0) >= cutoff).sum())
                last += int((tests[-1] >= cutoff).sum())
            rows.append(
                dict(
                    rho=rho,
                    annual_sharpe=effect,
                    histories=simulations,
                    any_checkpoint=accepted,
                    final_checkpoint=last,
                    rate=accepted / simulations,
                )
            )
    return {
        "scope": "necessary forward HAC screen only",
        "seed": seed,
        "family": family,
        "critical": cutoff,
        "training_per_regime": 32768,
        "training_cutoffs": reference(family, seed),
        "independent_validation_histories": len(rows) * simulations,
        "controls": rows,
    }
