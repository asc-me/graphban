"""Provider protocols for the AI layer (F1).

Three capabilities, each behind a Protocol so implementations swap by config:
  - Embedder:  text -> vector           (memory embedding + semantic search)
  - ChatModel: grounded question -> answer  (agent chat sidebar)
  - Extractor: completed item -> lessons     (auto-extraction on done)

The default implementations (see stub.py) are deterministic and dependency-free,
so the whole stack runs offline. Ollama / OpenAI / Anthropic adapters are opt-in.
"""
from __future__ import annotations

import contextvars
import math
import re
import time
from contextlib import contextmanager
from typing import Callable, NamedTuple, Protocol, runtime_checkable

import httpx

from app import errors
from app.config import settings

#: Key-shaped secrets a provider may echo in an error body. Anchored on known prefixes
#: rather than entropy, so a model name or a status phrase is left intact (GRPH-3749).
_KEY_IN_DETAIL = re.compile(
    r"(?:sk-|pk-|xai-|AIza|gsk_|ghp_|gho_|github_pat_|xox[abposr]-|al_sk_|gb_sk_|AKIA|ASIA)"
    r"[A-Za-z0-9._\-]{8,}"
)


def redact_provider_detail(text: str, *, api_key: str = "") -> str:
    """Remove the key actually sent, then catch known key shapes in unbound errors."""
    if not text:
        return text
    if api_key:
        text = text.replace(api_key, "[redacted:key]")
    return _KEY_IN_DETAIL.sub("[redacted:key]", text)


#: HTTP statuses worth trying a DIFFERENT credential for (PRD-25 D-h, S3).
#:
#: The line is the one `gbfleet.client` already draws — *"a bad credential does not become
#: true by waiting"*. 429 and 5xx are about the provider's moment; 401/403/400 are about the
#: credential itself, and asking a second provider the same malformed question spends money to
#: be told the same thing twice.
RETRYABLE_STATUSES = frozenset({408, 409, 425, 429, 500, 502, 503, 504})


def _tagged(exc, *, status: int | None, retryable: bool | None = None):
    """Attach the failover verdict to a provider error.

    **Unknown and vendor-specific statuses are TERMINAL**, and that default is the decision,
    not an oversight (D-h). Failing over on an unclassified error is how one bug becomes a
    doubled bill on every call. The asymmetry is what makes the default safe: a terminal
    misclassification surfaces immediately as an error a human reads, while a retryable one
    hides inside a response that looks fine.
    """
    exc.status = status
    exc.retryable = (status in RETRYABLE_STATUSES) if retryable is None else retryable
    return exc


# ---- wall-clock budgets for a whole request (GRPH-3792) ------------------------------------
#
# DECISION: the request's budget is opened in the MCP tool dispatcher for tool calls (one
# request) and in `prds.approval_judge` for the REST pre-approval judge, which is not a tool
# call. It is not opened inside each low-level adapter, because one adapter call cannot see
# the next call in the same request. The budget never extends an outer one, so a service
# called inside the dispatcher shares the dispatcher's deadline.
#
# The proxy in front waits `REQUEST_WAITS x LLM_TIMEOUT_SECONDS + 30s` (GRPH-3791); the 10s
# margin here leaves it 20s to receive and serialize Graphban's own answer instead of a 504.
REQUEST_WAITS = 2
REQUEST_BUDGET_MARGIN_SECONDS = 10.0

_request_deadline: contextvars.ContextVar[float | None] = contextvars.ContextVar(
    "gb_request_model_deadline", default=None)


def _now() -> float:
    """The clock every model-call budget reads (patched as one point in tests)."""
    return time.monotonic()


@contextmanager
def request_budget(waits: int = REQUEST_WAITS):
    """One wall-clock budget for every model call a single request makes.

    A request that makes several model calls (the approval judge's samples, a grill answer's
    grader calls, a retried answer) can sum past the proxy's wait even when each call is
    bounded (GRPH-3792). Inside this block each call's deadline is capped by the request's
    remaining time, and a call is not started once the budget is spent.
    """
    from app.config import settings

    limit = float(settings.llm_timeout_seconds)
    deadline = _now() + waits * limit + REQUEST_BUDGET_MARGIN_SECONDS
    outer = _request_deadline.get()
    if outer is not None:
        deadline = min(deadline, outer)
    token = _request_deadline.set(deadline)
    try:
        yield deadline
    finally:
        _request_deadline.reset(token)


