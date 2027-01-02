"""The provider list: new providers carry an address, a format and a key link, and build a
valid model-list request (GRPH-3783). No network."""
from urllib.parse import urlsplit

import pytest

from app.providers import probe, registry

NEW = ["openscale", "huggingface", "nvidia", "vercel", "cerebras"]


def _https(u: str) -> bool:
    p = urlsplit(u)
    return p.scheme == "https" and bool(p.netloc)


@pytest.mark.parametrize("pid", NEW)
def test_new_provider_entry_is_complete(pid):
    e = registry.get(pid)
    assert e and e["label"]
    assert _https(e["base_url"])
    assert e["kind"] == "openai"
    assert _https(e["key_url"])
    assert e["auth"] is True


@pytest.mark.parametrize("pid", NEW)
def test_new_provider_builds_valid_models_request(pid):
    url, headers = probe.models_request(pid, api_key="k")
    assert _https(url) and url.endswith("/models") and "//" not in url.split("://", 1)[1]
    assert headers == {"Authorization": "Bearer k"}


def test_every_listing_provider_with_an_address_builds_a_request():
    for p in registry.PROVIDERS:
        if p["id"] in registry.LISTS_MODELS and p["base_url"]:
            url, _ = probe.models_request(p["id"])
            assert url.startswith(p["base_url"].rstrip("/"))


def test_new_providers_registered_once():
    ids = [p["id"] for p in registry.PROVIDERS]
    assert len(ids) == len(set(ids))
    assert set(NEW) <= registry.OPENAI_COMPAT
