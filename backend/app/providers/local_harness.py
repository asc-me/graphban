"""The `local_harness` provider (GRPH-P106 Server provider): a host-side harness bridge.

`gban harness serve` runs on the host and answers an OpenAI-compatible
`POST /v1/chat/completions` by running Claude Code or the Grok CLI once in print mode. This
adapter is the server's side of that wire: `base_url` is the bridge via
`host.docker.internal`, `model` names the harness, the key is the bridge token.

It is NOT the generic OpenAI-compat adapter, for three reasons the bridge forces:

- **Non-streaming.** The bridge answers one completion per one-shot run; there is no stream
  to assemble, so `chat()` is a single POST.
- **A timeout above the bridge's.** The bridge times a harness out at 120s by default and
  answers a typed `timeout` error. The server's own call timeout sits above that, so the
  error a person sees is the bridge's, which names the harness, and not a bare read timeout.
- **Typed bridge errors.** A usage limit, a sign-in prompt, a timeout and a broken harness
  are each a distinct `error.type`; each surfaces under its own name, never as an empty
  answer and never as a stub verdict.
- **Busy is retried.** A bridge whose per-harness queue is full answers 503 `busy`; the
  adapter waits and tries again, and a bridge still busy after that is a retryable
  unavailability, the same as another provider's transient 503 — never a stub answer.
"""
from __future__ import annotations

import time

import httpx

from app import errors
from app.config import settings
from app.providers.base import _tagged, provider_errors, require_answer

#: The bridge's fixed default port (`gban.harness.DEFAULT_PORT`), reached from inside the
#: server container through the Docker host gateway (`docker-compose.yml` extra_hosts).
DEFAULT_BASE_URL = "http://host.docker.internal:18765/v1"
#: The bridge's own per-request timeout (`gban.harness.DEFAULT_TIMEOUT`).
BRIDGE_TIMEOUT = 120.0
#: Seconds the server waits beyond the bridge's timeout, so the bridge's typed error wins.
_MARGIN = 30.0

#: A busy bridge (its per-harness queue is full, GRPH-2059) is a temporary unavailability:
#: the call is retried this many times in all, waiting the bridge's `Retry-After` (capped)
#: between tries. Still busy after that, it raises a RETRYABLE error (503) — failover may
#: try another credential — and never falls back to a stub answer.
BUSY_ATTEMPTS = 3
BUSY_MAX_WAIT = 10.0
BUSY_DEFAULT_WAIT = 2.0
#: Patched in tests; the wait between busy retries.
_sleep = time.sleep


def _busy_wait(response: httpx.Response) -> float:
    try:
        wait = float(response.headers.get("Retry-After") or BUSY_DEFAULT_WAIT)
    except ValueError:
        wait = BUSY_DEFAULT_WAIT
    return min(max(wait, 0.0), BUSY_MAX_WAIT)


def _is_busy(response: httpx.Response) -> bool:
    if response.status_code != 503:
        return False
    try:
        err = (response.json() or {}).get("error") or {}
    except ValueError:
        return False
    return isinstance(err, dict) and err.get("type") == "busy"


#: What a person reads for each typed bridge error.
_ERROR_TEXT = {
    "usage_limit": "hit its usage limit",
    "not_signed_in": "is not signed in",
    "timeout": "timed out",
    "harness_error": "failed",
    "harness_unavailable": "is unavailable",
    "busy": "is busy",
    "unauthorized": "refused the bridge token",
}
_HINTS = {
    "usage_limit": "the harness's own subscription limit was reached; it resets on the "
                   "vendor's schedule, or point this role at another provider",
    "not_signed_in": "sign in to the harness on the host, then run `gban doctor`",
    "busy": "the bridge's queue for this harness stayed full; this is temporary and worth "
            "retrying shortly",
    "unauthorized": "the credential's key must be the bridge token (`gban harness serve` "
                    "prints where it is stored)",
}


def call_timeout(seconds: float | None = None) -> float:
    """The server's wait for one bridge call: always above the bridge's own timeout."""
    budget = float(settings.llm_timeout_seconds if seconds is None else seconds)
    return max(budget, BRIDGE_TIMEOUT + _MARGIN)