def request_deadline() -> float | None:
    """The deadline in force for this request, or None when no budget was opened."""
    return _request_deadline.get()


def request_remaining() -> float | None:
    deadline = _request_deadline.get()
    return None if deadline is None else deadline - _now()


def request_has_room() -> bool:
    """Whether the request's model-call budget still allows another call to start."""
    deadline = _request_deadline.get()
    return deadline is None or _now() < deadline


def request_exhausted(*, provider: str, model: str) -> errors.Unavailable:
    """The request's model-call budget is spent.

    Non-retryable on purpose: another credential or another attempt has no time left either,
    and treating it as retryable would let a failover chain start calls that cannot finish.
    The message avoids the word "timeout" because `prds._is_timeout` matches that word, and a
    spent request budget is not a signal to ask the model again.
    """
    from app.config import settings

    limit = float(settings.llm_timeout_seconds)
    exc = errors.Unavailable(
        f"{provider or 'model'} ran out of the request's model-call budget "
        f"({REQUEST_WAITS} x {limit:g}s) before model {model!r} could finish",
        hint="retry the request; if it keeps happening the provider is slower than the "
             "configured AI limit",
    )
    return _tagged(exc, status=None, retryable=False)


class ModelCallLimit(NamedTuple):
    """The wall-clock limit for one model call: its own deadline and the seconds it may use."""

    deadline: float
    seconds: float
    #: True when the request's budget (not `llm_timeout_seconds`) is what caps this call.
    request_limited: bool


def model_call_limit(*, provider: str, model: str,
                    timeout: float | None = None) -> ModelCallLimit:
    """Compute one call's limit, capped by any request budget in force.

    A request whose budget is already spent raises before opening a socket, so a loop of
    model calls stops as soon as the time for another call is gone.
    A caller that names `timeout` uses that limit in place of `llm_timeout_seconds`
    (GRPH-3779); the request budget still caps it (GRPH-3792).
    """
    from app.config import settings

    now = _now()
    limit = float(settings.llm_timeout_seconds if timeout is None else timeout)
    per_call = now + limit
    deadline = _request_deadline.get()
    if deadline is not None:
        if deadline <= now:
            raise request_exhausted(provider=provider, model=model)
        if deadline <= per_call:
            return ModelCallLimit(deadline, deadline - now, True)
    return ModelCallLimit(per_call, limit, False)


#: The shortest wait a read is ever given. A socket timeout of 0 means "do not block", which
#: is a different thing from "time is up", so what is left never reaches it. Also the slack
#: inside which a read timeout counts as the deadline itself. A stream that goes quiet
#: after its last token is therefore cut within the limit plus this margin (GRPH-3792).
_SHORTEST_READ = 0.05
STREAM_DEADLINE_MARGIN_SECONDS = _SHORTEST_READ

#: The most one socket write is handed. httpcore loops over a buffer with the timeout it was
#: given once, so a large request body is written in pieces and the clock is read between them.
_WRITE_PIECE = 16 * 1024


