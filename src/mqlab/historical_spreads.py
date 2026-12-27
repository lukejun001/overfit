"""Historical market-data-only NBBO samples. Store spread summaries locally, discard quotes."""

from __future__ import annotations

from statistics import median
from concurrent.futures import ThreadPoolExecutor
import pandas as pd

from mqlab import adapters
from mqlab.intraday_data import instant, SYMBOLS
from mqlab.trial_history import save


def sample(names, day, minute, asof=None):
    a = adapters.get("alpaca")
    kwargs = {"asof": asof} if asof else {}

    def fetch(group):
        result = a._get(
            "quotes",
            symbols=",".join(group),
            start=instant(day, minute),
            end=instant(day, minute, 3),
            limit=10000,
            feed="sip",
            **kwargs,
        )
        medians = {}
        for name, rows in (result.get("quotes") or {}).items():
            valid = [
                (q["ap"] - q["bp"]) * 10000 / (q["ap"] + q["bp"])
                for q in rows
                if q.get("ap") and q.get("bp") and 0 < q["bp"] < q["ap"] < 1.1 * q["bp"]
            ]
            if valid:
                medians[name] = median(valid)
        return medians

    with ThreadPoolExecutor(max_workers=4) as pool:
        for found in pool.map(fetch, [names[i : i + 35] for i in range(0, len(names), 35)]):
            yield from found.items()


def collect(directory, names):
    path = directory / "quotes.json"
    import json

    records = json.loads(path.read_text()) if path.exists() else {}
    previous = directory / "quote-symbols.json"
    prior = set(json.loads(previous.read_text())) if previous.is_file() else set()
    names = set(names) | prior
    for category, dates, minutes, symbols, asof in [
        (
            "daily",
            [
                f"{year}-06-{day}"
                for year, day in enumerate(["07", "07", "07", "06", "04", "07", "07", "07", "06", "05"], 2016)
            ],
            [945],
            sorted(names),
            None,
        ),
        ("intraday", ["2023-12-05", "2024-06-06", "2024-12-05", "2025-06-05"], [585, 720, 945], SYMBOLS, "2015-12-31"),
    ]:
        for day in dates:
            for minute in minutes:
                key = f"{category}/{day}/{minute}"
                if key not in records or (category == "daily" and names != prior):
                    records[key] = dict(sample(symbols, day, minute, asof))
                    save(path, records)
                    print(key, len(records[key]), flush=True)
    save(previous, sorted(names))
    return records


def dated_spreads(records, prices, models):
    """Use only prior samples. Earlier observations retain their symbol-specific original model."""
    panels = {key.split("/")[1]: readings for key, readings in records.items() if key.startswith("daily/")}
    daily = pd.DataFrame.from_dict(panels, orient="index")
    daily.index = pd.to_datetime(daily.index, utc=True) + pd.Timedelta(days=1)
    daily = daily.sort_index().ffill().reindex(prices.index, method="ffill")
    spread = pd.DataFrame(index=prices.index)
    for name in prices.columns:
        symbol = name.split(":")[-1].split("@")[0]
        spread[name] = daily[symbol] if symbol in daily else float("nan")
    return spread
