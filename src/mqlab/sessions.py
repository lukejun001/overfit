"""Bounded research on demand. A foreground supervisor and one disposable worker per idea."""
from __future__ import annotations

import json
import math
import os
import shutil
import sqlite3
import subprocess
import sys
import time
import webbrowser
from collections import Counter
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from mqlab import Lab, pipeline
from mqlab.experiments import literature, proposers, workflow
from mqlab.experiments.db import redact_licensed
from mqlab.paths import data_dir, load_env

TERMINAL = {"complete", "stopped"}
DEFAULT_OBJECTIVE = "Find distinct, falsifiable stock and ETF signals that survive costs and independent validation."


def add_commands(sub):
    session = sub.add_parser("session", help="on-demand research in this chat or via Codex or Claude Code")
    actions = session.add_subparsers(dest="session_action", required=True)
    start = actions.add_parser("start", help="start a timed foreground run, or open a chat session")
    start.add_argument("--agent", choices=("chat", "codex", "claude"), default="chat")
    start.add_argument("--model", help="optional CLI model override")
    start.add_argument("--coder", help="separate implementation and review provider, e.g. codex:MODEL")
    start.add_argument("--weekly-limit", type=int, help="pause at this percentage of account-wide Codex weekly use")
    actions.add_parser("enqueue", help="stage a JSON batch in a chat session").add_argument("file")
    actions.add_parser("drain", help="evaluate queued ideas in order").add_argument("--limit", type=int)
    actions.add_parser("queue", help="list the remaining batch")
    start.add_argument("--objective", default=DEFAULT_OBJECTIVE)
    start.add_argument("--hours", type=float, default=4)
    start.add_argument("--max-ideas", type=int, default=12, help="maximum rounds including failed attempts")
    start.add_argument("--timeout", type=int, default=900, help="seconds allowed for each round")
    start.add_argument("--max-cpu", type=int, default=80, help="wait between rounds above this system CPU percentage")
    start.add_argument("--min-free-gb", type=float, default=2, help="wait below this much available memory")
    start.add_argument("--dashboard", action="store_true", help="open the local progress page")
    start.add_argument("--universe", action="append", help="repeat to limit markets, defaults to Yahoo equity and ETF groups")
    for action in ("pause", "resume", "stop", "submit", "note"):
        p = actions.add_parser(action)
        if action == "submit":
            p.add_argument("file", help="one idea file for the current chat session")
        if action == "note":
            p.add_argument("text", help="research finding or next step to remember")
    for name, action in (("brief", "brief"), ("research-status", "status"), ("research-report", "report")):
        p = sub.add_parser(name, help=f"on-demand research {action}")
        p.set_defaults(session_action=action)
        if action == "brief":
            p.add_argument("--universe", action="append")
        else:
            p.add_argument("--id")
    for action in ("status", "report", "dashboard"):
        actions.add_parser(action).add_argument("--id", help="earlier session id, default latest")
    actions.add_parser("history")


def folder() -> Path:
    path = data_dir() / "sessions"
    path.mkdir(parents=True, exist_ok=True)
    return path


@contextmanager
def database():
    with closing(sqlite3.connect(folder() / "journal.sqlite", timeout=10)) as conn, conn:
        conn.execute("CREATE TABLE IF NOT EXISTS sessions (id TEXT PRIMARY KEY, body TEXT NOT NULL)")
        yield conn


def read(session_id=None):
    with database() as conn:
        row = conn.execute("SELECT body FROM sessions WHERE ? IS NULL OR id=? ORDER BY rowid DESC LIMIT 1",
                           (session_id, session_id)).fetchone()
    if not row:
        if session_id:
            raise ValueError("unknown research session")
        return None
    return json.loads(row[0])


def history():
    with database() as conn:
        return [json.loads(row[0]) for row in conn.execute("SELECT body FROM sessions ORDER BY rowid DESC")]