def _bridge_error(exc: httpx.HTTPStatusError, model: str, endpoint: str):
    """The bridge's typed error as an actionable provider error, carrying its status."""
    status = exc.response.status_code
    try:
        err = (exc.response.json() or {}).get("error") or {}
    except ValueError:
        err = {}
    kind = str(err.get("type") or "") if isinstance(err, dict) else ""
    if not kind:
        return None
    message = str(err.get("message") or "") if isinstance(err, dict) else ""
    what = _ERROR_TEXT.get(kind, "failed")
    out = errors.Unavailable(
        f"local harness {model!r} ({endpoint}) {what} [{kind}]"
        + (f": {message[:200]}" if message else ""),
        hint=_HINTS.get(kind, "check `gban doctor` on the host running the bridge"),
    )
    out.harness_error = kind
    # 401 is the bridge token or the harness's sign-in: neither changes by waiting.
    return _tagged(out, status=status)


class LocalHarnessChat:
    """Chat through the harness bridge. One POST per call; no streaming, no tools (D4)."""

    def __init__(self, base_url: str, api_key: str, model: str):
        self.base_url = (base_url or DEFAULT_BASE_URL).rstrip("/")
        self.api_key = api_key or ""
        self.model = model

    def _headers(self) -> dict:
        h = {"Content-Type": "application/json"}
        if self.api_key:
            h["Authorization"] = f"Bearer {self.api_key}"
        return h

    def _post(self, messages: list[dict], *, json_mode: bool = False,
              timeout: float | None = None) -> str:
        body: dict = {"model": self.model, "messages": messages}
        if json_mode:
            body["response_format"] = {"type": "json_object"}
        with provider_errors("local harness", model=self.model, endpoint=self.base_url):
            for attempt in range(1, BUSY_ATTEMPTS + 1):
                r = httpx.post(f"{self.base_url}/chat/completions", headers=self._headers(),
                               json=body, timeout=httpx.Timeout(call_timeout(timeout), connect=5.0))
                if attempt == BUSY_ATTEMPTS or not _is_busy(r):
                    break
                _sleep(_busy_wait(r))
            try:
                r.raise_for_status()
            except httpx.HTTPStatusError as exc:
                typed = _bridge_error(exc, self.model, self.base_url)
                if typed is not None:
                    raise typed from None
                raise
            try:
                data = r.json()
            except ValueError:
                data = {}  # not a completion: falls to EmptyAnswer below, never an answer
        usage = data.get("usage") if isinstance(data, dict) else None
        if isinstance(usage, dict):
            from app.providers import llm_meter

            # Only what the harness reported; absent usage stays absent (never zeros).
            llm_meter.record_usage(input=usage.get("prompt_tokens"),
                                   output=usage.get("completion_tokens"))
        try:
            content = data["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError):
            content = None
        if not isinstance(content, str):
            content = ""
        return require_answer(content, "local harness", model=self.model,
                              endpoint=self.base_url)

    def chat(self, *, system: str, context: str, question: str,
             temperature: float | None = None, timeout: float | None = None) -> str:
        user = f"Project context:\n{context}\n\nQuestion: {question}" if context else question
        messages = ([{"role": "system", "content": system}] if system else []) + [
            {"role": "user", "content": user}]
        return self._post(messages, timeout=timeout)


class LocalHarnessExtractor:
    def __init__(self, base_url: str, api_key: str, model: str):
        self._chat = LocalHarnessChat(base_url, api_key, model)

    def extract(self, *, title: str, description: str) -> list[str]:
        system = (
            "You distill a completed dev task into 1-3 durable, reusable memory shards "
            "(decisions, learnings, conventions). Reply with one shard per line, no numbering."
        )
        out = self._chat.chat(system=system, context="",
                              question=f"Task: {title}\n\nDetails: {description}")
        return [ln.strip("-• ").strip() for ln in out.splitlines() if ln.strip()][:3]


def chat(base_url: str, api_key: str, model: str) -> LocalHarnessChat:
    return LocalHarnessChat(base_url, api_key, model)


def extractor(base_url: str, api_key: str, model: str) -> LocalHarnessExtractor:
    return LocalHarnessExtractor(base_url, api_key, model)
