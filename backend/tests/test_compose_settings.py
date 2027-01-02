"""What the guides tell a self-hoster to put in `.env` reaches the API under compose (GRPH-3370).

The compose `api` service lists its environment by name and has no `env_file`, so a setting
that is not listed is dropped: set in `.env`, absent in the container, and nothing says so.
`SECRET_ENCRYPTION_KEY` was one of them, so a model key believed encrypted was stored as
plaintext. `gban server install` runs this same base file with its own override on top, which
only adds to the environment, so the base file covers both.
"""
from __future__ import annotations

import pathlib
import re

import yaml

from app.config import Settings

ROOT = pathlib.Path(__file__).resolve().parents[2]

#: Named in a guide but never a self-hoster's `.env` line.
NOT_FOR_SELF_HOST = {
    "HOSTED_MODE": "the hosted (multi-tenant) switch, never set on a self-host",
    "RAILWAY_GIT_COMMIT_SHA": "injected by Railway",
}

#: Variables whose compose default deliberately differs from the code default.
COMPOSE_OWN_DEFAULT = {
    "GIT_SHA", "JWT_SECRET", "TRUSTED_HOPS", "PUBLIC_WEB_URL", "SEED_ON_START",
    "CORS_ORIGINS", "OLLAMA_BASE_URL", "VAPID_SUBJECT", "EMBED_DIM",
}


def _guides() -> dict[str, str]:
    """Every text that tells a self-hoster what to set. A new page under docs/ is read too."""
    out = {}
    for path in (ROOT / "docs").glob("*.md"):
        # Specs, acceptance records and the API reference are not setup guides;
        # configuration.md is the reference for every setting (read in part below); Railway
        # does not use compose.
        if path.name.startswith(("prd-", "acceptance", "design")) or path.name in (
                "api-reference.md", "configuration.md", "deploy-railway.md"):
            continue
        out[path.name] = path.read_text(encoding="utf-8")
    for rel in ("README.md", ".env.example", "web/src/features/onboarding/posture.ts",
                "web/src/features/onboarding/QuickStartDialog.tsx"):
        out[rel] = (ROOT / rel).read_text(encoding="utf-8")
    reference = (ROOT / "docs" / "configuration.md").read_text(encoding="utf-8")
    email = reference[reference.index("## Email (SMTP)"):]
    out["configuration.md, email"] = email[:email.index("\n## ", 3)]
    out["configuration.md, quick start"] = next(
        ln for ln in reference.splitlines() if ln.startswith("Step ① of the quick start"))
    return out


def _named_settings() -> dict[str, str]:
    """Setting name -> one guide that names it."""
    settings = {n.upper() for n in Settings.model_fields}
    named: dict[str, str] = {}
    for guide, text in _guides().items():
        for name in re.findall(r"\b[A-Z][A-Z0-9_]{3,}\b", text):
            if name in settings:
                named.setdefault(name, guide)
    return named


def _api_environment() -> dict[str, str | None]:
    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    return compose["services"]["api"]["environment"]


def test_every_setting_a_guide_names_reaches_the_api():
    """Sabotage: delete the `SECRET_ENCRYPTION_KEY` line from the api service and this fails."""
    named = _named_settings()
    # The scan itself is alive: an empty or narrowed scan would pass the check below.
    assert {"SIGNUP_MODE", "SECRET_ENCRYPTION_KEY", "APP_BASE_URL", "REQUIRE_STRONG_SECRET",
            "ALLOW_PLACEHOLDER_EMAILS", "SMTP_HOST", "SMTP_PASSWORD"} <= set(named)
    forwarded = set(_api_environment())
    missing = {n: g for n, g in named.items()
               if n not in forwarded and n not in NOT_FOR_SELF_HOST}
    assert not missing, f"named in a guide, dropped by compose: {missing}"


def test_an_unset_value_leaves_the_code_default():
    """Compose sets a variable even when `.env` does not, so its fallback must parse to what
    the API would have used with nothing there."""
    plain = Settings(_env_file=None)
    wrong = {}
    for name, value in _api_environment().items():
        field = name.lower()
        if name in COMPOSE_OWN_DEFAULT or field not in Settings.model_fields:
            continue
        match = re.fullmatch(r"\$\{%s:?-(.*)\}" % name, str(value))
        if match is None:
            continue  # name only (absent when unset) or a literal compose owns
        fallback = match.group(1)
        if fallback.startswith("${"):  # an alias fallback: `${OTHER:-}`
            fallback = ""
        declared = Settings.model_fields[field].default
        parsed = Settings.__pydantic_validator__.validate_assignment(
            plain.model_copy(), field, fallback)
        if getattr(parsed, field) != declared:
            wrong[name] = (fallback, declared)
    assert not wrong, f"compose fallback differs from the code default: {wrong}"


def test_llm_timeout_reaches_the_api_and_the_proxy_with_default_90():
    """GRPH-3791: `.env` LLM_TIMEOUT_SECONDS reaches both; the web entrypoint derives its wait."""
    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    for service in ("api", "web"):
        assert compose["services"][service]["environment"]["LLM_TIMEOUT_SECONDS"] == \
            "${LLM_TIMEOUT_SECONDS:-90}"
    assert Settings(_env_file=None).llm_timeout_seconds == 90


def test_every_documented_setting_is_passed_or_marked_not_available():
    """Sabotage: delete a passed name from compose, or an unpassed one from the marked list."""
    doc = (ROOT / "docs" / "configuration.md").read_text(encoding="utf-8")
    documented = set()
    for line in doc.splitlines():
        if line.startswith("| `"):
            documented |= set(re.findall(r"`([A-Z][A-Z0-9_]{2,})`", line.split("|")[1]))
    assert {"LLM_TIMEOUT_SECONDS", "SECRET_ENCRYPTION_KEY"} <= documented
    marked_line = next(ln for ln in doc.splitlines()
                       if ln.startswith("**Not available on the packaged server**"))
    marked = set(re.findall(r"`([A-Z][A-Z0-9_]+)`", marked_line))
    compose_text = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    passed = set(_api_environment()) | set(re.findall(r"\$\{([A-Z][A-Z0-9_]+)", compose_text))
    unaccounted = documented - passed - marked
    assert not unaccounted, f"documented, neither passed by compose nor marked: {sorted(unaccounted)}"
    assert not (marked & set(_api_environment())), "marked unavailable but compose passes it"
