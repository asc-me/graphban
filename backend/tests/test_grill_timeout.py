"""GRPH-505 — a timeout that says it is one, and gets one more go.

**Found by using it, and the first diagnosis was falsified by measuring.** "The PRD is too
long" was a satisfying story built on two data points: `grill_prd` timed out twice on a 46k
PRD and succeeded twenty minutes later with nothing changed. Measured against the real host
and the configured model, 80k characters answer in 57s and the 46k case in 51s — comfortably
inside the 90s budget, and not monotonic in length at all.

So the fix is not a bigger budget. It is: try once more, and when both attempts fail, say
something a caller can act on.

The load-bearing test is not "a grill completes" — that passes today. It is a client that
times out ONCE and then succeeds.
"""
from __future__ import annotations

import pytest

from app import errors
from app.services import prds as prd_svc


@pytest.fixture()
def db(client):
    from app.db import SessionLocal

    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


class Flaky:
    """Times out `fail_times` times, then answers."""

    model = "qwen3.6:35b-a3b-coding-mtp-q4_K_M"

    def __init__(self, fail_times: int, answer: str = "- a question"):
        self.fail_times = fail_times
        self.answer = answer
        self.calls = 0

    def chat(self, **kwargs) -> str:
        self.calls += 1
        if self.calls <= self.fail_times:
            raise TimeoutError("timed out")
        return self.answer


def test_one_timeout_becomes_a_slow_success():
    """THE CRITERION. This is exactly what happened manually — the retry that worked."""
    chat = Flaky(fail_times=1)

    answer, retried = prd_svc.chat_with_retry(chat, provider="ollama", model=chat.model,
                                              system="s", context="c", question="q")

    assert answer == "- a question"
    assert retried is True, "a caller cannot tell a slow success from a fast one otherwise"
    assert chat.calls == 2


def test_a_call_that_works_first_time_is_not_reported_as_retried():
    """The control. `retried` that was always True would carry no information."""
    chat = Flaky(fail_times=0)

    answer, retried = prd_svc.chat_with_retry(chat, provider="ollama", model=chat.model,
                                              system="s", context="c", question="q")

    assert retried is False and chat.calls == 1


def test_a_persistent_timeout_names_the_model_and_the_budget():
    """The other half of the defect: a bare timeout is indistinguishable from a dead server,
    a broken PRD, and a misconfigured model. The message has to separate them."""
    chat = Flaky(fail_times=99)

    with pytest.raises(errors.ModelTimedOut) as exc:
        prd_svc.chat_with_retry(chat, provider="ollama", model=chat.model,
                                system="s", context="c", question="q")

    message = str(exc.value)
    assert chat.model in message, "which model"
    assert "90" in message, "which budget"
    assert "transient" in message, "whether trying again is worth it"
    assert exc.value.hint, "a refusal must carry the machine-readable next step (AL-47)"


def test_it_stops_after_two_attempts_rather_than_looping():
    """A loop with backoff turns 'slow' into 'hangs for five minutes'. The caller has a budget
    too, and the observed failure resolved on ONE retry."""
    chat = Flaky(fail_times=99)

    with pytest.raises(errors.ModelTimedOut):
        prd_svc.chat_with_retry(chat, provider="ollama", model=chat.model,
                                system="s", context="c", question="q")

    assert chat.calls == prd_svc.CHAT_ATTEMPTS == 2


def test_the_timeout_code_is_its_own_so_a_caller_can_branch_on_it():
    """`unavailable` means an operator must change something before a retry can help, which is
    the opposite of what was measured. Collapsing them is the defect."""
    assert errors.ModelTimedOut.code == "model_timeout"
    assert errors.ModelTimedOut.code != errors.Unavailable.code


class Broken:
    """Fails for a reason that waiting cannot fix."""

    model = "m"

    def __init__(self):
        self.calls = 0

    def chat(self, **kwargs):
        self.calls += 1
        raise ValueError("401 Unauthorized: invalid api key")


def test_a_failure_that_is_not_a_timeout_is_not_retried():
    """A refused key does not become true by waiting, and retrying it doubles the delay before
    anybody sees the real problem."""
    chat = Broken()

    with pytest.raises(ValueError):
        prd_svc.chat_with_retry(chat, provider="openai", model="m",
                                system="s", context="c", question="q")

    assert chat.calls == 1
    

