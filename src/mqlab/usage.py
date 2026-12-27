"""Read the signed-in Codex account's seven-day meter over local app-server stdio."""
from __future__ import annotations

import json
import subprocess
import threading


def weekly_percent(result):
    limits = (result.get("rateLimitsByLimitId") or {}).get("codex") or result.get("rateLimits") or {}
    for key in ("primary", "secondary"):
        window = limits.get(key) or {}
        value = window.get("usedPercent")
        if window.get("windowDurationMins") == 10080 and isinstance(value, (int, float)) and 0 <= value <= 100:
            return value
    raise RuntimeError("Codex weekly usage unavailable")


def read_weekly():
    with subprocess.Popen(["codex", "app-server", "--stdio"], text=True, stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
        timer = threading.Timer(15, proc.kill)
        timer.start()
        try:
            def send(**message):
                proc.stdin.write(json.dumps({"jsonrpc": "2.0", **message}) + "\n")
                proc.stdin.flush()

            send(id=1, method="initialize", params={"clientInfo": {"name": "overfit", "version": "1"}})
            for line in proc.stdout:
                message = json.loads(line)
                if message.get("id") == 1:
                    send(method="initialized")
                    send(id=2, method="account/rateLimits/read")
                elif message.get("id") == 2:
                    return weekly_percent(message.get("result") or {})
            raise RuntimeError("Could not read the Codex weekly limit")
        finally:
            timer.cancel()
            if proc.poll() is None:
                proc.kill()


def check(limit):
    try:
        used = read_weekly()
    except (RuntimeError, OSError, ValueError, TypeError, AttributeError):
        return None, "Paused because the Codex weekly meter is unavailable."
    if used >= limit:
        return used, f"Codex weekly usage reached {used}% (stop at {limit}%)."
    return used, ""
