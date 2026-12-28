"""Precommitted validation windows. The effect is annualized excess return / residual volatility."""

from __future__ import annotations

from math import ceil, isfinite, sqrt
from statistics import NormalDist

import pandas as pd

NORMAL = NormalDist()
YEAR = 252
ALPHA = 0.025
TARGET_POWER = 0.80
DEFAULT_EFFECT = 1.0


def plan(days, decisions_per_year, effect=DEFAULT_EFFECT, *, trials=1, alpha=ALPHA, critical_value=None):
    """IID Gaussian planning approximation, with a separate lower bound on opportunities.

    The realized evidence also has to pass the block bootstrap. Annual decisions means
    distinct days with a nontrivial change, never the number of symbols in a rebalance.
    """
    if not isinstance(days, int) or days < 1 or not 0 < decisions_per_year <= YEAR:
        raise ValueError("Supply positive daily history and 1–252 decision days per year")
    if not isfinite(effect) or effect <= 0 or trials < 1 or not 0 < alpha < 0.5:
        raise ValueError("Invalid effect, trial count or significance level")
    z = critical_value if critical_value is not None else NORMAL.inv_cdf(1 - alpha / trials)
    target = z + NORMAL.inv_cdf(TARGET_POWER)
    precision = ceil(YEAR * (target / effect) ** 2)
    minimum = max(YEAR, ceil(20 * YEAR / decisions_per_year), 504 if decisions_per_year <= 6 else 0)
    required = max(minimum, precision)
    return dict(
        days=days,
        decisions_per_year=decisions_per_year,
        effect=effect,
        trials=trials,
        expected_decisions=days * decisions_per_year / YEAR,
        target_power=TARGET_POWER,
        minimum_days=minimum,
        target_days=required,
        additional_days=max(0, required - days),
        minimum_detectable_sharpe=target * sqrt(YEAR / days),
        estimated_power=NORMAL.cdf(effect * sqrt(days / YEAR) - z) if days >= minimum else 0.0,
        achievable=days >= minimum,
        adequately_powered=days >= required,
    )


def reserve(index, decisions_per_year=126, effect=DEFAULT_EFFECT):
    """Only dates and declared assumptions influence the cutoff. Keep at least 60% for development."""
    dates = pd.DatetimeIndex(index).normalize()
    if not len(dates) or not dates.is_monotonic_increasing:
        raise ValueError("Need a nonempty ordered calendar")
    unique = dates.unique()
    n = len(unique)
    target = plan(n, decisions_per_year, effect)
    size = max(1, round(0.15 * n))
    if n >= YEAR:
        size = max(size, min(int(0.40 * n), target["target_days"]))
    boundary = int(dates.searchsorted(unique[-size]))
    return {
        **plan(size, decisions_per_year, effect),
        "available_days": n,
        "reserved_periods": len(dates) - boundary,
        "first_locked": str(unique[-size].date()),
        "minimum_history": ceil(target["minimum_days"] / 0.40),
        "recommended_history": ceil(target["target_days"] / 0.40),
    }


def thresholds(index, spec):
    p = reserve(index, spec.get("decisions_per_year", 126), spec.get("target_sharpe", DEFAULT_EFFECT))
    fraction = 0.15 if round(0.15 * len(index)) == p["reserved_periods"] else p["reserved_periods"] / len(index)
    return {"holdout": fraction, "power_plan": p}