class StreamDeadline(httpx.Timeout):
    """`llm_timeout_seconds` as ONE wall-clock limit on a model call (GRPH-3791).

    httpx gives its timeouts to every socket operation separately. A stream that sent a token
    just before the limit and then went quiet was given a whole new limit for the next read,
    and a response whose headers arrived a byte at a time was given one per byte. One call ran
    to many times `LLM_TIMEOUT_SECONDS`, and the proxy in front answered 504 first.

    Pass this as `timeout=` AND pass `auth=deadline.on_connection()`:

    - as the timeout, it still bounds the connect, and its `read` is what is LEFT of the limit
      at the moment it is asked, which is what a test double of a stalled read waits for;
    - on the connection, every read and write of the socket waits only for what is left, from
      the request's first byte to the body's last, and fails as a timeout once nothing is.
    """

    def __init__(self, limit: float | None = None, *,
                 clock: Callable[[], float] = time.monotonic, connect: float = 5.0) -> None:
        self.limit = float(settings.llm_timeout_seconds if limit is None else limit)
        self._clock = clock
        #: When the call must have ended, on `clock`.
        self.at = clock() + self.limit
        #: True when the request's remaining budget, not `llm_timeout_seconds`, is the cap.
        self.request_limited = False
        super().__init__(self.limit, connect=connect)

    def left(self) -> float:
        """Seconds until the deadline; negative once it has passed."""
        return self.at - self._clock()

    @property
    def read(self) -> float:
        return min(self.limit, max(self.left(), _SHORTEST_READ))

    @read.setter
    def read(self, _value) -> None:
        """httpx assigns `read` in its constructor. Here it is derived, so that is dropped."""

    def on_connection(self) -> httpx.Auth:
        """What carries this deadline to the socket. Pass it as `auth=`.

        `httpx.stream` and `httpx.post` copy the timeout into plain numbers and offer no way
        to reach the connection. They do run an auth flow over the request, and httpcore
        reports every connection it opens to the request's `trace` extension (both are
        documented API). So the auth flow adds the trace, and the trace binds the socket.
        """
        return _OnConnection(self)

    def _trace(self, name: str, info: dict) -> None:
        # `connect_tcp`, `connect_unix_socket` and `start_tls` each complete with the network
        # stream the connection will use. TLS replaces the stream, so each one is bound.
        stream = info.get("return_value") if name.endswith(".complete") else None
        if callable(getattr(stream, "read", None)) and callable(getattr(stream, "write", None)):
            self._bind(stream)

    def _wait(self, timeout: float | None, expired: type[Exception]) -> float:
        """How long the next socket operation may take, or `expired` when nothing is left."""
        left = self.left()
        if left <= 0:
            raise expired(f"the {self.limit}s limit for one model call was reached")
        left = max(left, _SHORTEST_READ)
        return left if timeout is None else min(timeout, left)

    def _bind(self, stream) -> None:
        """Make every read and write of this network stream answer to the deadline.

        httpcore takes a timeout once per phase (request, response headers, body) and hands
        the same number to each socket operation in it. Wrapping the stream is what makes the
        number fresh for each one. The errors raised are httpx's own timeouts, so a caller
        sees what it would have seen from a provider that sent nothing at all.
        """
        inner_read, inner_write = stream.read, stream.write

        def read(max_bytes, timeout=None):
            return inner_read(max_bytes, self._wait(timeout, httpx.ReadTimeout))

        def write(buffer, timeout=None):
            for start in range(0, len(buffer), _WRITE_PIECE):
                inner_write(buffer[start:start + _WRITE_PIECE],
                            self._wait(timeout, httpx.WriteTimeout))

        try:
            stream.read, stream.write = read, write
        except AttributeError:  # a stream that takes no attributes keeps httpx's timeouts
            pass


class _OnConnection(httpx.Auth):
    """Adds a deadline's trace to the request. Not authentication: see `on_connection`."""

    def __init__(self, deadline: StreamDeadline) -> None:
        self._deadline = deadline

    def auth_flow(self, request):
        request.extensions["trace"] = self._deadline._trace
        # Passing any `auth` turns off what httpx does with none: basic auth from a
        # `user:password@` in the URL. Keep it, for an endpoint behind a reverse proxy.
        user, password = request.url.username, request.url.password
        if user or password:
            yield from httpx.BasicAuth(user, password).auth_flow(request)
        else:
            yield request


def call_deadline(*, provider: str, model: str,
                  clock: Callable[[], float] | None = None,
                  timeout: float | None = None) -> StreamDeadline:
    """One call's `StreamDeadline`, capped by any request budget in force (GRPH-3792).

    `timeout`, when given, is the call's own limit in place of `llm_timeout_seconds`.
    """
    cap = model_call_limit(provider=provider, model=model, timeout=timeout)
    deadline = StreamDeadline(cap.seconds, clock=_now if clock is None else clock)
    deadline.request_limited = cap.request_limited
    return deadline


