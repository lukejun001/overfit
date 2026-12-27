"""One low-priority research round, launched by the session supervisor."""
from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time

from mqlab import Lab, adapters, pipeline
from mqlab.experiments import proposers
from mqlab.experiments.db import redact_licensed
from mqlab.paths import data_dir
from mqlab.sessions import edit, journal, read


def ensure_sandbox():
    """Restart an existing local Colima context if it stopped between sessions."""
    if sys.platform == "darwin" and shutil.which("colima") and shutil.which("docker") and not os.getenv("DOCKER_HOST"):
        context = subprocess.run(["docker", "context", "show"], capture_output=True, text=True, timeout=10)
        if context.stdout.strip() == "colima":
            status = subprocess.run(["colima", "status"], capture_output=True, timeout=15)
            if status.returncode:
                subprocess.run(["colima", "start"], timeout=150, check=True)
    pipeline.sandbox_or_fail("Research")


def run_one(state, filename):
    session_id = state["id"]

    def progress(activity):
        with edit(session_id) as current:
            current["activity"] = redact_licensed(activity)

    # Supplying the local path explicitly keeps on-demand research out of the published JSONL export.
    lab = Lab(str(data_dir() / "experiments.sqlite"))
    try:
        if filename or state.get("queued_round"):
            ideas = pipeline.read_ideas(filename) if filename else [state["queue"][0]]
            if len(ideas) != 1 or not isinstance(ideas[0], dict) or ideas[0].get("universe") not in state["universes"]:
                raise ValueError("Supply one idea from a session universe. See mqlab brief.")
            progress("Testing " + str(ideas[0].get("title"))[:180])
            if ideas[0].get("engine") == "intraday":
                from mqlab import intraday
                intraday.run(lab, ideas[0], state["pending"], progress)
                return
            ensure_sandbox()
            if ideas[0].get("engine") == "proposal":
                from mqlab import llm
                from mqlab.experiments.generated import run_generated
                coder = state["coder"]
                groups, excluded = pipeline.research_universes(lab, universe=ideas[0]["universe"])
                if not groups:
                    raise ValueError(excluded[0]["reason"] if excluded else "Unavailable research group")
                proposal = proposers.check_proposal(ideas[0], groups, proposers.used_titles(lab.db))
                def check_mechanism(system, prompt):
                    return llm.complete_json(prompt, system, coder)
                proposal = proposers.check_novelty(lab.db, proposal, groups, check_mechanism)
                hypothesis = proposers.to_hypothesis(proposal, groups, state["pending"])
                hypothesis["spec"].update(proposed_by="chat", implemented_by=coder)
                write, review, _ = proposers.make_coder(hypothesis, coder)
                progress(f"Implementing with {coder} · {proposal['title']}")
                run_generated(lab, hypothesis, write(), write, review=review)
                return
            result = pipeline.submit(lab, ideas, source=state["pending"], use_llm=False)
            if result["refused"]:
                raise ValueError(result["refused"][0]["reason"])
            return

        ensure_sandbox()
        # Rotate the first choice. A slow or unavailable venue should not block every round.
        keys = state["universes"]
        index = (state["round"] - 1) % len(keys)
        reasons = []
        for key in keys[index:] + keys[:index]:
            progress("Checking " + key)
            groups, skipped = pipeline.research_universes(lab, universe=key)
            if groups:
                break
            reasons.extend(item["reason"] for item in skipped)
        else:
            raise RuntimeError("No eligible markets. " + " ".join(reasons)[:500])

        spec = state["agent"] + (":" + state["model"] if state["model"] else "")
        progress("Designing a strategy for " + key)
        direction = json.dumps({"objective": state["objective"], "research_notes": journal(),
                                "recent_rounds": state["events"][-5:]}, default=str)
        results, notes = proposers.propose_code(lab, groups, n=1, llm_spec=spec, source=state["pending"], coder_spec=state.get("coder"),
                                                direction=direction, on_proposal=lambda title: progress("Testing " + title))
        if not results:
            raise RuntimeError(" ".join(notes)[-750:] or "No usable proposal")
    finally:
        lab.db.close()


def cancel(signum, frame):
    raise KeyboardInterrupt


def monitor_parent(parent):
    # A terminal can disappear without giving the supervisor a chance to stop this worker.
    import psutil
    while os.getppid() == parent and psutil.pid_exists(parent):
        time.sleep(2)
    os.kill(os.getpid(), signal.SIGTERM)


def main():
    signal.signal(signal.SIGTERM, cancel)
    parent = int(os.environ.get("MQLAB_SUPERVISOR_PID", "0"))
    if parent != os.getppid() or len(sys.argv) not in (2, 3):
        raise SystemExit("Use mqlab session start or mqlab session submit.")
    threading.Thread(target=monitor_parent, args=(parent,), daemon=True).start()
    if hasattr(os, "nice"):
        os.nice(10)
    else:
        import psutil
        psutil.Process().nice(psutil.BELOW_NORMAL_PRIORITY_CLASS)
    # FRED is an optional input. Bound its independent retry budget on slow connections.
    fred = adapters.get("fred").http
    fred.timeout_s, fred.retries = 5, 0
    session_id = sys.argv[1]
    try:
        with pipeline._one_at_a_time(data_dir() / "research/run.lock") as mine:
            if not mine:
                raise RuntimeError("Another research worker is active")
            state = read(session_id)
            if state["state"] == "running" and state["pending"]:
                run_one(state, sys.argv[2] if len(sys.argv) > 2 else None)
    except KeyboardInterrupt:
        return 130
    except Exception as exc:
        with edit(session_id) as state:
            state["problem"] = redact_licensed(f"{type(exc).__name__}: {exc}"[:900])
    return 0


if __name__ == "__main__":
    sys.exit(main())
