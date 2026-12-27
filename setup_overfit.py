"""First run from a checkout. Use the Python standard library until the virtual environment is ready."""

from __future__ import annotations

import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import venv

ROOT = Path(__file__).resolve().parent
ENV = ROOT / ".venv"
PYTHON = ENV / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def arguments():
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--restore", type=Path, help="path to a private overfit-state.zip on a fresh machine")
    source.add_argument(
        "--state-from", metavar="OWNER/REPO", help="download the overfit-state release from a private repository"
    )
    parser.add_argument(
        "--keys-from",
        metavar="OWNER/REPO",
        help="private GitHub repository with overfit.env and optional pgpass.conf",
    )
    parser.add_argument(
        "--full", action="store_true", help="include NautilusTrader, WRDS and development dependencies"
    )
    parser.add_argument("--watch", action="store_true", help="run the local paper observer after setup")
    parser.add_argument("--check-paper", action="store_true", help="verify paper prerequisites without polling")
    parser.add_argument("--autostart", action="store_true", help="register the observer at user login")
    parser.add_argument("--remove-autostart", action="store_true", help="remove the login launcher and exit")
    return parser.parse_args()


def run(*args):
    subprocess.run([str(a) for a in args], cwd=ROOT, check=True)


def github(*args):
    if not shutil.which("gh"):
        raise RuntimeError("Install GitHub CLI and run gh auth login to access private files.")
    result = subprocess.run(["gh", *args], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if result.returncode:
        raise RuntimeError(
            "GitHub could not read a private setup file. Check gh auth status and repository access."
        )
    return result.stdout


def private_repo(repo):
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo):
        raise ValueError("Expected a GitHub repository in OWNER/REPO form.")
    if json.loads(github("api", "repos/" + repo))["private"] is not True:
        raise ValueError("Use a private repository for personal setup files.")


@contextmanager
def archive(args):
    if not args.state_from:
        yield args.restore
        return
    private_repo(args.state_from)
    with tempfile.TemporaryDirectory() as folder:
        github(
            "release",
            "download",
            "overfit-state",
            "--repo",
            args.state_from,
            "--pattern",
            "overfit-state.zip",
            "--dir",
            folder,
        )
        yield Path(folder) / "overfit-state.zip"


def install_keys(repo):
    """Only copy named files. Ignore computer-specific paths and never run downloaded setup scripts."""
    from mqlab.sources import wrds

    private_repo(repo)
    prefix = "repos/" + repo + "/contents/"
    listing = {r["name"]: r for r in json.loads(github("api", prefix))}

    def fetch(name):
        if name not in listing or listing[name]["type"] != "file":
            raise ValueError("Missing expected configuration file: " + name)
        return github("api", prefix + name, "-H", "Accept: application/vnd.github.raw+json").decode("utf-8-sig")

    env = ROOT / ".env"
    keys = re.findall(r"(?m)^\s*#?\s*([A-Z][A-Z0-9_]*)\s*=", (ROOT / ".env.example").read_text(encoding="utf-8"))
    allowed = set(keys)
    incoming = {}
    for line in fetch("overfit.env").splitlines():
        key, sep, value = line.strip().partition("=")
        key = key.strip()
        if sep and key in allowed and value.strip():
            incoming[key] = value.strip()
    if not incoming:
        raise ValueError("No supported settings in overfit.env")
    (ROOT / "data").mkdir(mode=0o700, exist_ok=True)
    if env.is_symlink():
        raise ValueError("Refusing to update a linked environment file")
    previous = env.read_text(encoding="utf-8") if env.is_file() else ""
    existing = dict(re.findall(r"(?m)^([A-Z][A-Z0-9_]*)[ \t]*=(.*)$", previous))
    if "pgpass.conf" in listing and "PGPASSFILE" not in existing:
        lines = [
            wrds._split_line(line)
            for line in fetch("pgpass.conf").splitlines()
            if line and not line.startswith("#")
        ]
        if len(lines) != 1 or len(lines[0]) != 5 or not wrds._is_wrds(lines[0]) or not all(lines[0]):
            raise ValueError("Expected one WRDS entry in pgpass.conf")
        p = ROOT / "data" / "credentials" / "pgpass.conf"
        if not p.resolve().is_relative_to((ROOT / "data").resolve()) or p.is_symlink():
            raise ValueError("Unexpected credential path")
        p.parent.mkdir(mode=0o700, exist_ok=True, parents=True)
        if not p.exists():
            wrds._write_private(p, ":".join(wrds._escape(field) for field in lines[0]) + "\n")
        incoming["PGPASSFILE"] = str(p)
    incoming.update(MQLAB_SESSION_CACHE="temporary", MQLAB_TURSO_READ_ONLY="1")
    additions = {k: v for k, v in incoming.items() if not existing.get(k, "").strip()}
    if additions:
        # A commented example stays a comment. Replace empty placeholders only.
        preserved = [line for line in previous.splitlines() if line.partition("=")[0].strip() not in additions]
        with tempfile.NamedTemporaryFile(dir=ROOT / "data", delete=False, mode="w", encoding="utf-8") as f:
            for line in preserved + [f"{k}={v}" for k, v in additions.items()]:
                print(line, file=f)
        os.replace(f.name, env)
    print(f"Applied {len(additions)} local settings. Existing nonempty values take priority.")