def stamp(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat(timespec="seconds")


def counts(state):
    return dict(Counter(item["verdict"] for item in state["events"] if "verdict" in item))


def summary(state):
    if not state:
        return {"state": "idle"}
    view = {k: state[k] for k in ("id", "agent", "objective", "state", "activity", "round", "max_ideas", "universes")}
    view.update(started=stamp(state["started"]), deadline=stamp(state["deadline"]), verdicts=counts(state),
                remaining_rounds=max(0, state["max_ideas"] - state["round"]),
                limits={k: state[k] for k in ("timeout", "max_cpu", "min_free_gb")},
                dashboard=str(folder() / (state["id"] + ".html")))
    if state["events"]:
        view["latest"] = state["events"][-1]
    view.update(queued=len(state.get("queue", [])), coder=state.get("coder"),
                weekly_limit=state.get("weekly_limit"), weekly_used=state.get("weekly_used"))
    return view


def remember(state, message, **values):
    state["events"].append(redact_licensed({"time": stamp(time.time()), "round": state["round"],
                                           "message": message, **values}))


def report(state):
    """Include subsequent replications without changing the time-stamped journal."""
    from mqlab import trial_history, verification
    lab = Lab()
    history = trial_history.History(lab.db)
    results = []
    try:
        for event in state["events"]:
            hid = event.get("hypothesis_id")
            if not hid:
                continue
            latest = lab.db.latest_verdict(hid)
            if not latest:
                continue
            details = latest["details"]
            experiments = lab.db.experiments(hid)
            best = next((e for e in experiments if e["id"] == latest["best_experiment_id"]), None)
            reviewed = {}
            if best:
                total, score = verification.checked_score(best, latest, history)
                reviewed = {"current_trials": total, "current_deflated_sharpe": score}
                if latest["verdict"]=="promising" or "holdout_evidence" in best["meta"]:
                    assessment=verification.assess(lab.db,hid,history)
                    reviewed.update(qualification=assessment["stage"],forward=assessment["forward"])
            replications = [e["meta"]["result"] for e in experiments
                            if e["meta"].get("replication") and "result" in e["meta"]]
            results.append({**event, **reviewed, "verdict": latest["verdict"], "message": latest["reason"],
                            "sharpe": details.get("best_test_sharpe"), "deflated_sharpe": latest["deflated_sharpe"],
                            "return": details.get("best_test_return"),
                            "drawdown": details.get("best_test_max_drawdown"),
                            "residual_sharpe": details.get("sharpe_after_removing_market_exposure"),
                            "positive_blocks": details.get("walk_forward_positive_blocks"),
                            "replications": replications})
    finally:
        lab.db.close()
    candidates = [entry for entry in results if entry["verdict"] == "promising"
                  and not any(r.get("replicated") and r.get("independent_dates") for r in entry["replications"])]
    return {**summary(state), "candidates_for_replication": candidates, "results": results, "events": state["events"]}


@contextmanager
def edit(session_id):
    """Serialize short updates, including controls from another terminal, without holding a lock during research."""
    from mqlab.session_page import render
    with database() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT body FROM sessions WHERE id=?", (session_id,)).fetchone()
        if not row:
            raise ValueError("unknown research session")
        state = json.loads(row[0])
        yield state
        state["updated"] = time.time()
        conn.execute("UPDATE sessions SET body=? WHERE id=?", (json.dumps(state, default=str), session_id))
        render(summary(state), state["events"])


def markets(keys=None):
    available = workflow.available_universes()
    if not keys:
        keys = [key for key, u in available.items() if key.startswith("yahoo/") and u["market_type"] in ("equity", "etf")]
    missing = set(keys) - available.keys()
    if missing or not keys:
        raise ValueError(f"Unavailable research groups: {sorted(missing)}. See mqlab brief.")
    return {key: available[key] for key in keys}


def journal():
    return [event["message"] for state in reversed(history()[:8]) for event in state["events"]
            if event.get("note")][-12:]


def brief(keys=None):
    state = current()
    if not keys and state and state["state"] not in TERMINAL:
        keys = state["universes"]
    groups = markets(keys)
    lab = Lab()
    try:
        return redact_licensed({"session": summary(state), "journal": journal(),
                                "research_memory": proposers.research_memory(lab.db),
                                "candidate_groups_checked_live_at_submission": list(groups),
                                "untested_effects": literature.untested(lab.db, groups),
                                "contract_and_data": proposers.lab_brief(groups, lab.db),
                                "submit": "mqlab session submit FILE.py (chat mode, one idea at a time)"})
    finally:
        lab.db.close()


def start(args):
    from mqlab import llm
    if not (0 < args.hours <= 24 and 1 <= args.max_ideas <= 1000 and 1 <= args.timeout <= 86400
            and 0 < args.max_cpu <= 100 and math.isfinite(args.min_free_gb) and args.min_free_gb >= 0):
        raise ValueError("Use 0 < hours <= 24, 1–1000 rounds, 1–86400 seconds, 1–100% CPU and nonnegative free GB.")
    if not args.objective.strip():
        raise ValueError("Supply a research objective.")
    if args.agent == "chat" and args.model:
        raise ValueError("Use --model with --agent codex or claude.")
    if args.coder:
        llm.parse(args.coder)
    if args.weekly_limit is not None and not 1 <= args.weekly_limit <= 100:
        raise ValueError("Weekly limit must be a percentage from 1 to 100")
    if args.agent != "chat":
        llm.parse(args.agent + (":" + args.model if args.model else ""))
        if not shutil.which(args.agent):
            raise ValueError(f"{args.agent} is unavailable on PATH")
    keys = list(markets(args.universe))
    now = time.time()
    state = dict(id=uuid4().hex[:12], agent=args.agent, model=args.model, objective=args.objective,
                 coder=args.coder, weekly_limit=args.weekly_limit, queue=[], seen=[],
                 universes=keys, started=now, updated=now, deadline=now + args.hours * 3600, round=0,
                 max_ideas=args.max_ideas, timeout=args.timeout, max_cpu=args.max_cpu,
                 min_free_gb=args.min_free_gb, state="ready", activity="Ready for research", events=[], pending=None)
    with database() as conn:
        conn.execute("BEGIN IMMEDIATE")
        last = conn.execute("SELECT body FROM sessions ORDER BY rowid DESC LIMIT 1").fetchone()
        if last and json.loads(last[0])["state"] not in TERMINAL:
            raise ValueError("A session already exists. Use session resume or session stop.")
        conn.execute("INSERT INTO sessions VALUES (?,?)", (state["id"], json.dumps(state)))
    with edit(state["id"]) as state:
        remember(state, "Started " + args.agent + " session")
    if args.dashboard:
        webbrowser.open(Path(summary(state)["dashboard"]).as_uri())
    return state


def finish_round(state, problem=""):
    """Recover by the unique source tag even if a worker exited just after committing its verdict."""
    if not state["pending"]:
        return
    lab = Lab()
    try:
        rows = lab.db.rows("SELECT id,title FROM hypotheses WHERE source=?", (state["pending"],))
        if rows:
            hid = rows[0]["id"]
            v = lab.db.latest_verdict(hid)
            if not v:
                lab.db.add_verdict(hid, "error", problem or "Interrupted during testing")
                v = lab.db.latest_verdict(hid)
            details = v["details"]
            remember(state, v["reason"], hypothesis_id=hid, title=rows[0]["title"], verdict=v["verdict"],
                     sharpe=details.get("best_test_sharpe"), deflated_sharpe=v["deflated_sharpe"],
                     benchmark=details.get("benchmark_test_sharpe"), trials=v["n_trials"])
        else:
            remember(state, problem or "Worker interrupted before recording an idea", verdict="skipped")
    finally:
        lab.db.close()
    if state.pop("queued_round", False):
        item = state["queue"][0]
        event = state["events"][-1]
        event.setdefault("title", item["title"])
        event["engine"] = item["engine"]
        if rows or (problem and not state.get("quota_pause") and problem != "Research interrupted"):
            state["queue"].pop(0)
    state["pending"] = None


def current(session_id=None):
    state = read(session_id)
    if not state or state["state"] in TERMINAL:
        return state
    with pipeline._one_at_a_time(folder() / "driver.lock") as free:
        if not free:
            return state
        if state["state"] in ("running", "stopping") or time.time() >= state["deadline"] or state["pending"]:
            with pipeline._one_at_a_time(data_dir() / "research/run.lock") as worker_free:
                if not worker_free:
                    return state
                with edit(state["id"]) as state:
                    finish_round(state)
                    if state["state"] == "stopping":
                        state.update(state="stopped", activity="Stopped by user")
                    elif time.time() >= state["deadline"] or state["round"] >= state["max_ideas"]:
                        state.update(state="complete", activity="Session budget reached")
                    elif state["state"] == "running":
                        state.update(state="paused", activity="Interrupted. Resume to continue.")
    return state


def resource_wait(state):
    import psutil
    if shutil.disk_usage(folder()).free < 2 * 1024**3:
        return "Less than 2 GiB disk space available"
    if psutil.virtual_memory().available < state["min_free_gb"] * 1024**3:
        return "Waiting for available memory"
    if psutil.cpu_percent(interval=0.4) > state["max_cpu"]:
        return "Waiting for lower CPU usage"
    return ""


def _terminate(proc):
    if proc.poll() is not None:
        return
    if os.name == "nt":
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True)
    else:
        proc.terminate()
    try:
        proc.wait(timeout=12)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()