def deadline_exceeded(where: str, model: str,
                      deadline: StreamDeadline | None = None) -> Exception:
    """The error a streamed call ends with at its deadline. A partial answer is never ok."""
    if deadline is not None and deadline.request_limited:
        return request_exhausted(provider=where, model=model)
    return _tagged(errors.Unavailable(
        f"{where} exceeded the {settings.llm_timeout_seconds}s total "
        f"deadline for model {model!r}",
        hint="the model is generating too slowly (reasoning on?); this one IS worth "
             "retrying, or raise LLM_TIMEOUT_SECONDS",
    ), status=None, retryable=True)


def deadline_lines(r, deadline: StreamDeadline, *, where: str, model: str):
    """The response's lines, ending at the deadline whatever the stream does (GRPH-3791).

    Two ways a stream that has started outlives its limit, and both end in
    `deadline_exceeded`, because an answer cut off part-way is not a timeout to retry blind:

    - it keeps sending. Each line is checked against the clock as it arrives.
    - it goes quiet. The socket's reads wait only for what is left (`StreamDeadline._bind`),
      so the stalled one times out AT the deadline, and that timeout is reported as it.

    A test double has no socket. One that models a stalled read asks `deadline.read`.
    """
    try:
        for line in r.iter_lines():
            if deadline.left() < 0:
                raise deadline_exceeded(where, model, deadline)
            yield line
    except httpx.ReadTimeout as e:
        # Reads are given what is left, so a read that timed out with nothing left IS the
        # deadline. One that timed out earlier is the provider's silence and stays itself.
        if deadline.left() <= _SHORTEST_READ:
            raise deadline_exceeded(where, model, deadline) from e
        raise


@contextmanager
def provider_errors(provider: str, *, model: str = "", endpoint: str = ""):
    """Turn a provider transport failure into an ACTIONABLE domain error.

    Without this every provider problem reached the agent as
    `internal error executing 'grill_prd'` with the hint "safe to retry once" —
    which is worse than useless for a misconfiguration: retrying a refused
    connection never helps, and the hint sends the agent off to file a bug instead
    of checking Settings. That message cost two separate debugging sessions (a
    wrong model name, then a wrong base URL on a different project) before anyone
    saw the actual cause, which was one layer down the whole time.

    `Unavailable` is the right class: the call was well formed and permitted, this
    instance just is not configured to serve it, and nothing the caller does
    differently will change that.
    """
    where = f"{provider}" + (f" ({endpoint})" if endpoint else "")
    try:
        yield
    except httpx.HTTPStatusError as e:
        status = e.response.status_code
        # A streaming response (ollama's `httpx.stream`) has not read its body when
        # `raise_for_status()` raises, so `.text` would raise ResponseNotRead BEFORE the
        # verdict is attached — and an untagged error reads as terminal, so a 429 never
        # failed over (GRPH-3341). Read while the stream is still open; the `httpx.stream`
        # context closes it before we get here, and a closed stream has no snippet to give.
        # The snippet is best-effort: no failure to read a body may cost the tag.
        try:
            e.response.read()
            raw_body = e.response.text or ""
            body = raw_body[:200]
        except (httpx.StreamError, httpx.TransportError):
            raw_body = ""
            body = ""
        # `status` is carried on the exception, not only formatted into the message.
        # PRD-25 S3 has to decide whether to fail over, and parsing "returned HTTP 429" back
        # out of prose would be a second, weaker copy of a fact we already have.
        if status == 404 and model and model in body:
            raise _tagged(errors.Unavailable(
                f"{where} has no model {model!r}",
                hint=f"pull it on the provider (`ollama pull {model}`) or correct the "
                     "model name in Settings -> AI providers; retrying will not help",
            ), status=404, retryable=False) from e
        # Use the credential on this request, including custom OpenAI-compatible keys.
        # Redact before clipping so a key crossing the snippet boundary can't leak.
        scheme, _, token = e.request.headers.get("Authorization", "").partition(" ")
        api_key = token.strip() if scheme.lower() == "bearer" else ""
        shown = redact_provider_detail(raw_body, api_key=api_key)[:200]
        raise _tagged(errors.Unavailable(
            f"{where} returned HTTP {status}" + (f": {shown}" if shown else ""),
            hint="check the provider's credentials and model configuration in "
                 "Settings -> AI providers",
        ), status=status) from e
    except httpx.TimeoutException as e:
        raise _tagged(errors.Unavailable(
            f"{where} timed out",
            hint="the model may be cold or the endpoint overloaded; this one IS worth "
                 "retrying, or raise LLM_TIMEOUT_SECONDS",
        ), status=None, retryable=True) from e
    except httpx.HTTPError as e:
        raise _tagged(errors.Unavailable(
            f"cannot reach {where}: {type(e).__name__}",
            hint="correct the provider base URL in Settings -> AI providers. Note that "
                 "`localhost` resolves to the API CONTAINER, not the host — use the "
                 "host's name or address; retrying will not help",
        ), status=None, retryable=True) from e


