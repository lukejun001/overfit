"""Launch once per replay. NautilusTrader owns a process-global native logger."""

import json
import os
import sys
import tempfile

from mqlab import Lab, trial_history, verification_replay


def main():
    lab = Lab(sys.argv[1])
    hid = int(sys.argv[2])
    folder = trial_history.root(lab.db)
    quotes = json.loads((folder / "quotes.json").read_text())
    with tempfile.TemporaryDirectory(dir=folder) as work:
        os.environ["TMPDIR"] = work
        tempfile.tempdir = work
        os.environ["MQLAB_ROUND_CACHE"] = work
        cfg, _, _ = verification_replay.frozen(lab.db, hid)
        cash = lab.history("yahoo:SHY", start="2002-08-01", end=cfg["end"]).close.pct_change(fill_method=None).dropna()
        record, net = verification_replay.daily_audit(lab, hid, quotes, cash)
        record.update(kind="daily", returns={str(k.date()): float(v) for k, v in net.items()})
        trial_history.save(folder / f"audit-{hid}.json", record)


if __name__ == "__main__":
    main()