def install(full):
    if not PYTHON.exists():
        print("Creating .venv", flush=True)
        venv.create(ENV, with_pip=True)
    package = ".[dev,nautilus,wrds]" if full else "."
    run(
        PYTHON,
        "-m",
        "pip",
        "install",
        "--disable-pip-version-check",
        "--prefer-binary",
        "--only-binary=nautilus-trader,psycopg2-binary",
        "-q",
        "-e",
        package,
    )
    if sys.platform == "darwin":
        # Python skips hidden .pth files. Some macOS folders automatically hide everything under .venv.
        import stat

        for link in ENV.glob("lib/python*/site-packages/__editable__.mqlab-*.pth"):
            if (link.stat().st_flags | ENV.stat().st_flags) & stat.UF_HIDDEN:
                package_path = link.parent / "mqlab"
                if not package_path.exists():
                    package_path.symlink_to(ROOT / "src" / "mqlab", target_is_directory=True)
    run(PYTHON, "-m", "pip", "check")
    run(PYTHON, "-c", "import mqlab")


def check_paper(lab):
    from mqlab import adapters, shadow
    from mqlab.session_worker import ensure_sandbox
    from mqlab.trial_history import fingerprint
    from mqlab.verification_replay import frozen
    from contextlib import closing

    with closing(shadow.connect(lab.db)) as conn:
        accounts = conn.execute("SELECT hid,signature,kind FROM accounts WHERE enabled=1").fetchall()
    if not accounts:
        raise RuntimeError(
            "No paper accounts. Restore your private snapshot in a fresh checkout or enroll a completed session."
        )
    for row in accounts:
        cfg, _, _ = frozen(lab.db, row["hid"])
        if fingerprint(cfg) != row["signature"]:
            raise RuntimeError(f"Frozen strategy mismatch for #{row['hid']}.")
    print(f"Verified {len(accounts)} frozen accounts.")
    if any(row["kind"] == "intraday" for row in accounts):
        adapters.get("alpaca").require()
    if any(row["kind"] == "generated" for row in accounts):
        ensure_sandbox()
        from mqlab.api import BacktestInputs
        from mqlab.experiments import generated
        import pandas as pd
        import numpy as np

        with tempfile.TemporaryDirectory(dir=ROOT / "data") as work:
            old = tempfile.tempdir
            try:
                tempfile.tempdir = work
                prices = pd.DataFrame(
                    {"test": np.arange(12.0) + 1}, index=pd.date_range("2024-01-01", periods=12, tz="UTC")
                )
                data = BacktestInputs(prices, None, None, {}, {}, 252, "1d")
                result = generated.checked_signals(
                    "PARAM_GRID = {}\ndef signal(prices, volumes, funding, params): return prices * 0", data
                )
                if len(result) != 1 or "error" in result[0]:
                    raise RuntimeError("Docker signal check failed. Check file sharing for the checkout.")
            finally:
                tempfile.tempdir = old
        print("Docker signal sandbox passed.")


def setup(args):
    from mqlab import Lab, ideas_app, paths, sessions, transfer
    from mqlab.session_page import render

    if args.remove_autostart:
        from mqlab.startup import configure

        configure(ROOT, PYTHON, remove=True)
        return
    if os.environ.get("MQLAB_DATA_DIR") and paths.data_dir().resolve() != (ROOT / "data").resolve():
        raise ValueError("Unset MQLAB_DATA_DIR for checkout setup.")
    with archive(args) as filename:
        if filename:
            restored = transfer.restore(filename)
            print("Restored private snapshot." if restored else "This snapshot was already restored.")
    if args.keys_from:
        install_keys(args.keys_from)
    paths.load_env()
    lab = Lab()
    try:
        if not lab.db.hypotheses():
            lab.db.import_jsonl()
        if args.restore or args.state_from:
            transfer.rebuild_reports()
        for state in sessions.history():
            render(sessions.summary(state), state["events"])
        print("Ideas:", len(lab.db.hypotheses()))
        print("Experiment browser:", ideas_app.build(lab))
        if args.watch or args.autostart or args.check_paper:
            check_paper(lab)
    finally:
        lab.db.close()
    run(PYTHON, "-m", "mqlab", "doctor", "--offline")
    if args.autostart:
        from mqlab.startup import configure

        configure(ROOT, PYTHON)
    if args.watch:
        run(PYTHON, "-m", "mqlab", "verification", "step", "--watch", "300")


if __name__ == "__main__":
    try:
        if sys.version_info < (3, 11):
            raise RuntimeError("Python 3.11 or newer required. Python 3.12 recommended.")
        if os.environ.get("_OVERFIT_INSTALL_ROOT") != str(ROOT) or Path(sys.prefix).resolve() != ENV.resolve():
            options = arguments()
            if not options.remove_autostart:
                install(options.full)
            os.environ["_OVERFIT_INSTALL_ROOT"] = str(ROOT)
            run(PYTHON, Path(__file__).resolve(), *sys.argv[1:])
        else:
            os.environ.pop("_OVERFIT_INSTALL_ROOT", None)
            setup(arguments())
    except KeyboardInterrupt:
        raise SystemExit(130)
    except subprocess.CalledProcessError as exc:
        raise SystemExit(exc.returncode)
    except (ValueError, RuntimeError, OSError) as exc:
        raise SystemExit(str(exc))
