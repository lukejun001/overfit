"""Validate a whole batch before appending it to the session journal."""
from __future__ import annotations

from dataclasses import asdict
import hashlib
import json

from mqlab import Lab
from mqlab.experiments import proposers
from mqlab.intraday_scan import Rules


def identity(config):
    # A title change must never turn the same trading rule into another experiment.
    fields = {k: v for k, v in config.items() if k not in ("title", "reason","decisions_per_year")}
    if config["engine"] == "proposal":
        fields["reason"] = " ".join(config["reason"].casefold().split())
    return hashlib.sha256(json.dumps(fields, sort_keys=True).encode()).hexdigest()


def enqueue(state, ideas):
    from mqlab.sessions import markets
    if state["agent"] != "chat" or state["state"] not in ("ready", "paused", "running"):
        raise ValueError("Use an open chat session for queued research")
    if not ideas or len(ideas) + len(state.get("queue", [])) + state["round"] > state["max_ideas"]:
        raise ValueError("Batch is empty or exceeds the remaining round budget")
    groups = markets(state["universes"])
    lab = Lab()
    try:
        titles = proposers.used_titles(lab.db)
        previous = [h["spec"] for h in lab.db.hypotheses() if h["spec"].get("engine") == "intraday"]
    finally:
        lab.db.close()
    known = set(state.get("seen", []))
    for old in previous:
        rule = Rules(engine="intraday", title="previous", reason="previous", universe=old["universe"],
                     start=old["start"], end=old["end"], **old["params"])
        known.add(identity(asdict(rule)))
    titles.update(obj["title"].casefold() for obj in state.get("queue", []))
    batch, hashes = [], []
    for item in ideas:
        if not isinstance(item, dict) or item.get("universe") not in groups:
            raise ValueError("Each idea needs an available session universe")
        if item.get("engine") == "intraday":
            try:
                attributes = dict(item)
                frequency = attributes.pop("decisions_per_year", None)
                item = asdict(Rules(**attributes))
            except (TypeError, AttributeError) as exc:
                raise ValueError("Invalid intraday settings") from exc
        elif item.get("engine") == "proposal" and state.get("coder"):
            item = {**proposers.check_proposal(item, groups, titles), "engine": "proposal"}
        else:
            raise ValueError("Use intraday rules or a proposal with a configured --coder")
        fingerprint = identity(item)
        if item["engine"]=="intraday" and frequency is not None:
            if type(frequency) is not int or not 1 <= frequency <= 252:
                raise ValueError("Expected decisions_per_year between 1 and 252")
            item["decisions_per_year"] = frequency
        title = item["title"].casefold().strip()
        if fingerprint in known or title in titles:
            raise ValueError("Duplicate idea: " + item["title"])
        titles.add(title)
        known.add(fingerprint)
        hashes.append(fingerprint)
        batch.append(item)
    state.setdefault("queue", []).extend(batch)
    state.setdefault("seen", []).extend(hashes)