@pytest.mark.parametrize("exc", [
    TimeoutError("timed out"),
    Exception("ReadTimeout"),
    type("ReadTimeout", (Exception,), {})("connection lost"),
])
def test_timeouts_are_recognised_across_provider_shapes(exc):
    """The provider layer is plain httpx for some vendors and an SDK for others. Matching on
    the exception's NAME as well as its text is what keeps this from being tied to the set of
    providers that exist today."""
    assert prd_svc._is_timeout(exc) is True


def test_something_that_merely_mentions_time_is_not_a_timeout():
    """The control for the matcher. Over-matching would retry real failures."""
    assert prd_svc._is_timeout(ValueError("time to fix your config")) is False


# ---- through the MCP surface, which is where the caller actually sees it -------------------


def _rpc(client, key, tool, args=None):
    return client.post(
        "/api/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
              "params": {"name": tool, "arguments": args or {}}},
        headers={"X-API-Key": key},
    ).json()["result"]


def test_grill_prd_reports_whether_it_needed_a_second_attempt(client, auth, db):
    """Reported to the CALLER, not only to the server's log. Somebody whose grill was slow can
    tell contention from a hung server without shell access to the host.

    The field is also declared in the tool's outputSchema, so GRPH-495's conformance probe
    covers it — a manifest that promised `retried` and never emitted it would be the same
    class of defect one layer out.
    """
    key = client.post("/api/api-keys", json={"name": "grill"},
                      headers=auth).json()["plaintext"]
    prd = prd_svc.create_prd(db, title="Spec", project_id="core",
                             body="# Spec\n\n## 1. Overview\n\nSomething.\n")

    out = _rpc(client, key, "grill_prd", {"prd_id": prd.id})

    assert not out.get("isError"), out
    body = out["structuredContent"]
    assert "questions" in body
    assert body["retried"] is False, "the stub provider answers first time"


def test_a_timed_out_request_at_180_returns_graphbans_message(client, auth, db, monkeypatch):
    """GRPH-3791. A call configured for 180s that hits that limit returns Graphban's
    deadline message to the caller. A 504 or a generic error at this boundary is the
    defect: the proxy tests only read the Caddyfile, and the provider test at 0.5s
    never leaves the adapter.

    The clock steps past the budget, so the request takes the real provider path
    and does not wait 180 seconds.
    """
    import httpx

    from app.config import settings
    from app.providers import openai_compat
    from app.services.platform import Resolved

    budget = 180.0
    monkeypatch.setattr(settings, "llm_timeout_seconds", budget)
    now = {"t": 0.0}

    def monotonic():
        # Each read moves further than the budget, so the deadline set on one read
        # is already past on the next. Extra reads in between still fire it.
        now["t"] += budget + 1
        return now["t"]

    # Drive the adapter clock, not `time.monotonic`: the request budget (GRPH-3792)
    # reads `providers.base._now`, and jumping the shared module clock would spend
    # that budget before this call's own deadline fired.
    monkeypatch.setattr(openai_compat, "_now", monotonic)

    seen: dict = {}

    class _Chunk:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def raise_for_status(self):
            pass

        def iter_lines(self):
            yield 'data: {"choices": [{"delta": {"content": "x"}}]}'

    def fake_stream(method, url, **kw):
        seen["timeout"] = kw.get("timeout")
        seen["url"] = url
        return _Chunk()

    monkeypatch.setattr(httpx, "stream", fake_stream)
    chat = openai_compat.OpenAICompatChat("https://gw.example/v1", "k", "slow-model")
    monkeypatch.setattr(
        prd_svc.platform_svc, "resolve_role",
        lambda *_a, **_k: Resolved("openai", chat, model="slow-model"),
    )

    key = client.post("/api/api-keys", json={"name": "timeout-180"},
                      headers=auth).json()["plaintext"]
    prd = prd_svc.create_prd(db, title="Spec", project_id="core",
                             body="# Spec\n\n## 1. Overview\n\nSomething.\n")
    response = client.post(
        "/api/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
              "params": {"name": "grill_prd", "arguments": {"prd_id": prd.id}}},
        headers={"X-API-Key": key},
    )

    assert response.status_code != 504
    assert response.status_code == 200, response.text
    result = response.json()["result"]
    assert result.get("isError") is True, result
    text = result["content"][0]["text"]
    err = result["structuredContent"]["error"]
    assert err["code"] != "internal", text
    assert f"exceeded the {budget}s total deadline" in err["message"], err
    assert "slow-model" in err["message"]
    assert f"exceeded the {budget}s total deadline" in text
    assert "LLM_TIMEOUT_SECONDS" in text
    assert seen["timeout"] is not None and seen["timeout"].limit == budget
    assert str(seen["url"]).endswith("/chat/completions")


