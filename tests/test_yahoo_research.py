"""Yahoo intraday chart conventions and discovery by the agent research pipeline."""
import pandas as pd
import pytest

from mqlab.adapters.yahoo import Yahoo, _hourly_universes
from mqlab.experiments import literature, proposers, workflow
from mqlab.types import DataKind


def chart(local_times, closes):
    stamps = pd.DatetimeIndex(local_times, tz="America/New_York")
    quotes = {key: closes for key in ("open", "high", "low", "close")}
    return {
        "meta": {"instrumentType": "ETF", "currency": "USD", "exchangeTimezoneName": "America/New_York"},
        "timestamp": [int(t.timestamp()) for t in stamps],
        "indicators": {"quote": [{**quotes, "volume": [120] * len(stamps)}]},
    }


def test_hourly_stamps_survive_dst_and_exclude_open_bars_and_stray_ticks():
    data = chart(["2026-03-06 09:00", "2026-03-06 09:30", "2026-03-06 15:30", "2026-03-06 16:00",
                  "2026-03-09 09:30", "2026-03-09 10:30", "2026-03-09 10:46"], [1, 99, 100, 1, 98, 1, 1])
    data["events"] = {"dividends": {"payment": {"date": data["timestamp"][4], "amount": 2}}}
    now = pd.Timestamp("2026-03-09 14:46", tz="UTC")
    bars = Yahoo._intraday(data, 60, now - pd.Timedelta(days=8), now, now)
    assert list(bars.index) == list(pd.to_datetime(["2026-03-06 14:30", "2026-03-06 20:30", "2026-03-09 13:30"], utc=True))
    assert bars.close_raw.tolist() == [99, 100, 98]
    assert bars.close.tolist() == pytest.approx([97.02, 98, 98])
    assert bars.volume.tolist() == [120, 120, 120]
    assert Yahoo().annualization("1h") == 7 * 252


def test_short_session_missing_quotes_and_exclusive_end():
    data = chart(["2025-11-28 09:30", "2025-11-28 09:45", "2025-11-28 10:00", "2025-11-28 12:45",
                  "2025-11-28 13:00", "2025-12-01 09:30"], [5, 6, None, 8, 9, 10])
    start = pd.Timestamp("2025-11-28 14:45", tz="UTC")
    end = pd.Timestamp("2025-12-01 14:30", tz="UTC")
    bars = Yahoo._intraday(data, 15, start, end, end)
    assert bars.close.tolist() == [6, 8]
    data["meta"]["instrumentType"] = "INDEX"
    with pytest.raises(ValueError, match="US stock or ETF"):
        Yahoo._intraday(data, 15, start, end, end)


@pytest.mark.parametrize("interval, days", [("1h", 730), ("15m", 60), ("5m", 60)])
def test_out_of_retention_is_explicit(interval, days):
    with pytest.raises(ValueError, match=f"last {days} calendar days"):
        Yahoo().fetch("AAPL", DataKind.BARS, pd.Timestamp.now(tz="UTC") - pd.Timedelta(days=days + 1), None, interval)


def test_named_windows_and_overlapping_tickers():
    window = _hourly_universes(pd.Timestamp("2026-12-31", tz="UTC"))["etfs_1h"]
    assert (window["start"], window["end"]) == ("2025-02-01", "2026-12-01")
    groups = workflow.available_universes(["yahoo"])
    spec = {"instruments": ["yahoo:SPY", "yahoo:QQQ"], "strategy": "ts_momentum"}
    assert workflow.validate_spec(spec, groups)["interval"] == "1d"
    hourly = workflow.validate_spec({**spec, "interval": "1h"}, groups)
    assert hourly["start"] == groups["yahoo/etfs_1h"]["start"]
    assert hourly["interval"] == "1h"
    assert len(groups["yahoo/large_stocks_1h"]["instruments"]) == 40
    with pytest.raises(ValueError):
        workflow.validate_spec({**spec, "interval": "1h", "instruments": ["yahoo:SPY", "yahoo:EWJ"]}, groups)


def test_published_effects_match_the_right_instruments():
    from mqlab.experiments.db import ExperimentDB
    groups = workflow.available_universes(["yahoo"])
    db = ExperimentDB(":memory:")
    try:
        offered = {e["key"]: e["universes"] for e in literature.untested(db, groups)}
    finally:
        db.close()
    assert offered["santa_claus_rally"] == offered["index_volume_reversal"] == ["yahoo/multi_asset_etfs"]
    assert offered["country_momentum"] == offered["winter_country_equities"] == ["yahoo/country_etfs"]
    idea = {"title": "Holiday test", "reason": "Calendar premium", "universe": "yahoo/multi_asset_etfs",
            "published_effect": "santa_claus_rally", "instruments": ["yahoo:GLD"]}
    with pytest.raises(ValueError, match="requires instruments"):
        proposers.check_proposal(idea, groups, set())
    assert proposers.check_proposal({**idea, "instruments": ["yahoo:SPY"]}, groups, set())["instruments"] == ["yahoo:SPY"]


@pytest.mark.live
def test_hourly_backtest_on_real_regular_session_bars(lab):
    end = pd.Timestamp.now(tz="UTC").normalize()
    start = end - pd.Timedelta(days=28)
    bars = lab.history("yahoo:SPY", start=start, end=end, interval="1h", refresh=True)
    local = bars.index.tz_convert("America/New_York")
    assert len(bars) >= 70 and (local.minute == 30).all() and local.hour.min() == 9 and local.hour.max() == 15
    result = lab.backtest("buy_and_hold", ["yahoo:SPY"], start=start, end=end, interval="1h")
    assert result.n_trades > 0 and result.metrics["n_periods"] == len(bars) - 1
