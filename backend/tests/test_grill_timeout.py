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

    monkeypatch.setattr(openai_compat.time, "monotonic", monotonic)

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
    assert seen["timeout"] is not None and seen["timeout"].read == budget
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
    """A clock only a provider moves. `failover._now` is the budget's one reading of time."""
    from app.services import failover

    now = {"t": 1000.0}
    monkeypatch.setattr(failover, "_now", lambda: now["t"])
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
