"""Fresh-machine install and recovery contracts, with a synthetic ledger and no real credentials."""

import hashlib
import json
import plistlib
import zipfile

import pytest

from mqlab import Lab, paths, startup, transfer
import setup_overfit


def test_snapshot_migration_and_idempotence(tmp_path, monkeypatch):
    original = tmp_path / "old"
    monkeypatch.setenv("MQLAB_DATA_DIR", str(original))
    monkeypatch.setattr(paths, "REPO_ROOT", tmp_path / "checkout")
    monkeypatch.setattr(paths, "GENERATED_DIR", paths.REPO_ROOT / "experiments/generated")
    paths.GENERATED_DIR.mkdir(parents=True)
    body = b"# test signal\n"
    digest = hashlib.sha256(body).hexdigest()
    code_path = "experiments/generated/" + digest + ".py"
    source = paths.REPO_ROOT / code_path
    source.write_bytes(body)
    db = Lab().db
    hid, _ = db.add_hypothesis(
        source="test", family="a", market_type="equity", title="example", rationale="", spec={}
    )
    db.add_experiment(
        hid,
        engine="vector",
        fidelity="bars",
        strategy="generated",
        params={},
        instruments=["yahoo:TEST"],
        interval="1d",
        start="2001-01-01",
        end="2020-01-01",
        status="ok",
        meta={"code_path": code_path, "code_sha256": digest},
    )
    db.close()
    for folder in ("credentials", "cache", "crsp"):
        (original / folder).mkdir()
        (original / folder / "private.txt").write_text("never copy")
    snapshot = tmp_path / "state.zip"
    assert transfer.snapshot(snapshot) == 2
    with zipfile.ZipFile(snapshot) as z:
        assert set(z.namelist()) == {"experiments.sqlite", "signals/" + source.name, "snapshot.json"}
    source.unlink()
    monkeypatch.setenv("MQLAB_DATA_DIR", str(tmp_path / "new"))
    assert transfer.restore(snapshot)
    assert paths.generated_code_file(code_path).read_bytes() == body
    assert Lab().db.hypothesis(hid)["title"] == "example"
    assert transfer.restore(snapshot) is False
    monkeypatch.setenv("MQLAB_DATA_DIR", str(original))
    with pytest.raises(ValueError, match="Existing local data"):
        transfer.restore(snapshot)


@pytest.mark.parametrize("name", ["../escape", "credentials/pgpass.conf", "signals/bad.py", "experiments.sqlite"])
def test_invalid_snapshot_never_writes(tmp_path, monkeypatch, name):
    monkeypatch.setenv("MQLAB_DATA_DIR", str(tmp_path / "new"))
    path = tmp_path / "invalid.zip"
    entries = {"experiments.sqlite": "wrong", name: "wrong"}
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("snapshot.json", json.dumps({"version": 1, "files": entries}))
        for filename in entries:
            z.writestr(filename, b"untrusted")
    with pytest.raises(ValueError):
        transfer.restore(path)
    assert not list(paths.data_dir().iterdir()) and not (tmp_path / "escape").exists()


def test_login_launchers_are_portable(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path))
    root = tmp_path / "Trading Projects"
    python = root / ".venv/bin/python"
    _, mac = startup.login_file(root, python, "darwin")
    assert plistlib.loads(mac)["ProgramArguments"] == [str(python), "-m", "mqlab.startup"]
    from pathlib import PurePosixPath
    linux_root = PurePosixPath("/opt/Trading Projects")
    linux_python = linux_root / ".venv/bin/python"
    _, linux = startup.login_file(linux_root, linux_python, "linux")
    assert f'ExecStart="{linux_python}" -m mqlab.startup' in linux.decode()
    path, windows = startup.login_file(root, python, "win32")
    assert path.suffix == ".cmd" and b"pythonw.exe" in windows and b"mqlab.startup" in windows


def test_private_settings_preserve_local_values(tmp_path, monkeypatch):
    monkeypatch.setattr(setup_overfit, "ROOT", tmp_path)
    (tmp_path / ".env.example").write_text("ALPACA_API_KEY=\nALPACA_API_SECRET=\n")
    (tmp_path / ".env").write_text("ALPACA_API_KEY=existing\n")

    def github(*args):
        if args[1].endswith("overfit.env"):
            return b"ALPACA_API_KEY=other\nALPACA_API_SECRET=test\nPATH=untrusted\n"
        if args[1].endswith("contents/"):
            return b'[{"name":"overfit.env","type":"file"}]'
        return b'{"private":true}'

    monkeypatch.setattr(setup_overfit, "github", github)
    setup_overfit.install_keys("me/keys")
    text = (tmp_path / ".env").read_text()
    assert "existing" in text and "other" not in text and "untrusted" not in text
    assert "MQLAB_TURSO_READ_ONLY=1" in text and "ALPACA_API_SECRET=test" in text
    setup_overfit.install_keys("me/keys")
    assert (tmp_path / ".env").read_text() == text
