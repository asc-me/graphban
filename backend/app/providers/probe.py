"""Ask a provider what models it actually has (GRPH-485).

**A model name nobody checked is a config that fails at every call site instead of once.**
On 2026-08-25 a project's `chat_model` was set to `qwen3.6:35b-a3b-coding-mtp`, a tag the
Ollama host did not have. The value saved cleanly, every chat call returned
`model ... not found`, and the PRD grill it broke reported "your answers are still
outstanding" for an hour — because a grader that cannot run and an author who under-answered
produce the same response. The name was one edit from correct and nothing said so.

**`None` and the empty set are different answers and must stay different.** `None` means
*this provider cannot be asked* — Anthropic ships no listing endpoint, the stub has no
models. An empty set means *asked, and it has none*. Collapsing them would refuse every
model on a provider that simply cannot enumerate, which is worse than not checking at all.
This is the same contract `gbfleet.adapters.Adapter.known_models` uses for vendor CLIs, and
deliberately so: two places asking "what can this thing run" should answer in one shape.

Never raises. An unreachable provider is `None` — *cannot be asked* — not a refusal, because
a network blip must not block a correct edit.
"""
from __future__ import annotations

import difflib
import logging

from urllib.parse import urlsplit

import httpx

from app.providers import registry

logger = logging.getLogger("graphban.providers.probe")

#: Short. This runs inside a config save, where a human is waiting on a form.
TIMEOUT = 6.0


def _ollama(base_url: str, api_key: str) -> set[str]:
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    r = httpx.get(f"{base_url.rstrip('/')}/api/tags", headers=headers, timeout=TIMEOUT)
    r.raise_for_status()
    # Ollama names carry the tag (`qwen3.6:35b-a3b-coding-mtp-q4_K_M`), and the tag is
    # exactly what was wrong in the incident above, so the match must be on the full name.
    return {m["name"] for m in (r.json().get("models") or []) if m.get("name")}


def _openai_compat(base_url: str, api_key: str) -> set[str]:
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    r = httpx.get(f"{base_url.rstrip('/')}/models", headers=headers, timeout=TIMEOUT)
    r.raise_for_status()
    return {m["id"] for m in (r.json().get("data") or []) if m.get("id")}


def models_request(provider_id: str, base_url: str = "", api_key: str = "") -> tuple[str, dict]:
    """The (url, headers) of the model-list request for a provider (GRPH-3783).

    Pure: builds the request, sends nothing. `base_url` overrides the registry address.
    Raises ValueError when the provider cannot be asked.
    """
    entry = registry.get(provider_id)
    if not entry or provider_id not in registry.LISTS_MODELS:
        raise ValueError(f"{provider_id} has no model list")
    base = (base_url or entry.get("base_url") or "").rstrip("/")
    if not base.startswith(("http://", "https://")):
        raise ValueError(f"{provider_id} has no address")
    path = entry.get("models_path") or ("/api/tags" if entry["kind"] == "ollama" else "/models")
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    return base + path, headers


def _systemone(base_url: str, api_key: str) -> set[str] | None:
    """Probe a /v1/systemone endpoint for loaded heads (GRPH-895).

    laya exposes ``GET /health`` with ``{"loaded": ["english", "multilingual", ...]}``.
    TypeSafe's cloud has no listing endpoint; a 404 from /health means "cannot be asked"
    (return None), not "has no models" (return empty set). The distinction matters: an
    empty set would mark the credential unreachable for a model name that was never checkable.
    """
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    try:
        r = httpx.get(f"{base_url.rstrip('/')}/health", headers=headers, timeout=TIMEOUT)
        r.raise_for_status()
    except httpx.HTTPStatusError as e:
        # No /health is not a failure for decide (PRD-45 D10) — TypeSafe has no listing
        # endpoint. 404 is "cannot be asked" (None), not "has none" (empty set): collapsing
        # them 422s every named head on an endpoint that simply does not list. Other HTTP
        # errors are the same answer: cannot be asked.
        return None
    data = r.json()
    loaded = data.get("loaded") if isinstance(data, dict) else None
    if isinstance(loaded, list) and loaded:
        return {str(m) for m in loaded if m}
    # /health answered but named no heads — reachable, and that listing is not a catalog.
    # Empty set, not None: the host was asked. `_probe_state` must not 422 a named head
    # for System One on this answer (GRPH-996).
    return set()


#: The bridge's service name and health route (`gban.harness.SERVICE` / `HEALTH_PATH`). The
#: backend does not import the CLI package, so the wire constants are restated here — and
#: pinned against `cli/src/gban/harness.py`'s source, health answer included, by
#: `tests/test_local_harness_provider.py` (GRPH-2065).
HARNESS_SERVICE = "gban-harness"
HARNESS_HEALTH_PATH = "/health"