# ---- one budget for the retry and the credential chain (GRPH-3791, second defect) ----------
#
# The proxy's wait was sized for ONE model call. A provider that sends nothing is retried, and
# each attempt walks a credential chain, so the API answered long after the proxy had sent its
# own 504. These tests run a clock the fake provider moves, so a 180s wait costs no time.


def _proxy_wait_seconds(llm: float) -> int:
    """What the web proxy waits at this limit, read from the entrypoint that sets it."""
    from tests.test_caddy_front_end import _proxy_timeout_for

    return int(_proxy_timeout_for(str(int(llm))).rstrip("s"))


@pytest.fixture()
def clock(monkeypatch):
    """A clock only a provider moves. The budget and each adapter's stream deadline read
    time through one `_now` apiece, and all three read this."""
    from app.providers import ollama, openai_compat
    from app.services import failover

    now = {"t": 1000.0}
    for module in (failover, openai_compat, ollama):
        monkeypatch.setattr(module, "_now", lambda: now["t"])
    return now


def _silent_provider(monkeypatch, clock, limit: float):
    """`httpx.stream` against a provider that connects and then sends nothing: the connect
    takes its 5s, the read waits the whole limit, and httpx raises ReadTimeout."""
    import httpx

    calls = {"n": 0}

    def hang(method, url, **kw):
        calls["n"] += 1
        assert kw["timeout"].read == limit, "the adapter waits the limit that is set"
        clock["t"] += kw["timeout"].connect + kw["timeout"].read
        raise httpx.ReadTimeout("The read operation timed out")

    monkeypatch.setattr(httpx, "stream", hang)
    return calls


def test_a_read_timeout_at_180_answers_before_the_proxy_gives_up(
        client, auth, db, monkeypatch, clock):
    """THE CRITERION for GRPH-3791. A provider that sends nothing for 180s is asked twice, and
    the caller still gets Graphban's own `model_timeout` inside the proxy's wait. The test
    before this one could not see the defect: it took the one path that is not retried."""
    from app import providers
    from app.config import settings
    from app.services import failover
    from app.services.platform import Resolved

    limit = 180.0
    monkeypatch.setattr(settings, "llm_timeout_seconds", limit)
    calls = _silent_provider(monkeypatch, clock, limit)
    chat = providers.build_chat("openai", base_url="https://gw.example/v1", api_key="k",
                                model="slow-model", project_id="core")
    monkeypatch.setattr(prd_svc.platform_svc, "resolve_role",
                        lambda *_a, **_k: Resolved("openai", chat, model="slow-model"))
    key = client.post("/api/api-keys", json={"name": "read-timeout-180"},
                      headers=auth).json()["plaintext"]
    prd = prd_svc.create_prd(db, title="Spec", project_id="core",
                             body="# Spec\n\n## 1. Overview\n\nSomething.\n")

    started = clock["t"]
    response = client.post(
        "/api/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
              "params": {"name": "grill_prd", "arguments": {"prd_id": prd.id}}},
        headers={"X-API-Key": key},
    )
    waited = clock["t"] - started

    assert response.status_code == 200, response.text
    result = response.json()["result"]
    assert result.get("isError") is True, result
    err = result["structuredContent"]["error"]
    assert err["code"] == "model_timeout", err
    assert "180.0s, twice" in err["message"] and "slow-model" in err["message"], err
    assert calls["n"] == prd_svc.CHAT_ATTEMPTS, "the retry GRPH-505 bought is still made"
    assert waited == prd_svc.CHAT_ATTEMPTS * (5 + limit)
    assert waited <= failover.budget_seconds(prd_svc.CHAT_ATTEMPTS, limit)
    assert waited < _proxy_wait_seconds(limit), (
        f"the API answered after {waited}s and the proxy waits {_proxy_wait_seconds(limit)}s: "
        "the caller got the proxy's 504, not this message")


class Hangs:
    """One credential of a chain: waits the whole limit, then fails the way a provider
    adapter reports a read timeout (`providers.base.provider_errors`)."""

    model = "m"

    def __init__(self, clock, seconds: float, log: list, name: str):
        self.clock, self.seconds, self.log, self.name = clock, seconds, log, name

    def chat(self, **kwargs):
        from app.providers.base import _tagged

        self.log.append(self.name)
        self.clock["t"] += self.seconds
        raise _tagged(errors.Unavailable(f"{self.name} timed out"), status=None, retryable=True)