def run_worker(state, path):
    """Keep a wall-clock limit even if a network request, Docker or a CLI hangs."""
    load_env()
    env = dict(os.environ, MQLAB_DATA_DIR=str(data_dir().resolve()))
    env["MQLAB_SUPERVISOR_PID"] = str(os.getpid())
    if state.get("weekly_limit"):
        env["MQLAB_WEEKLY_STOP"] = str(state["weekly_limit"])
    for key in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS", "VECLIB_MAXIMUM_THREADS", "NUMEXPR_NUM_THREADS"):
        env[key] = "1"
    if sys.platform == "darwin":
        tmp = data_dir().resolve() / "sandbox-tmp"
        tmp.mkdir(exist_ok=True)
        env["TMPDIR"] = str(tmp)
    cmd = [sys.executable, "-m", "mqlab.session_worker", state["id"]]
    if path:
        cmd.append(str(path))
    if env.get("MQLAB_SESSION_CACHE") == "temporary":
        with TemporaryDirectory(dir=folder().resolve(), prefix="round-") as cache:
            env["MQLAB_ROUND_CACHE"] = cache
            return supervise(state, cmd, env)
    return supervise(state, cmd, env)


def supervise(state, cmd, env):
    cutoff = min(state["deadline"], time.time() + state["timeout"])
    next_check = time.monotonic() + 45
    proc = subprocess.Popen(cmd, env=env, stdin=subprocess.DEVNULL)
    try:
        while proc.poll() is None:
            if state.get("weekly_limit") and time.monotonic() >= next_check:
                if not within_budget(state):
                    return read(state["id"])["activity"]
                next_check = time.monotonic() + 45
            if time.time() >= cutoff:
                return "Round time limit reached"
            if read(state["id"])["state"] == "stopping":
                return "Stopped by user"
            try:
                proc.wait(timeout=min(1, max(0, cutoff - time.time())))
            except subprocess.TimeoutExpired:
                continue
        if proc.returncode:
            return f"Worker exited with status {proc.returncode}"
        return ""
    finally:
        _terminate(proc)