def _local_harness(base_url: str, api_key: str) -> set[str] | None:
    """Ask a `gban harness serve` bridge whether it is up and holds this token (GRPH-2064).

    A bridge has no model listing, so before this a `local_harness` credential was always
    "cannot be asked": saved `pending_validation`, retried five times, then `unreachable`,
    and a project pointed at it fell back to the stub hours after a person chose it.

    The bridge's health route is token-gated and sits at the bridge ROOT, not under `/v1`
    (the credential's base_url is `.../v1` for the completions route). Only the bridge's
    own authenticated answer — `{"service": "gban-harness", "ok": true}` — counts. Then the
    bridge serves every harness model; which harness is actually signed in and available is
    the offer gate's question (`platform.check_harness_offered`), not this probe's.

    Anything else (down, wrong token, a different listener) is None: cannot be asked.
    """
    if not api_key:
        return None
    parts = urlsplit(base_url)
    if not parts.scheme or not parts.netloc:
        return None
    r = httpx.get(f"{parts.scheme}://{parts.netloc}{HARNESS_HEALTH_PATH}",
                  headers={"Authorization": f"Bearer {api_key}"}, timeout=TIMEOUT)
    r.raise_for_status()
    data = r.json()
    if (isinstance(data, dict) and data.get("service") == HARNESS_SERVICE
            and data.get("ok") is True):
        return set(registry.HARNESS_MODELS)
    return None


def _scrub(text: str, api_key: str) -> str:
    """Never let the key into a message, a log line or a stored error."""
    return text.replace(api_key, "***") if api_key else text


def explain_failure(exc: BaseException, provider_id: str, base_url: str, api_key: str = "") -> str:
    """One sentence a person can act on for why the provider could not be asked (GRPH-3751).

    Never quotes the exception text or a response body, so the API key cannot reach it.
    """
    where = base_url or "(no endpoint)"
    if isinstance(exc, httpx.HTTPStatusError):
        code = exc.response.status_code
        if code in (401, 403):
            msg = f"The key was refused by {where} (HTTP {code}). Check the key is right and allowed."
        elif code == 404:
            msg = f"The address was not found: {where} answered 404."
            if provider_id == "ollama":
                msg = (f"{where} is not an Ollama server (it answered 404 for /api/tags). "
                       "If it is an OpenAI-compatible service, use the type Custom (OpenAI-compat).")
        else:
            msg = f"The provider's own error: {where} answered HTTP {code}."
    elif isinstance(exc, httpx.TimeoutException):
        msg = f"It took too long: {where} did not answer within {int(TIMEOUT)} seconds."
    elif isinstance(exc, httpx.TransportError):
        msg = f"The host could not be reached: {where}. Check the address and the network."
    else:
        msg = f"{where} answered, but not in a shape this server understands."
    return _scrub(msg, api_key)


def missing_model_message(provider_id: str, model: str, known, api_key: str = "") -> str:
    """The model is not in the provider's list; name up to three close names."""
    msg = f"{provider_id} does not have model {model!r}."
    by_lower = {k.lower(): k for k in known}
    hits = difflib.get_close_matches(model.lower(), list(by_lower), n=3, cutoff=0.6)
    tail = model.lower().rsplit("/", 1)[-1]
    for low in sorted(by_lower):
        if len(hits) < 3 and low.rsplit("/", 1)[-1] == tail and low not in hits:
            hits.append(low)
    close = [by_lower[h] for h in hits[:3]]
    if close:
        msg += " Did you mean: " + ", ".join(close) + "?"
    # A listed name can carry the key (the bounce on eec353859: DeepSeek-v4.1-flash
    # against DeepSeek-v4.1-flash-<KEY>). Scrub the whole sentence, not only the model.
    return _scrub(msg, api_key)


def probe(provider_id: str, base_url: str, api_key: str = "") -> tuple[frozenset[str] | None, str]:
    """`known_models` plus the reason when it could not be asked ("" when there is none)."""
    harness = registry.is_local_harness(provider_id)
    if provider_id not in registry.LISTS_MODELS and not harness:
        return None, ""
    if not base_url:
        return None, ""
    try:
        if harness:
            names = _local_harness(base_url, api_key)
        elif provider_id == "ollama":
            names = _ollama(base_url, api_key)
        elif registry.kind(provider_id) == "systemone":
            names = _systemone(base_url, api_key)
        else:
            names = _openai_compat(base_url, api_key)
    except Exception as exc:  # noqa: BLE001 — unreachable is "unchecked", never "invalid"
        reason = explain_failure(exc, provider_id, base_url, api_key)
        logger.info("model probe: %s at %s could not be asked: %s",
                    provider_id, _scrub(base_url, api_key), reason)
        return None, reason
    if names is None:
        return None, ""
    return frozenset(names), ""


def known_models(provider_id: str, base_url: str, api_key: str = "",
                 reasons: list[str] | None = None) -> frozenset[str] | None:
    """What this provider says it can run, or `None` when it cannot be asked.

    `None` is returned for a provider with no listing endpoint AND for one that could not
    be reached. Both are honestly "unchecked": refusing a save because a host was briefly
    down would break a correct edit for a reason that has nothing to do with the edit.
    """
    names, reason = probe(provider_id, base_url, api_key)
    if reason and reasons is not None:
        reasons.append(reason)
    return names
