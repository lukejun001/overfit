"""Optional per-user paper observer at login. Runs one instance and writes a bounded log."""

from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import plistlib
import subprocess
import sys
import time

TAG = "org.overfit.paper"


def login_file(root, python, platform):
    """Build the native login entry without changing the machine."""
    args = [str(python), "-m", "mqlab.startup"]
    if platform == "darwin":
        target = Path.home() / "Library/LaunchAgents" / (TAG + ".plist")
        settings = {
            "Label": TAG,
            "ProgramArguments": args,
            "RunAtLoad": True,
            "WorkingDirectory": str(root),
            "ProcessType": "Background",
            "EnvironmentVariables": {"PATH": os.environ.get("PATH", os.defpath)},
        }
        return target, plistlib.dumps(settings)
    if platform == "win32":
        target = Path(os.environ["APPDATA"]) / "Microsoft/Windows/Start Menu/Programs/Startup/Overfit-paper.cmd"
        directory = str(root).replace("%", "%%")
        launcher = (
            f'@echo off\r\nsetlocal DisableDelayedExpansion\r\ncd /d "{directory}" || exit /b 1\r\n'
            'start "" ".venv\\Scripts\\pythonw.exe" -m mqlab.startup\r\n'
        )
        return target, launcher.encode("mbcs" if os.name == "nt" else "utf-8")
    if not platform.startswith("linux"):
        raise RuntimeError("Login startup supports macOS, Windows and Linux.")
    target = Path(os.getenv("XDG_CONFIG_HOME", Path.home() / ".config")) / "systemd/user/overfit-paper.service"

    def unit_path(path):
        return str(path).replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")

    unit = (
        f"[Unit]\nDescription=Overfit local paper observation\n\n[Service]\n"
        f'WorkingDirectory={unit_path(root)}\nExecStart="{unit_path(python).replace("$", "$$")}" -m mqlab.startup\n'
        "Restart=on-failure\nRestartSec=60\n\n[Install]\nWantedBy=default.target\n"
    )
    return target, unit.encode()


def configure(root, python, remove=False):
    path, content = login_file(root, python, sys.platform)
    if path.exists():
        if path.is_symlink() or (
            path.read_bytes() != content
            and not (
                sys.platform == "darwin"
                and plistlib.loads(path.read_bytes()).get("ProgramArguments")
                == [str(python), "-m", "mqlab.startup"]
            )
        ):
            raise ValueError(f"Another checkout owns {path}. Remove its login entry from that checkout first.")
    if remove:
        if path.exists() and sys.platform.startswith("linux"):
            subprocess.run(["systemctl", "--user", "disable", path.name], check=True)
        path.unlink(missing_ok=True)
        print("Removed future automatic starts. A running observer can be stopped with verification stop.")
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    if sys.platform.startswith("linux"):
        subprocess.run(["systemctl", "--user", "daemon-reload"], check=True)
        subprocess.run(["systemctl", "--user", "enable", path.name], check=True)
    print("Paper observer registered for subsequent logins:", path)


def main():
    from mqlab import paths, pipeline
    from mqlab.shadow import status
    from mqlab import Lab

    root = paths.REPO_ROOT
    os.chdir(root)
    paths.load_env()
    for key in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "VECLIB_MAXIMUM_THREADS"):
        os.environ[key] = "1"
    where = paths.data_dir() / "verification"
    where.mkdir(exist_ok=True)
    with pipeline._one_at_a_time(where / "login.lock") as mine:
        if not mine:
            return
        log = logging.getLogger(TAG)
        handler = RotatingFileHandler(where / "observer.log", maxBytes=512_000, backupCount=2, encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
        log.addHandler(handler)
        log.setLevel(logging.INFO)
        while True:
            lab = Lab()
            try:
                accounts = status(lab.db)
                if not accounts["active"]:
                    log.info("No enrolled accounts")
                    return
            finally:
                lab.db.close()
            if any(a["enabled"] and a["kind"] == "generated" for a in accounts["accounts"]):
                from mqlab.session_worker import ensure_sandbox

                try:
                    ensure_sandbox()
                except (OSError, RuntimeError, subprocess.SubprocessError):
                    log.warning("Waiting for Docker. Retrying in one minute.")
                    time.sleep(60)
                    continue
            log.info("Starting observer")
            with subprocess.Popen(
                [sys.executable, "-u", "-m", "mqlab", "verification", "step", "--watch", "300"],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                errors="replace",
            ) as proc:
                for line in proc.stdout:
                    log.info("%s", line.rstrip())
            if proc.returncode == 0:
                return
            log.warning("Observer exited with %s. Retrying in one minute.", proc.returncode)
            time.sleep(60)


if __name__ == "__main__":
    main()