@pytest.mark.parametrize("limit", [90.0, 180.0])
def test_a_chain_of_silent_credentials_stops_inside_the_proxys_wait(monkeypatch, clock, limit):
    """Two attempts down a chain of three was six full waits: 1110s at 180, against a proxy
    that waits 390. The budget is shared, so the chain stops where the retry would."""
    from app.config import settings
    from app.services import failover

    monkeypatch.setattr(settings, "llm_timeout_seconds", limit)
    asked: list = []
    chain = failover.FailoverChat(
        primary=Hangs(clock, 5 + limit, asked, "primary"), primary_id="c1",
        default=Hangs(clock, 5 + limit, asked, "default"), default_id="c2",
        fallback=Hangs(clock, 5 + limit, asked, "fallback"), fallback_id="c3",
    )

    started = clock["t"]
    with pytest.raises(errors.ModelTimedOut) as exc:
        prd_svc.chat_with_retry(chain, provider="openai", model="m",
                                system="s", context="c", question="q")
    waited = clock["t"] - started

    assert asked == ["primary", "default"], "a timeout still gets one more go, on the next rung"
    assert waited <= failover.budget_seconds(prd_svc.CHAT_ATTEMPTS, limit)
    assert waited < _proxy_wait_seconds(limit)
    assert "was not asked again" in str(exc.value), "one attempt ran, so it does not say twice"
    assert "twice" not in str(exc.value)
    assert isinstance(exc.value.__cause__, failover.BothFailed), "both failures are kept"


def test_a_first_attempt_that_used_the_retrys_time_is_not_retried(monkeypatch, clock):
    """A stream that trickles up to the limit and then goes quiet ends near twice the limit.
    A second attempt after that would end past the proxy's wait."""
    from app.config import settings

    limit = 180.0
    monkeypatch.setattr(settings, "llm_timeout_seconds", limit)
    asked: list = []

    with pytest.raises(errors.ModelTimedOut) as exc:
        prd_svc.chat_with_retry(Hangs(clock, 2 * limit - 1, asked, "slow"), provider="openai",
                                model="m", system="s", context="c", question="q")

    assert asked == ["slow"]
    assert "LLM_TIMEOUT_SECONDS" in str(exc.value) and "transient" in str(exc.value)


def test_a_timeout_that_came_early_still_gets_its_retry(monkeypatch, clock):
    """The control for the budget. A refused connect costs 5s, not the limit: the retry runs,
    and a retry that hangs for the whole limit still ends inside the proxy's wait."""
    from app.config import settings
    from app.services import failover

    limit = 180.0
    monkeypatch.setattr(settings, "llm_timeout_seconds", limit)

    class ConnectThenHang:
        model = "m"
        calls = 0

        def chat(self, **kwargs):
            self.calls += 1
            clock["t"] += 5 if self.calls == 1 else 5 + limit
            raise TimeoutError("timed out")

    chat = ConnectThenHang()
    started = clock["t"]
    with pytest.raises(errors.ModelTimedOut) as exc:
        prd_svc.chat_with_retry(chat, provider="openai", model="m",
                                system="s", context="c", question="q")

    assert chat.calls == 2 and "twice" in str(exc.value)
    assert clock["t"] - started <= failover.budget_seconds(prd_svc.CHAT_ATTEMPTS, limit)


def test_a_chain_called_on_its_own_has_the_same_budget(monkeypatch, clock):
    """Most callers reach the chain without `chat_with_retry`: the agent chat, `grill_apply`,
    the judges. Three silent credentials were three full waits there, 555s at 180."""
    from app.config import settings
    from app.services import failover

    limit = 180.0
    monkeypatch.setattr(settings, "llm_timeout_seconds", limit)
    asked: list = []
    chain = failover.FailoverChat(
        primary=Hangs(clock, 5 + limit, asked, "primary"), primary_id="c1",
        default=Hangs(clock, 5 + limit, asked, "default"), default_id="c2",
        fallback=Hangs(clock, 5 + limit, asked, "fallback"), fallback_id="c3",
    )

    started = clock["t"]
    with pytest.raises(failover.BothFailed) as exc:
        chain.chat(system="s", context="c", question="q")

    assert asked == ["primary", "default"]
    assert clock["t"] - started < _proxy_wait_seconds(limit)
    assert [cid for cid, _ in exc.value.others] == ["c2"], "only what was tried is reported"
    assert failover.room_for_another_call(), "no budget is left behind once the call ends"