def within_budget(state):
    if not state.get("weekly_limit"):
        return True
    from mqlab.usage import check
    used, reason = check(state["weekly_limit"])
    with edit(state["id"]) as s:
        s["weekly_used"] = used
        if reason and s["state"] == "running":
            s.update(state="paused", activity=reason, quota_pause=True)
            remember(s, reason)
    return not reason


def run(session_id, path=None, *, batch=False, limit=None):
    """Called with the driver lock. A chat submission runs exactly one round."""
    failures = 0
    completed = 0
    try:
        while True:
            state = read(session_id)
            if state["state"] != "running" or time.time() >= state["deadline"] or state["round"] >= state["max_ideas"]:
                break
            if batch and (not state.get("queue") or (limit is not None and completed >= limit)):
                break
            if not within_budget(state):
                break
            waiting = resource_wait(state)
            if waiting:
                if state["activity"] != waiting:
                    with edit(session_id) as s:
                        s["activity"] = waiting
                wait_between_rounds(state, 10)
                continue
            with edit(session_id) as s:
                if s["state"] != "running" or time.time() >= s["deadline"]:
                    break
                s["round"] += 1
                s["queued_round"] = batch
                s["pending"] = f'{s["agent"]}/{session_id}/{s["round"]}'
                s["activity"] = "Checking Docker and data access"
                s["problem"] = ""
            problem = run_worker(s, path)
            completed += 1
            with edit(session_id) as s:
                if "weekly" in s["problem"].lower() and s.get("weekly_limit") and s["state"] == "running":
                    s.update(state="paused", activity=s["problem"], quota_pause=True)
                finish_round(s, problem or s["problem"])
                result = s["events"][-1]
                failures = failures + 1 if result["verdict"] in ("skipped", "error") else 0
                if s["state"] == "running":
                    s["activity"] = result.get("title", result["message"])
                if "failed to authenticate" in result["message"].lower() and s["state"] == "running":
                    s.update(state="paused", activity="Sign in to the selected CLI, then resume.")
                elif failures >= 3 and s["state"] == "running":
                    s.update(state="paused", activity="Three unsuccessful rounds. Check the report and resume.")
            print(json.dumps(result), file=sys.stderr, flush=True)
            if path or s["state"] != "running" or s["round"] >= s["max_ideas"]:
                break
            if failures:
                wait_between_rounds(s, 5 * failures)
    except BaseException:
        with edit(session_id) as s:
            finish_round(s, "Research interrupted")
            s.update(state="paused", activity="Interrupted. Resume to continue.")
        raise
    with edit(session_id) as s:
        if s["state"] == "stopping":
            s.update(state="stopped", activity="Stopped by user")
        elif s.get("quota_pause"):
            s["state"] = "paused"
        elif time.time() >= s["deadline"] or s["round"] >= s["max_ideas"]:
            s.update(state="complete", activity="Session budget reached")
        elif s["state"] == "running":
            s.update(state="ready", activity="Waiting for the next chat submission")
    result = summary(s)
    result["ok"] = s["state"] != "paused" and (not s["round"] or s["events"][-1].get("verdict") not in ("error", "skipped"))
    return result


