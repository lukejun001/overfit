"""Small, read-only combined trial index. No remote writes or downloads of prices or returns."""

from __future__ import annotations

from collections import defaultdict
import hashlib
import json
import os
import time
from tempfile import NamedTemporaryFile

import requests

from mqlab import ledger_sync
from mqlab.experiments import workflow
from mqlab.experiments.db import instrument_list


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()


def root(db):
    path = db.path.parent / "verification"
    path.mkdir(exist_ok=True, mode=0o700)
    return path


def save(path, obj):
    with NamedTemporaryFile(mode="w", dir=path.parent, delete=False, encoding="utf-8") as f:
        json.dump(obj, f, sort_keys=True, allow_nan=False)
    os.replace(f.name, path)


def asset_keys(instruments):
    return {fingerprint(workflow.asset_key(s)) for s in instrument_list(instruments)}


def compact(hypotheses, experiments):
    """Count distinct evaluated rules, including discarded grids. Track pre-test failures separately."""
    rules = {}
    for hid, title, raw in hypotheses:
        spec = json.loads(raw)
        # IDs collide across databases. Match a rule by its implementation-independent description.
        fields = {k: spec.get(k) for k in ("strategy", "interval", "grid", "params", "start", "end")}
        fields["assets"] = sorted(asset_keys(spec.get("instruments")))
        if spec.get("strategy") == "generated" or not spec.get("strategy"):
            fields["proposal"] = " ".join(title.lower().split())
        rules[hid] = fingerprint(fields)
    attempts = {}
    for hid, strategy, params, instruments, status, start, end, interval, code, replication in experiments:
        if strategy == "buy_and_hold":
            continue
        assets = sorted(asset_keys(json.loads(instruments)))
        trial = fingerprint([rules[hid], strategy, json.loads(params), assets, start, end, interval, bool(replication)])
        attempts.setdefault(trial, {"rule": rules[hid], "assets": assets, "tested": False, "versions": []})
        record = attempts[trial]
        if status == "ok":
            record["tested"] = True
        if code and code not in record["versions"]:
            record["versions"].append(code)
    return {"rules": rules, "attempts": attempts}


HYPOTHESES = "SELECT id, title, spec FROM hypotheses"
EXPERIMENTS = """SELECT hypothesis_id, strategy, params, instruments, status, start, end, interval,
    json_extract(meta,'$.code_sha256'), coalesce(json_extract(meta,'$.replication'),0) FROM experiments"""


def refresh(db):
    config = ledger_sync._settings()
    if not config:
        raise ValueError("Turso is not configured")
    url, token = config
    with requests.Session() as client:
        remote = ledger_sync._Remote(url, token, client, 1, time.sleep, (10, 40))

        def pages(sql):
            offset = 0
            while True:
                page = remote.run([(sql + " ORDER BY id LIMIT 100 OFFSET ?", [offset])])[0]
                yield from page
                if len(page) < 100:
                    return
                offset += len(page)

        merged = compact(pages(HYPOTHESES), pages(EXPERIMENTS))
    merged.update(as_of=time.time(), host=fingerprint(url))
    save(root(db) / "remote.json", merged)


class History:
    def __init__(self, db):
        local = compact(db.conn.execute(HYPOTHESES), db.conn.execute(EXPERIMENTS))
        path = root(db) / "remote.json"
        remote = json.loads(path.read_text()) if path.is_file() else {}
        config = ledger_sync._settings()
        self.same_host = bool(config and remote.get("host") == fingerprint(config[0]))
        all_rules = set(local["rules"].values()) | set(remote.get("rules", {}).values())
        self.index = defaultdict(set)
        self.local = local["rules"]
        self.by_rule = defaultdict(set)
        attempts = {}
        for source in [remote, local]:
            for key, record in source.get("attempts", {}).items():
                entry = attempts.setdefault(key, {"tested": False, "versions": set()})
                entry["tested"] |= record["tested"]
                if record["tested"]:
                    entry["versions"].update(record["versions"])
                    self.by_rule[record["rule"]].add(key)
                    for asset in record["assets"]:
                        self.index[asset].add(key)
        self.counts = {k: max(1, len(item["versions"])) for k, item in attempts.items() if item["tested"]}
        self.summary = dict(
            local_rules=len(self.local),
            remote_rules=len(remote.get("rules", {})),
            distinct_rules=len(all_rules),
            distinct_trials=sum(self.counts.values()),
            untested_or_rejected=len(attempts) - len(self.counts),
            remote_as_of=remote.get("as_of"),
        )
        self.key = fingerprint([sorted(self.counts.items()), sorted(all_rules)])

    def count(self, instruments, hid=None):
        keys = set(self.by_rule.get(self.local.get(hid), ()))
        for asset in asset_keys(instruments):
            keys.update(self.index[asset])
        return max(1, sum(self.counts[k] for k in keys))