def test_credentials_that_fail_fast_are_all_still_tried(monkeypatch, clock):
    """The control. Failover exists for a throttled or faulty credential, which answers in
    about a second. The budget must not take the third credential away from that."""
    from app.config import settings
    from app.services import failover

    monkeypatch.setattr(settings, "llm_timeout_seconds", 180.0)
    asked: list = []
    chain = failover.FailoverChat(
        primary=Hangs(clock, 1, asked, "primary"), primary_id="c1",
        default=Hangs(clock, 1, asked, "default"), default_id="c2",
        fallback=Hangs(clock, 1, asked, "fallback"), fallback_id="c3",
    )

    with pytest.raises(failover.BothFailed):
        chain.chat(system="s", context="c", question="q")

    assert asked == ["primary", "default", "fallback"]


def test_the_three_counts_of_attempts_are_one_number():
    """The retry, the chain's budget and the proxy's wait are each sized by a count of
    full-length waits. The proxy's copy is checked in `test_caddy_front_end`."""
    from app.services import failover

    assert prd_svc.CHAT_ATTEMPTS == failover.MODEL_WAITS


# ---- a stream that starts and then goes quiet (GRPH-3791, third defect) --------------------
#
# httpx hands its read timeout to every read separately. A stream that sent a token just before
# the limit and then stopped was given the whole limit again for the next read: one call ran to
# twice `LLM_TIMEOUT_SECONDS`, and as the retry of a silent first attempt the request ended at
# 544s against a proxy that waits 390. `StreamDeadline.read` is what is LEFT of the limit, and
# `deadline_lines` gives that to each read.


class _Stalls:
    """A streamed response: `lines` arrive `gap` seconds apart, then nothing. The read that
    finds nothing waits for the timeout it was handed, as a socket does, and times out."""

    def __init__(self, clock, timeout, lines, gap: float):
        self.clock, self.timeout, self.lines, self.gap = clock, timeout, lines, gap

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def raise_for_status(self):
        pass

    def iter_lines(self):
        import httpx

        for line in self.lines:
            self.clock["t"] += self.gap
            yield line
        self.clock["t"] += self.timeout.read
        raise httpx.ReadTimeout("The read operation timed out")


def test_a_stream_that_stalls_on_the_retry_still_answers_before_the_proxy_gives_up(
        client, auth, db, monkeypatch, clock):
    """The reviewer's case, whole. The first attempt sends nothing for 180s. The retry sends
    one line at 179s and then stops. The caller gets Graphban's error at 365s; it was 544s."""
    import httpx

    from app import providers
    from app.config import settings
    from app.services.platform import Resolved

    limit = 180.0
    monkeypatch.setattr(settings, "llm_timeout_seconds", limit)
    calls = {"n": 0}

    def stream(method, url, **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            clock["t"] += kw["timeout"].connect + kw["timeout"].read
            raise httpx.ReadTimeout("The read operation timed out")
        return _Stalls(clock, kw["timeout"], ["data: {}"], gap=179.0)

    monkeypatch.setattr(httpx, "stream", stream)
    chat = providers.build_chat("openai", base_url="https://gw.example/v1", api_key="k",
                                model="slow-model", project_id="core")
    monkeypatch.setattr(prd_svc.platform_svc, "resolve_role",
                        lambda *_a, **_k: Resolved("openai", chat, model="slow-model"))
    key = client.post("/api/api-keys", json={"name": "stalled-stream"},
                      headers=auth).json()["plaintext"]
    prd = prd_svc.create_prd(db, title="Spec", project_id="core",
                             body="# Spec\n\n## 1. Overview\n\nSomething.\n")

    started = clock["t"]
    response = client.post(
        "/api/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
              "params": {"name": "grill_prd", "arguments": {"prd_id": prd.id}}},
        headers={"X-API-Key": key},
    )
    waited = clock["t"] - started

    assert waited < _proxy_wait_seconds(limit), (
        f"the API answered after {waited}s and the proxy waits {_proxy_wait_seconds(limit)}s")
    assert response.status_code == 200, response.text
    result = response.json()["result"]
    assert result.get("isError") is True, result
    err = result["structuredContent"]["error"]
    assert err["code"] != "internal", err
    assert f"exceeded the {limit}s total deadline" in err["message"], err
    assert calls["n"] == 2
    assert waited == (5 + limit) + limit, "the retry ends AT its own limit, not a read later"


def _adapter(name: str):
    from app.providers import ollama, openai_compat

    if name == "ollama":
        return ollama.chat(base_url="http://ollama.example:11434", model="m", auth_key="")
    return openai_compat.OpenAICompatChat("https://gw.example/v1", "k", "m")


def _a_line(name: str) -> str:
    if name == "ollama":
        return '{"message": {"content": "x"}}'
    return 'data: {"choices": [{"delta": {"content": "x"}}]}'


