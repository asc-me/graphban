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

import logging
from dataclasses import dataclass, field
from typing import Callable, Generic, TypeVar

from app.providers.base import ChatModel, Extractor

logger = logging.getLogger("graphban.failover")

#: The adapter type a chain walks — a ChatModel or an Extractor. The walk itself is
#: identical for both; only the method it invokes differs (GRPH-3337).
M = TypeVar("M")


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
                if terminal or last:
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
