"""GRPH-3499: a published JWT_SECRET refuses to start unless only this machine can reach it."""
import logging
import os
import re
import subprocess
from pathlib import Path

import pytest
import yaml

from app.config import PUBLISHED_JWT_SECRETS, Settings, settings
from app.security import startup

ROOT = Path(__file__).resolve().parents[2]
REACHABLE = ["", "0.0.0.0", "192.168.1.20", "10.0.0.5", "example.com"]
LOOPBACK = ["127.0.0.1", "::1", "localhost", "[::1]"]


@pytest.fixture(autouse=True)
def _postgres(monkeypatch):
    monkeypatch.setattr(settings, "database_url", "postgresql+psycopg://x/y")
    monkeypatch.setattr(settings, "require_strong_secret", False)


@pytest.mark.parametrize("bind", REACHABLE)
@pytest.mark.parametrize("secret", sorted(PUBLISHED_JWT_SECRETS))
def test_published_secret_refused_when_reachable(monkeypatch, secret, bind):
    monkeypatch.setattr(settings, "jwt_secret", secret)
    monkeypatch.setattr(settings, "bind_address", bind)
    with pytest.raises(RuntimeError) as err:
        startup.check_security()
    assert secret not in str(err.value)
    assert "openssl rand" in str(err.value) and "BIND_ADDRESS=127.0.0.1" in str(err.value)


@pytest.mark.parametrize("bind", LOOPBACK)
@pytest.mark.parametrize("secret", sorted(PUBLISHED_JWT_SECRETS))
def test_published_secret_allowed_on_loopback_with_warning(monkeypatch, caplog, secret, bind):
    monkeypatch.setattr(settings, "jwt_secret", secret)
    monkeypatch.setattr(settings, "bind_address", bind)
    with caplog.at_level(logging.WARNING, logger="graphban.security"):
        startup.check_security()
    assert "SECURITY WARNING" in caplog.text
    assert secret not in caplog.text


def test_short_unpublished_secret_warns_and_refuses_only_when_required(monkeypatch, caplog):
    monkeypatch.setattr(settings, "jwt_secret", "short")
    monkeypatch.setattr(settings, "bind_address", "")
    with caplog.at_level(logging.WARNING, logger="graphban.security"):
        startup.check_security()
    assert "SECURITY WARNING" in caplog.text
    monkeypatch.setattr(settings, "require_strong_secret", True)
    with pytest.raises(RuntimeError):
        startup.check_security()


def test_sqlite_skips(monkeypatch):
    monkeypatch.setattr(settings, "database_url", "sqlite:///./x.db")
    monkeypatch.setattr(settings, "jwt_secret", next(iter(PUBLISHED_JWT_SECRETS)))
    monkeypatch.setattr(settings, "bind_address", "")
    startup.check_security()


def _ports(env):
    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    out = []
    for svc in compose["services"].values():
        for port in svc.get("ports", []):
            host_ip = port["host_ip"]
            m = re.fullmatch(r"\$\{BIND_ADDRESS:-([^}]*)\}", host_ip)
            assert m, host_ip
            out.append(env.get("BIND_ADDRESS") or m.group(1))
    return out


def test_compose_publishes_on_bind_address_or_everywhere():
    assert _ports({}) and set(_ports({})) == {"0.0.0.0"}
    assert set(_ports({"BIND_ADDRESS": "127.0.0.1"})) == {"127.0.0.1"}
    api = yaml.safe_load((ROOT / "docker-compose.yml").read_text())["services"]["api"]
    assert api["environment"]["BIND_ADDRESS"] == "${BIND_ADDRESS:-}"


def test_readme_quick_start_produces_a_configuration_that_starts(tmp_path, monkeypatch):
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    block = readme[readme.index("```bash\n", readme.index("### Docker Compose (default)")):]
    block = block[len("```bash\n"):]
    block = block[:block.index("```")]
    lines = [ln for ln in block.splitlines() if ln.strip() and not ln.startswith("docker compose")]
    assert lines and "JWT_SECRET" in lines[0]
    (tmp_path / ".env.example").write_text((ROOT / ".env.example").read_text())
    for ln in lines:
        subprocess.run(["bash", "-c", ln], cwd=tmp_path, check=True)
    env = {k: v for k, v in os.environ.items() if k not in ("JWT_SECRET", "BIND_ADDRESS")}
    for k in list(env):
        monkeypatch.delenv(k) if k in ("JWT_SECRET", "BIND_ADDRESS") else None
    built = Settings(_env_file=tmp_path / ".env")
    assert built.jwt_secret_is_weak is False
    monkeypatch.setattr(settings, "jwt_secret", built.jwt_secret)
    monkeypatch.setattr(settings, "bind_address", built.bind_address)
    startup.check_security()