@pytest.mark.parametrize("name", ["openai-compat", "ollama"])
@pytest.mark.parametrize("last_line_at", [1.0, 90.0, 179.0])
def test_a_stalled_stream_ends_at_the_limit_whenever_it_stalls(
        monkeypatch, clock, name, last_line_at):
    """One call, both streaming adapters. Wherever the last token lands, the call ends at the
    limit: the stalled read is given what is left, not the limit again."""
    import httpx

    from app.config import settings

    limit = 180.0
    monkeypatch.setattr(settings, "llm_timeout_seconds", limit)
    monkeypatch.setattr(httpx, "stream", lambda method, url, **kw: _Stalls(
        clock, kw["timeout"], [_a_line(name)], gap=last_line_at))

    started = clock["t"]
    with pytest.raises(errors.Unavailable) as exc:
        _adapter(name).chat(system="s", context="c", question="q")

    assert clock["t"] - started == limit
    assert f"exceeded the {limit}s total deadline" in str(exc.value)
    assert exc.value.retryable is True, "a fallback credential is still worth asking"


@pytest.mark.parametrize("name", ["openai-compat", "ollama"])
def test_a_stream_that_never_stops_sending_is_cut_at_the_limit(monkeypatch, clock, name):
    """The other way to outlive the limit. Ollama had no check for it at all: a model that
    kept sending a token every few seconds had no upper bound, and returned ok."""
    import httpx

    from app.config import settings

    limit = 180.0
    monkeypatch.setattr(settings, "llm_timeout_seconds", limit)
    monkeypatch.setattr(httpx, "stream", lambda method, url, **kw: _Stalls(
        clock, kw["timeout"], [_a_line(name)] * 1000, gap=50.0))

    started = clock["t"]
    with pytest.raises(errors.Unavailable) as exc:
        _adapter(name).chat(system="s", context="c", question="q")

    assert clock["t"] - started == 200.0, "the first line past the limit ends it"
    assert "total deadline" in str(exc.value)


def test_a_read_timeout_with_time_left_is_not_called_the_deadline(monkeypatch, clock):
    """The control. A read that times out early is the provider's own silence, and is
    reported as that: the deadline message would send an operator to the wrong setting."""
    import httpx

    from app.config import settings
    from app.providers import openai_compat

    monkeypatch.setattr(settings, "llm_timeout_seconds", 180.0)

    class Early(_Stalls):
        def iter_lines(self):
            self.clock["t"] += 10
            raise httpx.ReadTimeout("The read operation timed out")
            yield  # pragma: no cover

    monkeypatch.setattr(httpx, "stream",
                        lambda method, url, **kw: Early(clock, kw["timeout"], [], gap=0))

    with pytest.raises(httpx.ReadTimeout):
        openai_compat.OpenAICompatChat("https://gw.example/v1", "k", "m").chat(
            system="s", context="c", question="q")


# ---- the same, against a real socket --------------------------------------------------------
#
# The tests above drive a clock, and a double that asks `timeout.read` proves only that the
# number is right. Whether httpx WAITS that long is a fact about sockets, so this one opens a
# connection: a server answers, sends one line, and then holds the connection and says nothing.


@pytest.fixture()
def quiet_server():
    """An HTTP server on localhost. `serve(line, after)` sends the headers at once, `line`
    `after` seconds later, and then nothing until the test ends."""
    import socket
    import threading

    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    done = threading.Event()
    plan: dict = {}

    def run():
        conn, _ = listener.accept()
        with conn:
            conn.recv(65536)
            conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n"
                         b"Transfer-Encoding: chunked\r\n\r\n")
            done.wait(plan["after"])
            body = (plan["line"] + "\n").encode()
            conn.sendall(b"%x\r\n%s\r\n" % (len(body), body))
            done.wait(30)

    thread = threading.Thread(target=run, daemon=True)

    def serve(line: str, after: float) -> str:
        plan.update(line=line, after=after)
        thread.start()
        return f"http://127.0.0.1:{listener.getsockname()[1]}"

    yield serve
    done.set()
    thread.join(5)
    listener.close()