def wait_between_rounds(state, seconds):
    for _ in range(seconds):
        if read(state["id"])["state"] != "running" or time.time() >= state["deadline"]:
            return
        time.sleep(1)


def execute(args):
    action = args.session_action
    if action == "brief":
        return brief(args.universe)
    state = current(getattr(args, "id", None))
    if action == "history":
        return {"sessions": [summary(s) for s in history()]}
    if action == "status":
        return summary(state)
    if not state and action != "start":
        raise ValueError("Use mqlab session start to open a research session.")
    if action == "queue":
        return {"pending": state.get("queue", [])}
    if action == "enqueue":
        from mqlab.research_queue import enqueue
        with edit(state["id"]) as s:
            enqueue(s, pipeline.read_ideas(args.file))
        return summary(s)
    if action in ("dashboard", "report"):
        view = summary(state)
        if action == "dashboard":
            webbrowser.open(Path(view["dashboard"]).as_uri())
        return report(state)
    if action in ("pause", "stop", "note"):
        with edit(state["id"]) as s:
            if action == "note":
                if not args.text.strip():
                    raise ValueError("Supply a research note.")
                remember(s, args.text, note=True)
            elif s["state"] not in TERMINAL:
                if action == "stop":
                    s.update(state="stopping" if s["pending"] or s["state"] in ("running", "stopping") else "stopped",
                             activity="Stop requested")
                elif s["state"] != "stopping":
                    s.update(state="paused", activity="Paused after current round")
        return summary(s)
    with pipeline._one_at_a_time(folder() / "driver.lock") as mine:
        if not mine:
            raise ValueError("A session driver is busy. Check research-status.")
        if action == "start":
            state = start(args)
        elif state["state"] in TERMINAL or read()["id"] != state["id"]:
            raise ValueError("This session has ended. Start a new one.")
        with edit(state["id"]) as s:
            if s["pending"] or s["state"] in TERMINAL or s["state"] == "stopping":
                raise ValueError("This session is unavailable. Check research-status.")
            if action == "submit" and (s["agent"] != "chat" or s["state"] != "ready"):
                raise ValueError("Submit requires a ready chat session.")
            if action == "drain":
                if not s.get("queue") or s["state"] != "ready" or (args.limit is not None and args.limit < 1):
                    raise ValueError("Drain requires a ready session, queued ideas and a positive limit")
            if action == "resume":
                s.pop("quota_pause", None)
            if s["agent"] == "chat" and action not in ("submit", "drain"):
                s.update(state="ready", activity="Waiting for a chat submission")
            else:
                s.update(state="running", activity="Checking system resources")
        if s["state"] == "ready":
            return summary(s)
        if action == "drain":
            if os.environ.get("MQLAB_INTRADAY_SCRATCH"):
                return run(s["id"], batch=True, limit=args.limit)
            with TemporaryDirectory(dir=folder().resolve(), prefix="tape-") as tmp:
                os.environ["MQLAB_INTRADAY_SCRATCH"] = tmp
                try:
                    return run(s["id"], batch=True, limit=args.limit)
                finally:
                    os.environ.pop("MQLAB_INTRADAY_SCRATCH", None)
        return run(s["id"], getattr(args, "file", None))
