"""GRPH-3494: no JWT_SECRET value this repository publishes passes the strength check.

The values are read from the files that publish them, so changing an example without telling
the check fails here.
"""
import logging
import re
import secrets
from pathlib import Path

import pytest

from app.config import DEFAULT_JWT_SECRET, Settings, settings
from app.security.startup import check_security
from app.services.setup import instance_posture

ROOT = Path(__file__).resolve().parents[2]


def _env_example_values() -> list[str]:
    text = (ROOT / ".env.example").read_text()
    return re.findall(r"^JWT_SECRET=(.*)$", text, re.MULTILINE)


def _compose_values() -> list[str]:
    text = (ROOT / "docker-compose.yml").read_text()
    found = re.findall(r"^\s*(?:-\s*)?JWT_SECRET\s*[:=]\s*(.+?)\s*$", text, re.MULTILINE)
    values = []
    for raw in found:
        fallback = re.fullmatch(r"\$\{JWT_SECRET:?-(.*)\}", raw.strip("\"'"))
        values.append(fallback.group(1) if fallback else raw)
    return values


ENV_EXAMPLE = _env_example_values()
COMPOSE = _compose_values()
PUBLISHED = sorted({DEFAULT_JWT_SECRET, *ENV_EXAMPLE, *COMPOSE})

WRAPPERS = ["{}", "  {}  ", '"{}"', "'{}'", ' "{}" ', '" {} "']


def test_both_files_publish_a_value():
    # An empty read would make every parametrised case below vanish.
    assert ENV_EXAMPLE
    assert COMPOSE


@pytest.mark.parametrize("wrapper", WRAPPERS)
@pytest.mark.parametrize("value", PUBLISHED)
def test_published_value_is_weak_and_not_set(monkeypatch, value, wrapper):
    monkeypatch.setenv("JWT_SECRET", wrapper.format(value))
    assert Settings(_env_file=None).jwt_secret_is_weak is True

    monkeypatch.setattr(settings, "jwt_secret", wrapper.format(value))
    posture = instance_posture(None, loopback=True)
    assert posture["jwt_secret_set"] is False
    assert posture["jwt_secret_strong"] is False


@pytest.mark.parametrize("wrapper", WRAPPERS)
def test_generated_secret_is_strong(monkeypatch, wrapper):
    monkeypatch.setattr(settings, "jwt_secret", wrapper.format(secrets.token_hex(32)))
    assert settings.jwt_secret_is_weak is False
    posture = instance_posture(None, loopback=True)
    assert posture["jwt_secret_set"] is True
    assert posture["jwt_secret_strong"] is True


def test_length_boundary(monkeypatch):
    monkeypatch.setattr(settings, "jwt_secret", "k" * 32)
    assert settings.jwt_secret_is_weak is False
    monkeypatch.setattr(settings, "jwt_secret", "k" * 31)
    assert settings.jwt_secret_is_weak is True
    # Quotes and spaces do not count towards the length.
    monkeypatch.setattr(settings, "jwt_secret", f' "{"k" * 31}" ')
    assert settings.jwt_secret_is_weak is True


def _boot(monkeypatch, value: str, *, required: bool) -> None:
    # The check skips SQLite, which the test database may be.
    monkeypatch.setattr(settings, "database_url", "postgresql+psycopg://u:p@localhost/db")
    monkeypatch.setattr(settings, "hosted_mode", False)
    monkeypatch.setattr(settings, "require_strong_secret", required)
    monkeypatch.setattr(settings, "jwt_secret", value)
    # Only this machine reaches it: a published value then warns (GRPH-3499).
    monkeypatch.setattr(settings, "bind_address", "127.0.0.1")
    check_security()


@pytest.mark.parametrize("value", PUBLISHED)
def test_start_is_refused_when_a_strong_secret_is_required(monkeypatch, value):
    with pytest.raises(RuntimeError, match="JWT_SECRET is weak"):
        _boot(monkeypatch, value, required=True)


@pytest.mark.parametrize("value", PUBLISHED)
def test_start_warns_when_a_strong_secret_is_not_required(monkeypatch, caplog, value):
    with caplog.at_level(logging.WARNING):
        _boot(monkeypatch, value, required=False)
    assert "SECURITY WARNING: JWT_SECRET is weak" in caplog.text