@pytest.mark.parametrize("name", ["openai-compat", "ollama"])
def test_a_real_connection_that_goes_quiet_is_cut_at_the_limit(monkeypatch, quiet_server, name):
    """Limit 2s, one line at 1s, then silence. Cut at the limit the call ends at 2s. Given
    the limit again for the read after the line, it ended at 3s."""
    import time

    from app.config import settings
    from app.providers import ollama, openai_compat

    limit = 2.0
    monkeypatch.setattr(settings, "llm_timeout_seconds", limit)
    base = quiet_server(_a_line(name), after=1.0)
    chat = (ollama.chat(base_url=base, model="m", auth_key="") if name == "ollama"
            else openai_compat.OpenAICompatChat(base, "k", "m"))

    started = time.monotonic()
    with pytest.raises(errors.Unavailable) as exc:
        chat.chat(system="s", context="c", question="q")
    took = time.monotonic() - started

    assert f"exceeded the {limit}s total deadline" in str(exc.value)
    assert limit - 0.1 <= took < limit + 0.6, (
        f"took {took:.2f}s: a read after the line that waits the whole limit ends at 3s")


# ---- a response that arrives a byte at a time (GRPH-3791, fourth defect) --------------------
#
# The limit was bound to the socket only once the response headers had arrived. httpcore reads
# headers in a loop and gives every read the whole limit, so a provider that answered with its
# status line and then one header byte at a time was never cut: 630s at a limit of 180. The
# deadline is bound when the connection is opened now, so it covers the request, the headers,
# a buffered body and the stream alike.


@pytest.fixture()
def trickling_server():
    """An HTTP server on localhost that answers every connection the same way:
    `serve(pieces, gap)` sends each of `pieces` as its own packet, `gap` seconds apart."""
    import socket
    import threading

    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(8)
    done = threading.Event()
    plan: dict = {}

    def answer(conn):
        with conn:
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            conn.recv(1 << 20)
            try:
                for piece in plan["pieces"]:
                    conn.sendall(piece)
                    if done.wait(plan["gap"]):
                        return
                done.wait(30)
            except OSError:
                pass  # the client gave up, which is the point

    def accept():
        while not done.is_set():
            try:
                conn, _ = listener.accept()
            except OSError:
                return
            threading.Thread(target=answer, args=(conn,), daemon=True).start()

    def serve(pieces: list[bytes], gap: float) -> str:
        plan.update(pieces=pieces, gap=gap)
        threading.Thread(target=accept, daemon=True).start()
        return f"http://127.0.0.1:{listener.getsockname()[1]}"

    yield serve
    done.set()
    listener.close()


def _header_a_byte_at_a_time(extra: int = 6) -> list[bytes]:
    """A status line, a header that is not finished, `extra` single bytes, then the rest."""
    return ([b"HTTP/1.1 200 OK\r\nX-Note: "] + [b"x"] * extra
            + [b"\r\nContent-Length: 0\r\n\r\n"])


def test_headers_a_byte_at_a_time_still_answer_before_the_proxy_gives_up(
        client, auth, db, monkeypatch, clock, trickling_server):
    """The reviewer's case, whole: a real connection, a driven clock. Every read of the socket
    that returns bytes costs 90s. Unbound, the eight reads of this response cost 720s an
    attempt. Bound, the third read of each attempt finds nothing left."""
    from httpcore._backends.sync import SyncStream

    from app import providers
    from app.config import settings
    from app.services import failover
    from app.services.platform import Resolved

    limit = 180.0
    monkeypatch.setattr(settings, "llm_timeout_seconds", limit)
    real_read = SyncStream.read
    reads = {"n": 0}

    def read(self, max_bytes, timeout=None):
        data = real_read(self, max_bytes, timeout)
        if data:
            reads["n"] += 1
            clock["t"] += 90.0
        return data

    monkeypatch.setattr(SyncStream, "read", read)
    base = trickling_server(_header_a_byte_at_a_time(), gap=0.05)
    chat = providers.build_chat("openai", base_url=base, api_key="k", model="slow-model",
                                project_id="core")
    monkeypatch.setattr(prd_svc.platform_svc, "resolve_role",
                        lambda *_a, **_k: Resolved("openai", chat, model="slow-model"))
    key = client.post("/api/api-keys", json={"name": "header-trickle"},
                      headers=auth).json()["plaintext"]
    prd = prd_svc.create_prd(db, title="Spec", project_id="core",
                             body="# Spec\n\n## 1. Overview\n\nSomething.\n")

    started = clock["t"]
    response = client.post(
        "/api/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
              "params": {"name": "grill_prd", "arguments": {"prd_id": prd.id}}},
        headers={"X-API-Key": key},
    )
    waited = clock["t"] - started

    assert waited < _proxy_wait_seconds(limit), (
        f"the API answered after {waited}s and the proxy waits {_proxy_wait_seconds(limit)}s")
    assert waited <= failover.budget_seconds(prd_svc.CHAT_ATTEMPTS, limit)
    assert response.status_code == 200, response.text
    result = response.json()["result"]
    assert result.get("isError") is True, result
    err = result["structuredContent"]["error"]
    assert err["code"] == "model_timeout", err
    assert reads["n"] == 4, "two reads an attempt fit in 180s; the third is refused"
    assert waited == prd_svc.CHAT_ATTEMPTS * limit


