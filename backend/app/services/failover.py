"""Failing over along a credential chain, and saying which one answered (PRD-25 S3, D-h).

The chain is the chosen model, then the deployment default, then the marked fallback
(GRPH-3326): a model that stops answering must not skip the default the operator designated.

**Failover is about the response in hand, never about a provider's future.** There is no attempt
to tell "permanently broken" from "temporarily throttled" — that is a judgement nobody can make
from one HTTP status, and pretending to make it is how a design acquires a state machine it
cannot keep accurate.

**Unknown statuses are TERMINAL** (`providers.base.RETRYABLE_STATUSES`). Failing over on an
unclassified error is how one bug becomes a doubled bill on every call, and the two
misclassifications are not symmetric: calling something terminal that was retryable surfaces
immediately as an error a human reads, while the reverse hides inside a response that looks fine.

**Which credential answered is part of the answer.** A response that quietly came from the
fallback is a cost and a quality change nobody consented to — a different model, possibly a
different vendor, with no trace in the thing the user is reading. `answered_by` and `failed_over`
are set on every call so the caller can report it.
"""
# area: fleet
from __future__ import annotations

import contextlib
import contextvars
import logging
import time
from dataclasses import dataclass, field
from typing import Callable, Generic, TypeVar

from app.config import settings
from app.providers.base import ChatModel, Extractor

logger = logging.getLogger("graphban.failover")

#: The adapter type a chain walks — a ChatModel or an Extractor. The walk itself is
#: identical for both; only the method it invokes differs (GRPH-3337).
M = TypeVar("M")


#: How many full-length waits for a model one call may spend: the first, and one more go.
#: `prds.CHAT_ATTEMPTS` and the proxy's `LLM_ATTEMPTS` (`web/docker-entrypoint.sh`) are the
#: same number, and a test holds the three equal: the proxy's wait is sized for it.
MODEL_WAITS = 2

#: How long after the last moment a budget allows a call to start one may still begin. A
#: call that times out at the AI limit ends a little after it (a 5s connect, then the read),
#: and it must still get the one retry it is owed (GRPH-3791).
BUDGET_GRACE_SECONDS = 10.0

#: The longest a provider call waits to connect. Every adapter passes `connect=5.0`.
CONNECT_SECONDS = 5.0

#: The last moment a model call may START under the budget in force. None: no budget.
_last_start: contextvars.ContextVar[float | None] = contextvars.ContextVar(
    "ai_call_last_start", default=None)


def _now() -> float:
    return time.monotonic()


def budget_seconds(waits: int = MODEL_WAITS, limit: float | None = None) -> float:
    """The longest a request under `call_budget(waits)` waits for models that send nothing.

    The last call starts no later than `(waits - 1) * limit + BUDGET_GRACE_SECONDS`, and then
    waits to connect and for one read. The web proxy's wait is derived from the same numbers
    (`web/docker-entrypoint.sh`), and a test holds the two together.
    """
    limit = float(settings.llm_timeout_seconds if limit is None else limit)
    return (waits - 1) * limit + BUDGET_GRACE_SECONDS + CONNECT_SECONDS + limit


@contextlib.contextmanager
def call_budget(waits: int = MODEL_WAITS):
    """One wall-clock budget for every model call made inside it (GRPH-3791).

    A retry and a credential chain each multiply the wait: two attempts down a chain of
    three is six waits, and the proxy in front had answered 504 long before the last one
    ended. Inside this block a new call starts only while `waits` full-length waits still
    fit, so the caller gets the API's own error inside `budget_seconds(waits)`.

    It gates the START of a call and interrupts nothing. A call already running ends on
    its own timeout. A budget opened inside another changes nothing: the outer one governs.
    """
    if _last_start.get() is not None:
        yield
        return
    token = _last_start.set(
        _now() + (waits - 1) * float(settings.llm_timeout_seconds) + BUDGET_GRACE_SECONDS)
    try:
        yield
    finally:
        _last_start.reset(token)


def room_for_another_call() -> bool:
    """Whether the budget in force still lets a model call start. True when there is none."""
    last_start = _last_start.get()
    return last_start is None or _now() <= last_start


def is_retryable(exc: BaseException) -> bool:
    """Whether a DIFFERENT credential is worth trying for this failure.

    Reads the verdict `providers.base` attached at the raise site rather than parsing a
    message. An error carrying no verdict at all is terminal — an unclassified failure is
    exactly the case the default exists for.
    """
    return bool(getattr(exc, "retryable", False))


class BothFailed(Exception):
    """Every credential in the chain failed.

    **The first credential's failure leads and each later one sits under its own key.** The
    operator configured the first credential; that is the failure they must act on, and it
    belongs in the ordinary message field every existing log and alert path already reads.

    They are NOT concatenated. A single string is what a downstream logger would flatten them
    into, and then nobody can tell which credential produced which half — the shape is the
    guarantee, not the wording. `also_failed` carries one `{credential_id, message}` entry
    per later credential, in the order they were tried (GRPH-3326).
    """

    #: Every failure is terminal once the chain stops; a later terminal failure does not
    #: become retryable just because an earlier rung was.
    retryable = False

    def __init__(self, primary: BaseException, primary_id: str,
                 others: list[tuple[str, BaseException]], *,
                 primary_provider: str = "",
                 other_providers: list[str] | None = None) -> None:
        self.primary = primary
        self.primary_id = primary_id
        self.primary_provider = primary_provider or primary_id
        self.others = list(others)
        self.other_providers = (
            list(other_providers) if other_providers is not None
            else [cid for cid, _ in self.others]
        )
        #: The last credential tried, kept under the two-credential names callers read.
        self.fallback_id, self.fallback = self.others[-1]
        super().__init__(str(primary))

    def failures_in_order(self) -> list[tuple[str, BaseException]]:
        """The provider name and failure for every rung tried, in the order tried."""
        entries = [(self.primary_provider or self.primary_id, self.primary)]
        for index, (cid, exc) in enumerate(self.others):
            name = (self.other_providers[index]
                    if index < len(self.other_providers) else "")
            entries.append((name or cid, exc))
        return entries

    @property
    def code(self) -> str:
        return "provider_failed"

    def as_error(self) -> dict:
        return {
            "code": "provider_failed",
            "message": str(self.primary),
            "credential_id": self.primary_id,
            "also_failed": [
                {"credential_id": cid, "message": str(exc)}
                for cid, exc in self.others
            ],
        }


