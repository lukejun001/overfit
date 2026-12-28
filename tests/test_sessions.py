"""On-demand controls, journal recovery and CLI handoff. No external service is called."""
import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

from mqlab import Lab, cli, llm, pipeline, session_worker, sessions


@pytest.fixture(autouse=True)
def isolated_lab(tmp_path, monkeypatch):
    monkeypatch.setenv("MQLAB_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(sessions, "resource_wait", lambda s: "")


def call(*argv):
    return sessions.execute(cli._parser().parse_args(argv))


def start(*extra):
    return call("session", "start", "--universe", "yahoo/us_sector_etfs", *extra)


def record(source, finished=True):
    db = Lab().db
    hid, _ = db.add_hypothesis(source=source, family="generated", market_type="etf", title="<script>demo</script>",
                               rationale="example", spec={"instruments": ["yahoo:XLU"], "interval": "1d", "proposal": source})
    if finished:
        db.add_verdict(hid, "promising", "walk-forward result", deflated_sharpe=0.97, details={"best_test_sharpe": 1.4})
    db.close()


def test_chat_controls_report_history_and_escaping(monkeypatch, capsys):
    assert call("research-status") == {"state": "idle"}
    first = start("--max-ideas", "1")
    assert first["state"] == "ready"
    with pytest.raises(ValueError, match="already exists"):
        start()
    call("session", "pause")
    with pytest.raises(ValueError, match="ready chat"):
        call("session", "submit", "idea.py")
    assert call("session", "resume")["state"] == "ready"
    call("session", "note", "try a distinct set of instruments")
    monkeypatch.setattr(sessions, "run_worker", lambda s, path: record(s["pending"]))
    view = call("session", "submit", "idea.py")
    assert view["state"] == "complete" and view["verdicts"] == {"promising": 1}
    html = Path(view["dashboard"]).read_text(encoding="utf-8")
    assert "&lt;script&gt;" in html and "<script>" not in html
    assert "http-equiv=\"refresh\"" not in html
    second = start()
    assert call("brief")["journal"] == ["try a distinct set of instruments"]
    assert call("session", "stop")["state"] == "stopped"
    assert call("research-report", "--id", first["id"])["candidates_for_replication"][0]["sharpe"] == 1.4
    assert cli.main(["session", "history"]) == 0
    assert json.loads(capsys.readouterr().out)["sessions"][0]["id"] == second["id"]


@pytest.mark.parametrize("finished", [True, False])
def test_orphan_reconciles_ledger_once(finished):
    view = start()
    with sessions.edit(view["id"]) as s:
        s.update(pending="chat/orphan/1", state="running", round=1)
    record(s["pending"], finished)
    for _ in range(2):
        status = call("research-status")
        assert status["state"] == "paused"
        assert status["verdicts"] == {("promising" if finished else "error"): 1}
    assert len(Lab().db.verdicts()) == 1


def test_deadline_lock_and_skipped_rounds(monkeypatch):
    view = start()
    with pipeline._one_at_a_time(sessions.folder() / "driver.lock"):
        with pytest.raises(ValueError, match="busy"):
            call("session", "submit", "x.py")
    with sessions.edit(view["id"]) as s:
        s["deadline"] = time.time() - 1
    assert call("research-status")["state"] == "complete"
    with pytest.raises(ValueError):
        call("session", "resume")
    monkeypatch.setattr(sessions.shutil, "which", lambda key: key)
    monkeypatch.setattr(sessions, "run_worker", lambda s, path: "provider offline")
    monkeypatch.setattr(sessions.time, "sleep", lambda seconds: None)
    result = start("--agent", "claude", "--max-ideas", "4")
    assert result["state"] == "paused" and result["verdicts"] == {"skipped": 3}
    assert not result["ok"]


@pytest.mark.parametrize("agent", ["claude", "codex"])
def test_session_direction_and_source(monkeypatch, agent):
    monkeypatch.setattr(session_worker, "ensure_sandbox", lambda: None)
    monkeypatch.setattr(pipeline, "research_universes", lambda lab, universe: ({universe: {}}, []))
    seen = {}

    def propose(lab, groups, **kwargs):
        seen.update(kwargs)
        kwargs["on_proposal"]("Risk parity")
        record(kwargs["source"])
        return [{"verdict": "promising"}], []

    monkeypatch.setattr(sessions.shutil, "which", lambda name: name)
    monkeypatch.setattr(sessions.proposers, "propose_code", propose)
    monkeypatch.setattr(sessions, "run_worker", lambda s, path: session_worker.run_one(s, path))
    status = start("--agent", agent, "--max-ideas", "1", "--objective", "Check risk parity")
    assert seen["llm_spec"] == agent and "Check risk parity" in seen["direction"]
    assert seen["source"] == f"{agent}/{status['id']}/1"
    assert status["verdicts"] == {"promising": 1}


def test_codex_provider_uses_final_message(monkeypatch):
    def fake(command, prompt, timeout, cwd):
        assert "--ignore-user-config" in command and "read-only" in command and "--ephemeral" in command
        assert command[-1] == "-" and "request" in prompt and "system" in prompt
        output = Path(command[command.index("--output-last-message") + 1])
        assert output.parent == Path(cwd)
        output.write_text('{"ok": true}', encoding="utf-8")
        return subprocess.CompletedProcess(command, 0, b"diagnostic text", b"")

    monkeypatch.setattr(llm.shutil, "which", lambda exe: exe)
    monkeypatch.setattr(llm, "_run", fake)
    assert llm.complete_json("request", "system", "codex:example") == {"ok": True}


def test_stop_and_timeout_terminate_the_worker(monkeypatch):
    view = start()
    with sessions.edit(view["id"]) as s:
        s.update(state="running", pending="chat/test/1", timeout=1)
    original = subprocess.Popen
    children = []

    def slow(cmd, **kwargs):
        if "mqlab.session_worker" not in cmd:
            return original(cmd, **kwargs)
        assert kwargs["env"]["OPENBLAS_NUM_THREADS"] == "1"
        child = original([sys.executable, "-c", "import time; time.sleep(30)"], **kwargs)
        children.append(child)
        return child

    monkeypatch.setattr(subprocess, "Popen", slow)
    assert sessions.run_worker(s, None) == "Round time limit reached"
    with sessions.edit(view["id"]) as s:
        s["state"] = "stopping"
    assert sessions.run_worker(s, None) == "Stopped by user"
    assert all(p.poll() is not None for p in children)


def test_busy_machine_rechecks_and_user_can_stop(monkeypatch):
    start()
    def wait(state):
        call("session", "stop")
        return "Waiting for lower CPU usage"

    monkeypatch.setattr(sessions, "resource_wait", wait)
    monkeypatch.setattr(sessions, "run_worker", lambda *args: pytest.fail("started while busy"))
    state = call("session", "submit", "test.py")
    assert state["round"] == 0 and state["state"] == "stopped"


def test_temporary_cache_reuses_old_prices_and_cleans_up_even_on_failure(monkeypatch, tmp_path):
    import pandas as pd
    from mqlab import cache
    monkeypatch.setenv("MQLAB_SESSION_CACHE", "temporary")
    monkeypatch.setattr(sessions, "load_env", lambda: None)
    def key(symbol):
        return cache.cache_path("yahoo", "bars", symbol, "1d", None, None)

    saved = key("A")
    cache.write(saved, pd.DataFrame({"price": [1]}), {})
    original = saved.read_bytes()
    directories = []

    def supervise(state, cmd, env):
        directories.append(Path(env["MQLAB_ROUND_CACHE"]))
        with monkeypatch.context() as mp:
            mp.setenv("MQLAB_ROUND_CACHE", str(directories[0]))
            assert cache.get_or_fetch(key("A"), lambda: pytest.fail("refetched"), {})[1]["cache"] == "hit"
            for symbol in ("A", "B"):
                cache.get_or_fetch(key(symbol), lambda: pd.DataFrame({"price": [2]}), {}, refresh=True)
                assert cache.read(key(symbol)).price[0] == 2
            raise RuntimeError("worker stopped")

    monkeypatch.setattr(sessions, "supervise", supervise)
    with pytest.raises(RuntimeError, match="worker stopped"):
        sessions.run_worker({"id": "synthetic"}, None)
    assert saved.read_bytes() == original and not key("B").exists() and not directories[0].exists()
