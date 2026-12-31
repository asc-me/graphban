"""GRPH-3499: a published JWT_SECRET refuses to start unless only this machine can reach it."""
import logging
import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from app.config import PUBLISHED_JWT_SECRETS, Settings, settings
from app.security import startup

ROOT = Path(__file__).resolve().parents[2]
REACHABLE = ["", "0.0.0.0", "192.168.1.20", "10.0.0.5", "example.com", "localhost"]
LOOPBACK = ["127.0.0.1", "::1", "[::1]"]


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


def _rendered_ports(env, *extra):
    """The ports `docker compose config` renders for the given environment."""
    clean = {k: v for k, v in os.environ.items() if k not in ("BIND_ADDRESS", "API_PORT", "WEB_PORT")}
    out = subprocess.run(
        ["docker", "compose", "-f", str(ROOT / "docker-compose.yml"), *extra, "config", "--format", "json"],
        env={**clean, **env, "JWT_SECRET": "x" * 40}, capture_output=True, text=True, check=True, cwd=ROOT)
    import json
    services = json.loads(out.stdout)["services"]
    return {n: s.get("ports", []) for n, s in services.items()}


@pytest.mark.skipif(shutil.which("docker") is None, reason="docker compose not available")
def test_unset_bind_address_names_no_host_address():
    for name, ports in _rendered_ports({}).items():
        for port in ports:
            assert "host_ip" not in port, (name, port)


@pytest.mark.skipif(shutil.which("docker") is None, reason="docker compose not available")
@pytest.mark.parametrize("bind", ["127.0.0.1", "::1"])
def test_bind_address_is_where_compose_publishes(bind):
    seen = [p for ports in _rendered_ports({"BIND_ADDRESS": bind}).values() for p in ports]
    assert seen and all(p["host_ip"] == bind for p in seen)


def test_compose_hands_the_api_the_bind_address():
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
