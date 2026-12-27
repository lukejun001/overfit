"""Move a research workspace between machines without copying secrets, raw feeds or virtual environments."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import tempfile
import zipfile
from contextlib import closing, ExitStack
from pathlib import Path

from mqlab import paths, pipeline

DATABASES = ("experiments.sqlite", "sessions/journal.sqlite", "verification/shadow.sqlite")
MEMBER = re.compile(
    r"experiments\.sqlite|sessions/journal\.sqlite|verification/shadow\.sqlite|"
    r"verification/(?:remote|selection|quotes|quote-symbols|audit-\d+)\.json|"
    r"sessions/ideas/[a-zA-Z0-9_-]+\.json|intraday/\d+/(?:daily\.csv|trades\.csv|report\.json)|"
    r"signals/[a-f0-9]{64}\.py"
)
VERSION = 1


def digest(data):
    return hashlib.sha256(data).hexdigest()


def _sqlite(path):
    conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    conn.execute("PRAGMA trusted_schema=OFF")
    return closing(conn)


def _signal_paths(ledger):
    with _sqlite(ledger) as db:
        rows = db.execute(
            "SELECT DISTINCT json_extract(meta,'$.code_path') FROM experiments "
            "WHERE json_extract(meta,'$.code_path') IS NOT NULL"
        )
        return [row[0] for row in rows]


def _validate(directory):
    for name in DATABASES:
        file = directory / name
        if file.exists():
            with _sqlite(file) as db:
                if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                    raise ValueError(f"Integrity check failed on {name}")
    for name in _signal_paths(directory / "experiments.sqlite"):
        if not re.fullmatch(r"experiments/generated/[a-f0-9]{64}\.py", name):
            raise ValueError("Unexpected signal path in the ledger")
        signal = directory / "signals" / Path(name).name
        if not signal.is_file() or digest(signal.read_bytes()) != signal.stem:
            raise ValueError(f"Missing or damaged archived signal {signal.name}")


def snapshot(destination):
    base = paths.data_dir().resolve()
    destination = Path(destination).resolve()
    if destination.is_relative_to(paths.REPO_ROOT) and not destination.is_relative_to(base):
        raise ValueError("Choose a private destination outside the repository or inside data/")
    if destination.exists():
        raise FileExistsError("Choose a new snapshot name to preserve the previous copy")
    destination.parent.mkdir(parents=True, exist_ok=True)
    manifest = {"version": VERSION, "files": {}}
    with ExitStack() as stack:
        for lock in ("sessions/driver.lock", "research/run.lock", "verification/paper.lock", "paper/step.lock"):
            if not stack.enter_context(pipeline._one_at_a_time(base / lock)):
                raise RuntimeError("A research or paper update is in progress. Retry after it completes.")
        work = Path(stack.enter_context(tempfile.TemporaryDirectory(dir=destination.parent)))
        archive = work / "transfer.zip"
        with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as z:

            def add(name, content):
                if not MEMBER.fullmatch(name):
                    raise ValueError("Unexpected snapshot member")
                if re.search(rb"crsp:[0-9]{5,}", content):
                    raise ValueError(
                        "The ledger contains licensed identifiers. Keep this workspace on its original host."
                    )
                manifest["files"][name] = digest(content)
                z.writestr(name, content)

            for name in DATABASES:
                src = base / name
                if not src.is_file() and name != "experiments.sqlite":
                    continue
                target = work / name
                target.parent.mkdir(parents=True, exist_ok=True)
                with _sqlite(src) as source, closing(sqlite3.connect(target)) as copy:
                    source.backup(copy)
                    copy.execute("VACUUM")
                add(name, target.read_bytes())
            for name in sorted(set(_signal_paths(work / "experiments.sqlite"))):
                source = paths.generated_code_file(name)
                code = source.read_bytes()
                if digest(code) != source.stem:
                    raise ValueError("Signal integrity check failed")
                add("signals/" + source.name, code)
            for pattern in (
                "sessions/ideas/*.json",
                "intraday/*/*.csv",
                "intraday/*/report.json",
                "verification/*.json",
            ):
                for p in sorted(base.glob(pattern)):
                    name = p.relative_to(base).as_posix()
                    if (
                        p.is_file()
                        and not p.is_symlink()
                        and p.resolve().is_relative_to(base)
                        and MEMBER.fullmatch(name)
                    ):
                        add(name, p.read_bytes())
            z.writestr("snapshot.json", json.dumps(manifest, sort_keys=True))
        archive.chmod(0o600)
        os.link(archive, destination)
    return len(manifest["files"])


def restore(archive):
    """Verify all members before publishing a fresh data directory in a single rename."""
    base = paths.data_dir().resolve()
    with zipfile.ZipFile(archive) as z:
        names = z.namelist()
        if names.count("snapshot.json") != 1 or len(names) != len(set(names)):
            raise ValueError("Invalid or duplicate snapshot entries")
        if sum(item.file_size for item in z.infolist()) > 512 * 1024**2:
            raise ValueError("Snapshot exceeds the 512 MiB import limit")
        manifest = json.loads(z.read("snapshot.json"))
        files = manifest["files"]
        if (
            manifest["version"] != VERSION
            or set(names) != {"snapshot.json", *files}
            or "experiments.sqlite" not in files
        ):
            raise ValueError("Unsupported or incomplete snapshot")
        identifier = digest(json.dumps(manifest, sort_keys=True).encode())
        receipt = base / ".restored"
        if receipt.is_file() and receipt.read_text().strip() == identifier:
            return False
        if any(base.iterdir()):
            raise ValueError("Existing local data detected. Restore in a fresh clone to keep that data safe.")
        with tempfile.TemporaryDirectory(dir=base.parent) as tmp:
            stage = Path(tmp) / "data"
            for name, expected in files.items():
                if not MEMBER.fullmatch(name):
                    raise ValueError("Unexpected snapshot member")
                content = z.read(name)
                if digest(content) != expected:
                    raise ValueError(f"Snapshot checksum mismatch on {name}")
                path = stage / name
                path.parent.mkdir(parents=True, exist_ok=True)
                with path.open("xb") as stream:
                    stream.write(content)
                path.chmod(0o600)
            _validate(stage)
            (stage / ".restored").write_text(identifier)
            base.rmdir()
            stage.rename(base)
    return True


def rebuild_reports():
    """Regenerate dashboards locally rather than transporting executable HTML."""
    import pandas as pd
    from mqlab.intraday import write_dashboard

    for report in paths.data_dir().glob("intraday/*/report.json"):
        directory = report.parent
        if (directory / "report.html").exists():
            continue
        settings = json.loads(report.read_text(encoding="utf-8"))
        daily = pd.read_csv(directory / "daily.csv")
        trades = pd.read_csv(directory / "trades.csv").to_dict("records") if settings["trades"] else []
        write_dashboard(directory, settings, daily, trades)
