"""Order timing, portfolio-level limits, historical screening and isolation of the final holdout."""
from dataclasses import replace
import json
from pathlib import Path

import pytest

from mqlab import Lab, cli, intraday, pipeline
from mqlab.adapters._index_members import UNIVERSE_2015
from mqlab.costs import ZERO, CostModel
from mqlab.engines.intraday import Bar, Order, Session, execution, minute_tape, simulate_day
from mqlab.intraday_data import SYMBOLS, instant, sessions
from mqlab.intraday_scan import Candidate, Rules, scan

CONFIG = Path(__file__).resolve().parents[1] / "examples" / "opening_range.json"
RULES = Rules(**json.loads(CONFIG.read_text()))
DAY = "2024-07-03"
PICK = Candidate("X", 101, 99, 1, 3.0, 5, .01, 15000, 250000, 2000000)


def minute(m, price=102, high=None, low=None, close=None, day=DAY):
    return dict(t=instant(day, m), o=price, h=high or price, l=low or price, c=close or price, v=10000)


def opening():
    return [minute(m) for m in range(575, 580)]


def play(rows, rules=RULES, pick=PICK):
    return simulate_day(DAY, rules.capital, 780, rules, [pick], {"X": ZERO}, {"X": rows})


def test_signal_waits_for_completed_close_and_trades_next_open():
    book = play(opening() + [minute(580, 104, 104.5, 103.99), minute(581, 105, 106)])
    trade, = book.trades
    assert (trade["entry_time"], trade["entry"], trade["exit"], trade["reason"]) == ("09:40", 104, 105, "target")
    assert trade["shares"] == 48 and book.pnl == 48
    assert not play(opening()[1:] + [minute(580, 104)]).trades
    assert not play(opening() + [minute(581, 104)]).trades


@pytest.mark.parametrize("side", [-1, 1])
def test_both_hit_and_gap_protection(side):
    p = replace(PICK, direction=side)
    price = 100 + 2 * side
    first = [minute(i, price) for i in range(575, 581)]
    trade, = play(first + [minute(581, price, price + 2, price - 2)], pick=p).trades
    assert trade["reason"] == "stop_both_hit" and trade["net"] < 0
    trade, = play(first + [minute(581, price - 4*side)], pick=p).trades
    assert trade["exit"] == price - 4 * side and trade["reason"] == "stop"
    trade, = play(first + [minute(581, price + 4*side, price + 5, price - 5)], pick=p).trades
    assert trade["reason"] == "target" and trade["net"] > 0


def test_limit_touch_is_not_a_fill_and_stops_gap():
    bar = Bar(110, 115, 108, 112, 1000)
    assert Order(1, "stop", 101, 575, 580).fill(575, bar) == 110
    assert Order(-1, "stop", 111, 575, 580).fill(575, bar) == 110
    assert Order(1, "limit", 108, 575, 580).fill(575, bar) is None
    assert Order(-1, "limit", 114, 575, 580).fill(575, bar) == 114
    assert Order(1, "limit", 114, 575, 580).fill(575, bar) == 110
    assert Order(1, "market", 110, 575, 580).fill(580, bar) is None
    trade, = play(opening() + [minute(580, 102, 104, 100.99), minute(581, 100)],
                  replace(RULES, entry="limit")).trades
    assert trade["entry"] == 101 and trade["exit"] == 100


def test_early_close_gap_stop_and_liquidity():
    flat = play(opening() + [minute(580), minute(775, 102.25)])
    assert flat.trades[0]["exit_time"] == "12:55" and flat.trades[0]["reason"] == "time"
    assert not flat.holdings and flat.missing_held_minutes > 0
    with pytest.raises(ValueError, match="Unresolved"):
        play(opening() + [minute(580)])
    trade, = play([minute(575, 106), minute(576, 103)], replace(RULES, entry="stop")).trades
    assert (trade["entry"], trade["exit"]) == (106, 103)
    assert execution(CostModel(half_spread_bps=1), 100, 1, 580, 960, 10000).total > execution(
        CostModel(half_spread_bps=1), 100, 1, 800, 960, 10000).total


