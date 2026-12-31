"""An update must not take a server down over a published secret (GRPH-3500)."""
from __future__ import annotations

import pathlib
import sys

import pytest

from app.config import PUBLISHED_JWT_SECRETS, DEFAULT_JWT_SECRET, settings
from app.services import instance_update as svc

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "scripts"))
import graphban_upgrade as up  # noqa: E402


def _offer():
    return svc.check(
        fetch=lambda: {"tag": "2026.10.1", "url": "https://example/x"},
        run={"version": "2026.09.1", "git_sha": "d596e57"},
        hosted=False,
        helper=True,
    )


@pytest.fixture()
def exposed(monkeypatch):
    monkeypatch.setattr(settings, "database_url", "postgresql+psycopg://u:p@h/db")
    monkeypatch.setattr(settings, "jwt_secret", DEFAULT_JWT_SECRET)
    monkeypatch.setattr(settings, "bind_address", "")


def test_install_is_refused_before_the_helper_is_asked(exposed):
    payload, seen = _offer(), []
    got = svc.apply("2026.10.1", check_fn=lambda **k: payload,
                    send=lambda m, **k: seen.append(m) or {"ok": True})
    assert got["ok"] is False and got["status"] == 409
    assert seen == []  # nothing started: the running version is untouched
    assert "JWT_SECRET" in got["error"] and "refuse to start" in got["error"]
    assert "API keys keep working" in got["error"]


def test_install_proceeds_on_a_loopback_bind_or_own_secret(exposed, monkeypatch):
    payload = _offer()
    for field, value in (("bind_address", "127.0.0.1"), ("jwt_secret", "x" * 40)):
        monkeypatch.setattr(settings, field, value)
        got = svc.apply("2026.10.1", check_fn=lambda **k: payload,
                        send=lambda m, **k: {"ok": True})
        assert got["ok"] is True
        monkeypatch.setattr(settings, "bind_address", "")
        monkeypatch.setattr(settings, "jwt_secret", DEFAULT_JWT_SECRET)


def test_native_upgrade_is_refused_and_leaves_the_install_alone(tmp_path):
    current = tmp_path / "current"
    (current / "backend").mkdir(parents=True)
    (current / "marker").write_text("old", encoding="utf-8")
    (current / "backend" / ".env").write_text(
        "DATABASE_URL=postgresql://x\nJWT_SECRET=" + DEFAULT_JWT_SECRET + "\n", encoding="utf-8")
    release = tmp_path / "incoming"
    release.mkdir()
    calls = []
    rc = up.upgrade(tmp_path, release, "beef", base="http://x", python=tmp_path,
                    restart=lambda *a, **k: calls.append(a),
                    secret_check=up.secret_refusal)
    assert rc == up.EXIT_MISMATCH
    assert calls == []  # the service was not stopped
    assert (current / "marker").read_text(encoding="utf-8") == "old"
    assert not (tmp_path / "previous").exists()


def test_native_check_allows_a_strong_secret_or_loopback(tmp_path):
    env = tmp_path / ".env"
    env.write_text("JWT_SECRET=" + "y" * 40 + "\n", encoding="utf-8")
    assert up.secret_refusal(env) == ""
    env.write_text("BIND_ADDRESS=127.0.0.1\n", encoding="utf-8")
    assert up.secret_refusal(env) == ""
    env.write_text("BIND_ADDRESS=0.0.0.0\n", encoding="utf-8")
    assert up.secret_refusal(env) != ""


def test_script_publishes_the_same_values_as_the_app():
    assert up.PUBLISHED_JWT_SECRETS == PUBLISHED_JWT_SECRETS