@dataclass
class _CredentialChain(Generic[M]):
    """The shared chain walk behind `FailoverChat` and `FailoverExtractor` (GRPH-3337).

    The order is the owner's rule: the chosen model, then the deployment default, then the
    marked fallback. A credential that appears twice in the chain is called once. The walk
    is a property of the CALL, not of the resolution: resolution has already finished by the
    time a 429 exists. Only the method invoked on each rung differs between capabilities, so
    the retry/terminal/aggregate logic lives here once rather than being copied per capability.
    """

    primary: M
    primary_id: str
    fallback: M | None = None
    fallback_id: str = ""
    #: The scope default, tried between the primary and the fallback.
    default: M | None = None
    default_id: str = ""
    #: Human-facing provider names for each rung; the credential id is the fallback name.
    primary_provider: str = ""
    default_provider: str = ""
    fallback_provider: str = ""
    #: The credential that produced the last answer. Empty until a call has been made.
    answered_by: str = ""
    #: Whether the last answer came from a credential other than the primary.
    failed_over: bool = False
    #: Every failure seen, for a caller that wants to report a degraded-but-working state.
    failures: list = field(default_factory=list)

    def _chain(self) -> list[tuple[str, str, M]]:
        chain = [(self.primary_id,
                  self.primary_provider or self.primary_id, self.primary)]
        seen = {self.primary_id}
        for cid, name, model in (
            (self.default_id,
             self.default_provider or self.default_id, self.default),
            (self.fallback_id,
             self.fallback_provider or self.fallback_id, self.fallback),
        ):
            if model is not None and cid not in seen:
                chain.append((cid, name or cid, model))
                seen.add(cid)
        return chain

    def _run(self, call: Callable[[M], object]):
        # A chain called on its own has a budget too (GRPH-3791): three credentials that
        # send nothing were three full waits, and the proxy in front holds for two.
        with call_budget():
            return self._walk(call)

    def _walk(self, call: Callable[[M], object]):
        self.failed_over = False
        chain = self._chain()
        failed: list[tuple[str, str, BaseException]] = []
        for position, (cid, provider, model) in enumerate(chain):
            try:
                answer = call(model)
            except Exception as exc:  # noqa: BLE001 — classified immediately below
                self.failures.append((cid, exc))
                failed.append((cid, provider, exc))
                terminal = not is_retryable(exc)
                last = position == len(chain) - 1
                # The caller's budget is spent: the next credential is not asked, and the
                # failures in hand are reported now rather than after the proxy gave up.
                out_of_time = not terminal and not last and not room_for_another_call()
                if out_of_time:
                    logger.warning(
                        "credential %s failed retryably (%s); %s is not tried: the request's "
                        "time for model calls is used up", cid, exc, chain[position + 1][0])
                if terminal or last or out_of_time:
                    self.answered_by = ""
                    if len(failed) == 1:
                        raise
                    raise BothFailed(
                        failed[0][2], failed[0][0],
                        [(c, e) for c, _, e in failed[1:]],
                        primary_provider=failed[0][1],
                        other_providers=[p for _, p, _ in failed[1:]],
                    ) from exc
                logger.warning(
                    "credential %s failed retryably (%s); trying %s",
                    cid, exc, chain[position + 1][0],
                )
                continue
            self.answered_by = cid
            self.failed_over = position > 0
            return answer


@dataclass
class FailoverChat(_CredentialChain[ChatModel]):
    """A `ChatModel` that walks a chain when a credential fails retryably (GRPH-3326).

    Wrapping the model rather than the resolution is deliberate: failover is a property of the
    CALL, and resolution has already finished by the time a 429 exists. It also means every
    existing call site gets failover without knowing about it.
    """

    def chat(self, *, system: str, context: str, question: str,
             temperature: float | None = None, timeout: float | None = None) -> str:
        kwargs = {"system": system, "context": context, "question": question}
        if temperature is not None:
            kwargs["temperature"] = temperature
        if timeout is not None:
            kwargs["timeout"] = timeout
        return self._run(lambda model: model.chat(**kwargs))


@dataclass
class FailoverExtractor(_CredentialChain[Extractor]):
    """An `Extractor` that walks the same chain (GRPH-3337).

    Lesson extraction resolves exactly like chat, so it must fail over exactly like chat:
    a project model that stops answering hands the distil to the deployment default, then to
    the marked fallback. Without this, a credential still marked valid but timing out made
    chat move on while extraction failed outright.
    """

    def extract(self, *, title: str, description: str) -> list[str]:
        return self._run(lambda model: model.extract(title=title, description=description))