def test_capital_and_loss_trigger_are_shared_and_use_next_available_print():
    r = replace(RULES, weight_limit=.6, risk=.01, daily_loss=.01)
    picks = {s: replace(PICK, symbol=s, atr=12) for s in "XYZ"}
    book = Session(DAY, 50000, 960, r, picks, dict.fromkeys(picks, ZERO))
    book.orders = {s: Order(1, "market", 100, 580, 581) for s in picks}
    book.step(580, dict.fromkeys(picks, Bar(100, 100, 98.9, 98.9, 50000)))
    assert book.stopped and book.peak_allocated == book.capital
    assert set(book.holdings) == {"X", "Y"}
    book.step(581, dict.fromkeys(picks, Bar(98, 99, 97, 99, 50000)))
    assert not book.holdings and book.pnl == -1000
    assert {t["reason"] for t in book.trades} == {"daily_loss"}


def test_timezone_and_universe():
    assert len(SYMBOLS) == sum(s.endswith("@2015") for s in UNIVERSE_2015)
    assert sessions(DAY, "2024-07-05")[DAY] == 780
    assert instant(DAY, 570).endswith("13:30:00Z")
    assert instant("2024-01-02", 570).endswith("14:30:00Z")
    with pytest.raises(ValueError, match="Duplicate"):
        minute_tape(DAY, opening()*2, 780)


class Sample:
    adapter = None

    def prepare(self, days):
        pass

    def prepare_replay(self, days, selected):
        pass

    def daily(self, days):
        rows = [dict(t=d+"T04:00:00Z", o=100, h=101, l=99, c=100, v=2000000) for d in days]
        rows[-1].update(v=1, c=2000, h=3000)
        return {k: rows for k in ("AAPL", "AMZN")}

    def morning(self, day):
        return {s: [dict(t=instant(day, 560), v=100), dict(t=instant(day, 570), o=100, h=101, l=99, c=101,
                    v=(k * 10000 if day == DAY else 10000))] for s, k in [("AAPL", 3), ("AMZN", 5)]}

    def replay(self, day, close, symbols):
        return {s: [minute(m, day=day) for m in range(575, 580)] +
                   [minute(580, 102, 104, 100, day=day)] for s in symbols}

    def benchmark(self, days):
        return [dict(t=d+"T04:00:00Z", c=100+i/10) for i, d in enumerate(days)]


def test_scanner_excludes_current_day_from_baselines_and_ranks_before_execution():
    days = sessions(DAY, "2024-07-04")
    r = replace(RULES, start=DAY, end="2024-07-04", top=1)
    chosen, = scan(Sample(), days, r)[DAY]
    assert chosen.symbol == "AMZN" and chosen.relative_volume == 5 and chosen.atr == 2
    assert chosen.adv == 2000000 and chosen.premarket_volume == 100 and chosen.gap == 0
    assert scan(Sample(), days, replace(r, min_premarket_volume=101))[DAY] == []


def test_cli_records_intraday_once_and_keeps_future_dates_out_of_exports(tmp_path, monkeypatch, capsys):
    from mqlab import adapters
    sample = Sample()
    sample.adapter = adapters.get("alpaca")
    monkeypatch.setenv("MQLAB_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(intraday, "Tape", lambda folder: sample)
    conf = json.loads(CONFIG.read_text())
    conf.update(start="2024-01-01", end="2024-10-01")
    path = tmp_path / "sample.json"
    path.write_text(json.dumps(conf))
    assert cli.main(["intraday", str(path)]) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["last"] < "2024-09-01" and summary["trades"] == 2
    assert (tmp_path / "intraday/1/daily.csv").is_file()
    assert cli.main(["intraday", str(path)]) == 1
    lab = Lab()
    assert len(lab.db.hypotheses()) == 1
    assert pipeline.test(lab, ids=[1], retest=True)["tested"] == 0
    assert lab.db.latest_verdict(1)["verdict"] == "inconclusive"
    lab.db.close()