def _chat_at(name: str, base: str):
    from app.providers import ollama, openai_compat

    if name == "ollama":
        return ollama.chat(base_url=base, model="m", auth_key="")
    return openai_compat.OpenAICompatChat(base, "k", "m")


@pytest.mark.parametrize("name", ["openai-compat", "ollama"])
def test_real_headers_a_byte_at_a_time_are_cut_at_the_limit(monkeypatch, trickling_server, name):
    """Real time, no driven clock. Limit 1s; the headers need 4s to arrive, a byte every
    0.2s, so no single read ever waits long enough to time out by itself."""
    import time

    import httpx

    from app.config import settings

    limit = 1.0
    monkeypatch.setattr(settings, "llm_timeout_seconds", limit)
    chat = _chat_at(name, trickling_server(_header_a_byte_at_a_time(extra=20), gap=0.2))

    started = time.monotonic()
    with pytest.raises((httpx.ReadTimeout, errors.Unavailable)) as exc:
        chat.chat(system="s", context="c", question="q")
    took = time.monotonic() - started

    assert took < limit + 0.7, f"took {took:.2f}s; the headers take 4s to arrive"
    assert prd_svc._is_timeout(exc.value), "silence before an answer is a timeout to retry"


def test_a_real_buffered_answer_a_byte_at_a_time_is_cut_at_the_limit(
        monkeypatch, trickling_server):
    """The tool turn that is not streamed reads its whole body before it returns, through
    the same socket. Limit 1s; the body needs 4s to arrive."""
    import time

    import httpx

    from app.config import settings
    from app.providers import openai_compat

    limit = 1.0
    monkeypatch.setattr(settings, "llm_timeout_seconds", limit)
    pieces = [b"HTTP/1.1 200 OK\r\nContent-Length: 20\r\n\r\n"] + [b" "] * 20
    chat = openai_compat.OpenAICompatChat(trickling_server(pieces, gap=0.2), "k", "m")

    started = time.monotonic()
    with pytest.raises(httpx.ReadTimeout):
        chat._complete([{"role": "user", "content": "q"}], [])
    took = time.monotonic() - started

    assert took < limit + 0.7, f"took {took:.2f}s; the body takes 4s to arrive"


def test_a_request_the_provider_will_not_read_is_cut_at_the_limit(clock):
    """The write side. httpcore hands one timeout to every `send` of a buffer, so a provider
    that takes the request a little at a time had no limit either. The body goes out in
    pieces, and the clock is read before each."""
    import httpx

    from app.providers import base

    wrote: list[int] = []

    class Slow:
        def read(self, max_bytes, timeout=None):
            return b""

        def write(self, buffer, timeout=None):
            assert timeout is not None and timeout <= deadline.left() + 1e-9
            wrote.append(len(buffer))
            clock["t"] += 50.0

    deadline = base.StreamDeadline(180.0, clock=lambda: clock["t"])
    stream = Slow()
    deadline._trace("connection.connect_tcp.complete", {"return_value": stream})

    with pytest.raises(httpx.WriteTimeout):
        stream.write(b"x" * (10 * base._WRITE_PIECE), timeout=180.0)

    assert wrote == [base._WRITE_PIECE] * 4, "four pieces fit in 180s at 50s each"
    with pytest.raises(httpx.ReadTimeout):
        stream.read(1024, timeout=180.0)


def test_a_url_with_a_password_in_it_still_authenticates():
    """Carrying the deadline uses httpx's `auth=`, which turns off what httpx does with
    none: basic auth from the URL. An Ollama behind a reverse proxy relies on that."""
    import base64

    import httpx

    from app.providers import base

    deadline = base.StreamDeadline(5.0)
    request = httpx.Request("POST", "http://user:secret@ollama.example:11434/api/chat")
    sent = next(deadline.on_connection().auth_flow(request))

    assert sent.headers["Authorization"] == "Basic " + base64.b64encode(b"user:secret").decode()
    assert sent.extensions["trace"] == deadline._trace
    plain = next(deadline.on_connection().auth_flow(
        httpx.Request("POST", "http://ollama.example:11434/api/chat")))
    assert "Authorization" not in plain.headers
