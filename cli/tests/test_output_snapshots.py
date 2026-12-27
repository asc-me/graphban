"""PRD-151: the printed output of `login`, `whoami`, `setup`, `adopt` and `doctor`, one
success and one failure of each, held as files in `snapshots/output/`.

Regenerate after a change you mean: `GRAPHBAN_UPDATE_OUTPUT=1 pytest tests/test_output_snapshots.py`,
then read the diff."""
from __future__ import annotations

import os
import re
from pathlib import Path

import pytest

from gban import cli as cli_mod
from gban import codemap_service
from gban import config
from gban import doctor as doctor_mod
from test_adopt import URL, world  # noqa: F401 - `world` is a fixture
from test_login_projects import _login, home  # noqa: F401 - `home` is a fixture

SNAPSHOTS = Path(__file__).resolve().parent / "snapshots" / "output"


def _portable(text: str, *tmp: str) -> str:
    """``text`` with what differs from run to run, or from system to system, held still."""
    # Windows prints paths with backslashes, sometimes mixed with forward ones; the files hold
    # one spelling. No snapshot has a backslash of its own.
    text = text.replace("\\", "/")
    for real in tmp:
        text = text.replace(real.replace("\\", "/"), "TMP")
    # Clock stamps in paths, and file hashes, differ from run to run.
    text = re.sub(r"\d{8}T\d{6}Z", "STAMP", text)
    text = re.sub(r"\b[0-9a-f]{12,64}\b", "HASH", text)
    text = re.sub(r"sha256:[0-9a-f]+", "sha256:HASH", text)
    text = re.sub(r"\.bak-\d{8}-\d{6}", ".bak-STAMP", text)
    # How many skills ship is not this layout's business: one line stands for them all.
    text = re.sub(r"(?:^  PASS    local  skill .*\n)+", "  PASS    local  skill  (each)\n", text,
                  flags=re.M)
    return re.sub(r"\d+ files \(\d+ new", "N files (N new", text)


def test_a_windows_path_reads_like_the_snapshot():
    tmp = "C:\\Users\\runner\\Temp\\t0"
    assert _portable(f"Session: {tmp}\\home\\session.json", tmp) == "Session: TMP/home/session.json"


def _check(name: str, code: int, capsys, tmp_path: Path) -> str:
    got = capsys.readouterr()
    text = f"exit {code}\n--- stdout\n{got.out}--- stderr\n{got.err}"
    text = _portable(text, str(tmp_path.resolve()), str(tmp_path))
    path = SNAPSHOTS / f"{name}.txt"
    if os.environ.get("GRAPHBAN_UPDATE_OUTPUT"):
        SNAPSHOTS.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    assert text == path.read_text(encoding="utf-8")
    return text


@pytest.fixture(autouse=True)
def plain(monkeypatch):
    monkeypatch.delenv(config.PROJECT_ENV, raising=False)
    monkeypatch.delenv(config.URL_ENV, raising=False)
    # A key in the shell running the tests must never reach a snapshot file.
    monkeypatch.delenv(config.API_KEY_ENV, raising=False)
    monkeypatch.delenv(doctor_mod.SUPERVISOR_KEY_ENV, raising=False)
    monkeypatch.setattr(cli_mod, "_poll", lambda args: None)
    monkeypatch.setattr(cli_mod, "_adopt_keys", lambda args: None)


def test_login_success(home, monkeypatch, capsys, tmp_path):
    monkeypatch.chdir(tmp_path)
    code, _ = _login(monkeypatch, rows=[{"id": "core", "name": "Core"}])
    _check("login-success", code, capsys, tmp_path)


def test_login_failure(home, monkeypatch, capsys, tmp_path):
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    code = cli_mod.main(["--server", "http://gb.invalid", "login"])
    _check("login-failure", code, capsys, tmp_path)


class _Me:
    def call(self, method, path, body=None):
        if path == "/api/auth/me":
            return {"id": "u1", "email": "pat@example.invalid"}
        return [{"id": "core", "name": "Core"}]


def test_whoami_success(home, monkeypatch, capsys, tmp_path):
    monkeypatch.chdir(tmp_path)
    config.save_settings(url="http://gb.invalid", project="core")
    monkeypatch.setattr(cli_mod, "authenticated", lambda url, act="": _Me())
    code = cli_mod.main(["whoami"])
    _check("whoami-success", code, capsys, tmp_path)


def test_whoami_failure(home, monkeypatch, capsys, tmp_path):
    monkeypatch.chdir(tmp_path)
    config.save_settings(url="http://gb.invalid")
    code = cli_mod.main(["whoami"])  # no stored session
    _check("whoami-failure", code, capsys, tmp_path)


@pytest.mark.parametrize("name, argv", [
    ("setup-success", ["--server", URL, "--project", "core", "setup", "--no-report"]),
    ("setup-failure", ["--server", URL, "--project", "nothing-here", "setup", "--no-report"]),
    ("adopt-success", ["--server", URL, "--project", "core", "adopt", "--no-report"]),
    ("adopt-failure", ["--server", URL, "adopt", "--delete-project"]),
])
def test_setup_and_adopt(world, monkeypatch, capsys, tmp_path, name, argv):  # noqa: F811
    # The plan names the host's service manager; hold it so the file is the same anywhere.
    monkeypatch.setattr(codemap_service, "host_kind", lambda: "launchd")
    code = cli_mod.main(argv)
    _check(name, code, capsys, tmp_path)


@pytest.mark.parametrize("name, status", [("doctor-success", doctor_mod.PASS),
                                          ("doctor-failure", doctor_mod.FAIL)])
def test_doctor(home, monkeypatch, capsys, tmp_path, name, status):
    monkeypatch.chdir(tmp_path)
    config.save_settings(url="http://gb.invalid")
    lines = [doctor_mod._line("ledger", status, "session",
                              "signed in" if status == doctor_mod.PASS
                              else "expired — run `gban login`")]
    monkeypatch.setattr(doctor_mod, "run", lambda url, project, key: (
        list(lines), 0 if status == doctor_mod.PASS else 1))
    code = cli_mod.main(["doctor", "--no-report"])
    _check(name, code, capsys, tmp_path)