class EmptyAnswer(errors.Unavailable):
    """The provider returned a well-formed response with NOTHING in it.

    Its own class so the span table can tell it from a transport failure: ``error_class``
    is the type name, and "the model answered nothing" is a different operational fact from
    "the model was unreachable". Observed live on 2026-09-03: the xAI fallback streamed for
    ~120s, the stream ended with no content delta and no ``[DONE]``, and the empty string
    became a grill result recorded ``ok=true`` with zero output tokens — a blank grill,
    reported as a success. An absence must not read as a clean result.

    Retryable, because a second credential answering is exactly the failover's job here,
    and because the observed cause (a stream severed upstream) is about the provider's
    moment, not the credential.
    """


def require_answer(text: str, provider: str, *, model: str = "", endpoint: str = "",
                   detail: str = "") -> str:
    """Return ``text`` stripped, or raise ``EmptyAnswer`` if there is nothing in it.

    Every ``chat()`` passes its assembled answer through here, so the rule lives in one place
    and a caller holding a ``str`` can trust it is non-empty.
    """
    out = (text or "").strip()
    if out:
        return out
    where = f"{provider}" + (f" ({endpoint})" if endpoint else "")
    raise _tagged(EmptyAnswer(
        f"{where} returned an empty answer" + (f" for model {model!r}" if model else "")
        + (f": {detail}" if detail else ""),
        hint="the provider produced no text; this is worth retrying, and if it keeps "
             "happening check the model in Settings -> AI providers",
    ), status=None, retryable=True)


def clamp_embed_input(text: str) -> str:
    """The head of `text`, bounded to `settings.embed_max_chars`.

    A vector of the first N characters is a worse vector than one of the whole text, and a far
    better one than the 500 the model returns for the whole text. Item descriptions are the
    input that overflows — decomposed items carry their PRD's framing after the section — and
    their opening (title, summary, the section itself) is the part that names what they touch.
    Applied in every embedder, the stub included, so a test that embeds a long text sees the
    same input the real providers would send.
    """
    from app.config import settings

    limit = max(1, int(settings.embed_max_chars))
    text = text or ""
    return text if len(text) <= limit else text[:limit]


@runtime_checkable
class Embedder(Protocol):
    dim: int

    def embed(self, text: str) -> list[float]: ...


@runtime_checkable
class ChatModel(Protocol):
    # `temperature=0` asks for a deterministic answer. Judging is not writing: a
    # classifier that returns a different verdict for identical input makes approval
    # depend on WHEN it ran. Providers that cannot honour it ignore it.
    def chat(self, *, system: str, context: str, question: str,
             temperature: float | None = None, timeout: float | None = None) -> str: ...


@runtime_checkable
class Extractor(Protocol):
    def extract(self, *, title: str, description: str) -> list[str]:
        """Return zero or more memory-shard texts distilled from a completed item."""
        ...


def cosine_similarity(a: list[float], b: list[float]) -> float:
    # math.sumprod runs the multiply-add loop in C; the generator form it replaced took
    # 33s of a 45s memory-queue load on 1024-dim vectors (GRPH-1227).
    dot = math.sumprod(a, b)
    na = math.sqrt(math.sumprod(a, a))
    nb = math.sqrt(math.sumprod(b, b))
    if na == 0 or nb == 0:
        return 0.0
    return dot / (na * nb)
