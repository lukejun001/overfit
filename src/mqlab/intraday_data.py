"""Read-only, two-pass Alpaca SIP history. Use a temporary directory per experiment."""
from __future__ import annotations

import gzip
import hashlib
import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import NamedTemporaryFile

import pandas as pd

from mqlab import adapters
from mqlab.adapters._index_members import UNIVERSE_2015
from mqlab.adapters._us_equity import NEW_YORK
from mqlab.calendar_features import half_days, trading_days

ASOF = "2015-12-31"
SYMBOLS = tuple(sorted(s.partition("@")[0] for s in UNIVERSE_2015 if s.endswith("@2015")))
OPEN = 570


def instant(day, minute, seconds=0):
    local = pd.Timestamp(day) + pd.Timedelta(minutes=minute, seconds=seconds)
    return local.tz_localize(NEW_YORK).tz_convert("UTC").strftime("%Y-%m-%dT%H:%M:%SZ")


def sessions(start, end):
    """Exchange dates, with a separate warm-up for the trailing screens."""
    start, end = pd.Timestamp(start), pd.Timestamp(end)
    if start < pd.Timestamp("2016-03-01") or end <= start or end > pd.Timestamp.now(tz=NEW_YORK).normalize().tz_localize(None):
        raise ValueError("Use a completed range since March 2016. End is exclusive.")
    days = trading_days(start - pd.Timedelta(days=50), end - pd.Timedelta(days=1))
    early = set(half_days(days))
    return {d.date().isoformat(): 780 if d in early else 960 for d in days}


class Tape:
    """Disk-backed scratch space prevents large panels accumulating in RAM. Existing pages are reusable on retry."""
    def __init__(self, folder):
        self.folder = Path(folder)
        self.folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.adapter = adapters.get("alpaca")
        self.adapter.require()

    def batch(self, symbols, interval, start, end, adjustment="raw"):
        if not symbols:
            return {}
        request = dict(symbols=",".join(sorted(symbols)), timeframe=interval, start=start, end=end,
                       adjustment=adjustment, feed="sip", asof=ASOF, limit=10000)
        key = hashlib.sha256(json.dumps(request, sort_keys=True).encode()).hexdigest()
        path = self.folder / (key + ".gz")
        if path.exists():
            with gzip.open(path, "rt") as f:
                return json.load(f)
        result = {}
        while True:
            page = self.adapter._get("bars", **request)
            if "bars" not in page:
                raise ValueError("Missing Alpaca bars response")
            for ticker, rows in (page["bars"] or {}).items():
                result.setdefault(ticker, []).extend(rows)
            token = page.get("next_page_token")
            if not token:
                break
            if request.get("page_token") == token:
                raise ValueError("Repeated Alpaca page token")
            request["page_token"] = token
        with NamedTemporaryFile(dir=self.folder, delete=False) as f:
            name = f.name
            f.write(gzip.compress(json.dumps(result, separators=(",", ":")).encode(), compresslevel=1))
        os.replace(name, path)
        return result

    def morning(self, day):
        return self.batch(SYMBOLS, "5Min", instant(day, 540), instant(day, OPEN + 5, -1))

    def daily(self, days):
        return self.batch(SYMBOLS, "1Day", instant(min(days), 0), instant(max(days), 1439))

    def benchmark(self, days):
        return self.batch(["SPY"], "1Day", instant(min(days), 0), instant(max(days), 1439), "all")["SPY"]

    def replay(self, day, close, symbols):
        if close <= OPEN + 5:
            return {}
        return self.batch(symbols, "1Min", instant(day, OPEN + 5), instant(day, close, -1))

    def prepare_replay(self, days, selected):
        def fetch(day):
            return len(self.replay(day, days[day], [s.symbol for s in selected[day]]))
        with ThreadPoolExecutor(max_workers=3) as pool:
            for n, _ in enumerate(pool.map(fetch, selected), 1):
                if n % 50 == 0 or n == len(selected):
                    print(f"Minute histories {n}/{len(selected)}", file=sys.stderr, flush=True)

    def prepare(self, days):
        # Share the adapter's rate limiter. Only overlap network waits.
        self.daily(days)
        self.benchmark(days)
        def opening_count(day):
            return len(self.morning(day))
        with ThreadPoolExecutor(max_workers=3) as pool:
            for n, count in enumerate(pool.map(opening_count, days), 1):
                if not count:
                    raise ValueError(f"No opening bars for {list(days)[n-1]}")
                if n % 50 == 0 or n == len(days):
                    print(f"Morning snapshots {n}/{len(days)}", file=sys.stderr, flush=True)
