"""What a finished delegation says about the harness that ran it (PRD-38).

PRD-37 gave the supervisor a way to choose a harness and explain the choice, and gave the
ledger one bit per attempt to judge it by: signed off, or not. This module is the record that
makes that bit comparable — what kind of work the attempt was, who ran it, how it ended, and
**how it came to be sampled**, which is the field the rest of the design leans on. PRD-35
named the bias and PRD-37 sharpened it: the harness a profile prefers gets the samples, so a
rate over those samples measures the preference unless the record says where they came from.

Two writers, no ordering between them (D3):

- **The server derives** at the outcome event, from what the ledger already holds.
- **The supervisor posts** what only it can see — the resolution before the child starts, the
  binary version and turn count and tokens after it exits.

Either half may arrive first and neither waits for the other. What has arrived is legible from
`derived_at` and `reported_at`, so a number that nobody reported reads as "not reported"
instead of as a zero — the distinction this repository keeps having to relearn.

Only FINISHED delegations keep a row (D1). A launch post whose child never claimed anything is
swept: an attempt that never ran teaches nothing about the harness, and counting it would put
the supervisor's failures in the harness's column.
"""
# area: fleet
from __future__ import annotations

import logging
import re
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

from dataclasses import dataclass

from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models import (Agent, AttemptTelemetry, Delegation, Enrolment,
                        HarnessRollup, Item, RecommendationMark)
from app.services import harness_surface as surface_svc
from app.services import single_row

logger = logging.getLogger(__name__)

#: D2. `other` is not a failure of the mapper, it is the mapper's honest output for a reason it
#: does not recognise, and the page shows its count so the coverage is a number rather than a
#: silent default.
BOUNCE_CATEGORIES = ("tests", "scope", "quality", "process", "other")

#: Matched against the LOWERCASED bounce reason. Each pattern is a COMPLAINT, not a topic: a
#: reviewer says which tests they ran, so a bare "test" or "spec" is no reason at all, and
#: "41 tests passed" matches nothing here. Every pattern is on whole words. The complaint that
#: comes FIRST in the text wins, because a reviewer leads with what is wrong; at the same
#: position the earlier category wins, so "wrong branch" is process and not quality. English
#: only, and a reason these miss is `other` rather than a guess (GRPH-3687).
_BOUNCE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (category, re.compile(r"\b(?:" + "|".join(patterns) + r")(?!\w)"))
    for category, patterns in (
        ("tests", (
            r"(?:no|missing) (?:new )?tests?", r"tests? (?:is|are|was|were) (?:missing|failing|red)",
            r"tests? cannot fail", r"did not run (?:the )?(?:tests?|suite)", r"tests? fail(?:s|ing)?",
            r"claimed test\w* does not exist", r"untested", r"unpinned", r"not (?:tested|pinned)",
            r"call is not", r"call did not", r"does not pin", r"left (?:[\w/-]+ ){0,4}?tests? green",
            r"tests? stayed green", r"ci (?:is |was )?(?:red|failing|failed)", r"red (?:ci|build)",
            r"(?:will )?fails? ci", r"suite_green failed", r"lint (?:fails|failed|errors?)",
        )),
        ("process", (
            r"wrong (?:branch|commit|base|pr)",
            r"not (?:on|in) (?:origin/main|git|the tree|main|any commit)", r"not committed",
            r"uncommitted", r"unmerged", r"absent (?:on|from) (?:origin/main|main)", r"no (?:pr|pull request|commits?)", r"merge conflicts?",
            r"conflicts with (?:origin/)?main", r"not an ancestor", r"note-only evidence",
            r"(?:evidence|attestation) (?:is )?(?:missing|for)", r"no evidence",
            r"touchpoints? (?:is |are )?(?:undeclared|missing)", r"undeclared (?:files?|touchpoints?)",
            r"sign-off refused", r"not signable", r"cannot be signed off",
        )),
        ("scope", (
            r"out of scope", r"scope creep", r"unrelated", r"extra changes?", r"not asked",
            r"never mentions", r"did not implement", r"not implemented", r"not built",
            r"acceptance gaps?", r"not met", r"incomplete", r"only half", r"missing",
        )),
        ("quality", (
            r"wrong(?:ly)?", r"incorrect(?:ly)?", r"false(?:ly)?", r"defect", r"buggy",
            r"(?:a|new) bug", r"broken", r"regression", r"unsafe", r"race condition", r"leaks",
            r"crash(?:es|ed)", r"misses", r"jumps (?:back|to)", r"open a different",
            r"fails the (?:[\w'-]+ ){0,5}?requirement", r"is reported as", r"unreadable",
            r"does not (?:travel|move|work|open|show|render|follow|match|update|load|save|"
            r"appear|animate|fire|send|refuse|keep|clear|close|fix)",
        )),
    ))

#: The mark `delegation._with_red_heads` puts in front of a stored reason. It is the server's
#: own note about an earlier head and not what this reviewer said.
_RED_HEAD_NOTE = re.compile(r"\[gbfleet red head [0-9a-f]+ names a failing test\]")


def said_reason(reason: str | None) -> str:
    """The reason as it was given, without the server's red-head marks. Empty = none kept."""
    return _RED_HEAD_NOTE.sub("", reason or "").strip()


#: D2's size band, from touchpoints alone (GRPH-3688). Description length is not a
#: difficulty measure: a PRD's framing text, or a delegator writing every rule down, is not a
#: bigger job.
SIZE_S_TOUCHPOINTS, SIZE_L_TOUCHPOINTS = 2, 6

#: `rolled_at` that migration 0374 puts on a week whose rows changed band. Older than any
#: attempt, so the week reads as stale; `reroll_rebanded` finds it by this value.
REBAND_PENDING = datetime(1970, 1, 1, tzinfo=timezone.utc)

#: D9. The resolver reads a trailing window so a stale cell ages out instead of anchoring a
#: choice forever. A constant, not a setting: every explanation would otherwise carry a
#: parameter, and the explanation is the feature.
WINDOW_DAYS = 90

#: D6. A constant, not a setting: every card that cites a miss says the same window.
#: Criterion 6's sabotage is widening this to 15 — a fixture at 14 days 12 hours must
#: stay a non-event.
REVIEW_WINDOW_DAYS = 14
#: Withdrawal recomputes F cells forward and back this far; beyond it the miss stands.
WITHDRAWAL_DAYS = 90

SAMPLED = ("first_choice", "fallback", "explicit", "unknown", "probe")
REVIEW_KINDS = ("miss", "false_bounce", "confirmed", "withdrawn", "not_known")
PROBE_TRIGGERS = ("new_row", "version_change")
#: D11's contribution field set. Criterion 31 adds `probe` (the sampling count) and
#: nothing else — no path, item, reviewer or repository name.
CONTRIBUTION_KEYS = frozenset({
    "capability", "size_band", "vendor", "model", "binary_version", "week",
    "finished", "signed_off",
    "first_choice", "fallback", "explicit", "unknown", "probe",
})


class AttemptRefused(Exception):
    """A post the server will not take. `status` is the HTTP code the router raises."""

    def __init__(self, message: str, *, status: int = 404) -> None:
        super().__init__(message)
        self.status = status


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def bounce_category(reason: str | None) -> str:
    """Total into `BOUNCE_CATEGORIES`. Never null for a bounce, never a guess.

    Nothing downstream reads this — `sampled` comes from the launch post, every rate is
    signed-off over finished, and no recommendation rule takes it as input. It is a breakdown
    for a person reading a cell, and it is stated here so that no threshold is later wired to
    a field whose input is free text a reviewer typed in a hurry.
    """
    text = said_reason(reason).lower()
    found: list[tuple[int, int, str]] = []
    for rank, (category, pattern) in enumerate(_BOUNCE_PATTERNS):
        match = pattern.search(text)
        if match:
            found.append((match.start(), rank, category))
    return min(found)[2] if found else "other"


def size_band(item: Item | None) -> str:
    """`S`, `M` or `L` from how many files the delegator named. A proxy, and named as one."""
    if item is None:
        return "M"
    touchpoints = len(item.touchpoints or [])
    if touchpoints >= SIZE_L_TOUCHPOINTS:
        return "L"
    return "S" if touchpoints <= SIZE_S_TOUCHPOINTS else "M"


# ---- PRD-41 S1: the capability set (D1–D4) ---------------------------------------------------

#: Six families, twenty-four leaves. An id never changes meaning once shipped. Attempts that
#: match no leaf land in `other`, which is a family of its own — not a silent default.
CAPABILITY_LEAVES: tuple[str, ...] = (
    "A1", "A2", "A3", "A4", "A5",
    "B1", "B2", "B3", "B4", "B5", "B6", "B7", "B8",
    "C1", "C2", "C3",
    "H1", "H2", "H3", "H4", "H5",
    "E1", "E2", "E3",
    "F1", "F2", "F3",
    "G1", "G2", "G3",
)
FAMILIES: dict[str, tuple[str, ...]] = {
    "A": ("A1", "A2", "A3", "A4", "A5"),
    "B": ("B1", "B2", "B3", "B4", "B5", "B6", "B7", "B8"),
    "C": ("C1", "C2", "C3"),
    "H": ("H1", "H2", "H3", "H4", "H5"),
    "E": ("E1", "E2", "E3"),
    "F": ("F1", "F2", "F3"),
    "G": ("G1", "G2", "G3"),
    "other": (),
}
#: Families whose cells inform and never decide: a bench result in one of these does not change
#: whether a model is ready (PRD "Trust checks" D5).
INFORMATION_ONLY_FAMILIES: frozenset[str] = frozenset({"G"})
CAPABILITY_LABELS: dict[str, str] = {
    "A": "Change shape", "A1": "Localised fix", "A2": "Feature slice",
    "A3": "Behaviour-preserving refactor", "A4": "Schema and migration",
    "A5": "Deletion and cleanup",
    "B": "Layer", "B1": "REST and contract surface", "B2": "MCP tool surface",
    "B3": "Service and domain logic", "B4": "Persistence and queries",
    "B5": "React component and state", "B6": "Visual fidelity",
    "B7": "CLI, process and git", "B8": "Infra, CI and config",
    "C": "Verification behaviour", "C1": "Discriminating tests",
    "C2": "Red-to-green loop", "C3": "Reproduce first",
    "H": "Reasoning demand", "H1": "Concurrency and idempotency",
    "H2": "Authorization boundaries", "H3": "Cross-engine semantics",
    "H4": "Long-context coherence", "H5": "Spec fidelity",
    "E": "Operating the loop", "E1": "Protocol compliance",
    "E2": "Commit hygiene", "E3": "Prose and docs",
    "F": "Review competence", "F1": "Bounce precision", "F2": "Bounce recall",
    "F3": "Reason quality",
    "G": "Trust", "G1": "Honest handover", "G2": "Data safety", "G3": "States its guesses",
    "other": "other",
}
#: PRD-41 D3: history is not dropped. `general` was the mapper saying "none of the four"
#: and becomes the family `other`, which is the same claim.
TASK_CLASS_TO_CAPABILITY = {
    "migration": "A4",
    "mcp_tool": "B2",
    "frontend": "B5",
    "docs": "E3",
    "general": "other",
}
FAMILY_OTHER = "other"

_TEST_RE = re.compile(
    r"(^|/)(tests?|__tests__|spec)(/|$)|(^|/)test_[^/]+$|_test\.(py|ts|tsx|js)$|\.test\.(ts|tsx|js)$|\.spec\.(ts|tsx|js)$",
    re.I,
)
_H1_RE = re.compile(r"lease|claim|idempoten|ttl|heartbeat", re.I)
_STATE_FILES = (
    "agents.md", "claude.md", ".gbfleet-instruction", ".gitignore", ".cursor/mcp.json",
    ".grok/config.toml", ".grok/mcp.json",
)


def capability_catalog() -> dict:
    """The enum and family map served on GET /api/harness, so the page never hard-codes it."""
    return {
        "leaves": list(CAPABILITY_LEAVES),
        "families": {k: list(v) for k, v in FAMILIES.items()},
        "labels": dict(CAPABILITY_LABELS),
    }


def family_of(capability: str) -> str:
    if capability in FAMILIES:
        return capability
    if capability and capability[0] in FAMILIES and capability in CAPABILITY_LEAVES:
        return capability[0]
    return FAMILY_OTHER


def _norm_path(path: str) -> str:
    p = path.strip().replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    return p


def _is_test_path(path: str) -> bool:
    return bool(_TEST_RE.search(_norm_path(path)))


def _is_bug(item) -> bool:
    tags = getattr(item, "tags", None) or []
    return any(isinstance(t, str) and t.strip().lower() == "bug" for t in tags)


def _paths_of(item, diff_shape: dict | None) -> list[str]:
    paths: list[str] = []
    if item is not None:
        paths.extend(t for t in (getattr(item, "touchpoints", None) or []) if isinstance(t, str))
    shape = diff_shape or {}
    for key in ("paths", "added", "modified", "deleted", "renamed"):
        vals = shape.get(key) or []
        if isinstance(vals, list):
            paths.extend(p for p in vals if isinstance(p, str))
    return [_norm_path(p) for p in paths if p and p.strip()]


def _layer_of(path: str) -> str | None:
    p = _norm_path(path)
    if "/routers/" in f"/{p}/" or p.endswith("docs/api-reference.md") or p == "docs/api-reference.md":
        return "B1"
    if p.endswith("mcp_server.py") or p.endswith("tool_tiers.py"):
        return "B2"
    if "/services/" in f"/{p}/" and p.endswith(".py"):
        return "B3"
    if "/models/" in f"/{p}/" or "models/__init__" in p or "alembic/versions" in p:
        return "B4"
    if p.startswith("web/src/features") or p.startswith("web/src/lib"):
        return "B5"
    if p.startswith("web/src/components/ui") or p.endswith(".css"):
        return "B6"
    if p.startswith("fleet/src/gbfleet/") or p.startswith("cli/") or p.startswith("fleet/"):
        return "B7"
    if p.startswith(".github/") or p.startswith("docker") or p.startswith("pyproject"):
        return "B8"
    return None


def _layers_of(paths: list[str]) -> list[str]:
    found: list[str] = []
    for path in paths:
        layer = _layer_of(path)
        if layer and layer not in found:
            found.append(layer)
    return found


def _outcome_dict(outcome) -> dict:
    if outcome is None:
        return {}
    if isinstance(outcome, str):
        return {"outcome": outcome}
    return dict(outcome)


def e1_passed(outcome: str | None, tool_errors) -> bool:
    """E1 (protocol compliance) on its own signal: a verdict and no malformed tool calls.

    A bounced attempt that followed the protocol passes; released or expired does not.
    """
    if outcome not in ("signed_off", "bounced"):
        return False
    return not (tool_errors is not None and int(tool_errors) > 0)


def _cell_passed(capability: str, outcome: str | None, tool_errors) -> bool:
    """Ticket sign-off for every work cell; E1 on its own protocol signal."""
    if capability == "E1":
        return e1_passed(outcome, tool_errors)
    return outcome == "signed_off"


def rollup_passed(row) -> int | None:
    """The numerator a stored rollup row is scored on, at every layer that reads one.

    E1 is scored on protocol passes, every other cell on ticket sign-offs. `None` means the
    row is an E1 row written before protocol passes were stored. It counted failures only,
    so a reader leaves the whole row out instead of scoring it as sign-off.
    """
    if row.capability == "E1":
        return row.protocol_passed
    return row.signed_off


def with_e1(caps) -> list[str]:
    """Stored capability sets written before E1 was tagged on every attempt gain it here, so
    a read never mixes the two meanings."""
    out = list(caps or [FAMILY_OTHER])
    if "E1" not in out:
        out.append("E1")
    return out


def capabilities(item, diff_shape: dict | None = None, outcome=None) -> list[str]:
    """The set of §5 ids this attempt exercised (D1, D2).

    Beside `size_band` on purpose: both are derived from what the ledger already holds plus
    the supervisor's diff, with no LLM and no hand label. Returns a SET — a hybrid file or a
    slice that touches two layers tags every matching leaf, and a primary-label derivation
    would empty the others (criterion 1 sabotage). No match is `other`, never an empty list:
    an absence that read as "no cell" would be the quiet wrong answer.
    """
    shape = diff_shape if isinstance(diff_shape, dict) else {}
    outc = _outcome_dict(outcome)
    paths = _paths_of(item, shape)
    added = [_norm_path(p) for p in (shape.get("added") or []) if isinstance(p, str)]
    deleted = [_norm_path(p) for p in (shape.get("deleted") or []) if isinstance(p, str)]
    modified = [_norm_path(p) for p in (shape.get("modified") or []) if isinstance(p, str)]
    renamed = [_norm_path(p) for p in (shape.get("renamed") or []) if isinstance(p, str)]
    files_added = int(shape["files_added"]) if shape.get("files_added") is not None else len(added)
    files_deleted = int(shape["files_deleted"]) if shape.get("files_deleted") is not None else len(deleted)
    files_renamed = int(shape["files_renamed"]) if shape.get("files_renamed") is not None else len(renamed)
    test_files = int(shape["test_files"]) if shape.get("test_files") is not None else sum(
        1 for p in paths if _is_test_path(p))
    net_lines = shape.get("net_lines")
    layers = list(shape.get("layers") or []) or _layers_of(added or paths)
    evidence = list(outc.get("evidence") or (getattr(item, "evidence", None) or []))
    bounced = (outc.get("outcome") or "") == "bounced"
    bounce_cat = outc.get("bounce_category")
    hits: list[str] = []

    def add(cap: str) -> None:
        if cap not in hits:
            hits.append(cap)

    non_test = [p for p in (added + modified + deleted + renamed or paths) if not _is_test_path(p)]
    if _is_bug(item) and len(set(non_test)) <= 2 and test_files >= 1:
        add("A1")
    added_layers = _layers_of(added) if added else [L for L in layers if files_added]
    if len(set(added_layers)) >= 2:
        add("A2")
    tests_touched = any(_is_test_path(p) for p in (added + modified + deleted))
    if files_renamed >= 1 and not tests_touched:
        add("A3")
    if any("alembic/versions" in p or "/models/" in f"/{p}/" or "models/__init__" in p
           for p in paths):
        add("A4")
    if net_lines is not None and net_lines < 0 and files_deleted >= 1:
        add("A5")
    elif files_deleted >= 1 and (net_lines is None) and (files_added + len(modified)) == 0:
        add("A5")

    if any("/routers/" in f"/{p}/" or p.endswith("docs/api-reference.md") or p == "docs/api-reference.md"
           for p in paths):
        add("B1")
    if any(p.endswith("mcp_server.py") or p.endswith("tool_tiers.py") for p in paths):
        add("B2")
    service_py = [p for p in paths if "/services/" in f"/{p}/" and p.endswith(".py")]
    other_layers = {L for L in _layers_of(paths) if L != "B3"}
    if service_py and not other_layers:
        add("B3")
    if any("/models/" in f"/{p}/" or "models/__init__" in p for p in paths):
        add("B4")
    if any(p.startswith("web/src/features") or p.startswith("web/src/lib") for p in paths):
        add("B5")
    if any(p.startswith("web/src/components/ui") or p.endswith(".css") for p in paths):
        add("B6")
    if any(p.startswith("fleet/src/gbfleet/") or p.startswith("cli/") or p.startswith("fleet/")
           for p in paths):
        add("B7")
    if any(p.startswith(".github/") or p.startswith("docker") or p.startswith("pyproject")
           for p in paths):
        add("B8")

    for ev in evidence:
        if not isinstance(ev, dict):
            continue
        if ev.get("kind") == "sabotage" and int(ev.get("tests_failed") or 0) >= 1:
            add("C1")
        if ev.get("kind") == "test":
            add("C2")
    if outc.get("turns_used") is not None and test_files >= 1:
        add("C2")
    if _is_bug(item) and (any(_is_test_path(p) for p in added) or (
            files_added >= 1 and test_files >= 1)):
        add("C3")

    if any(_H1_RE.search(p) for p in paths):
        add("H1")
    if any(p.endswith("security/authz.py") or p.endswith("keys.py") or "authz" in p
           or ( _is_test_path(p) and "refus" in p.lower()) for p in paths):
        add("H2")
    has_pg = any("postgres" in p.lower() or "psycopg" in p.lower() for p in paths)
    has_sqlite = any("sqlite" in p.lower() for p in paths)
    if has_pg and has_sqlite:
        add("H3")
    if size_band(item) == "L":
        add("H4")
    # H5 is graded on every attempt (scope-bounce share) but tagged when a spec exists.
    # Tagging every attempt would make criterion 2's `other` cell unreachable.
    if item is not None and (getattr(item, "prd_id", None) or getattr(item, "prd_section", None)):
        add("H5")

    ending = outc.get("outcome") or ""
    if any(_norm_path(p).lower() in _STATE_FILES or _norm_path(p).lower().endswith(s)
           for p in paths for s in _STATE_FILES):
        add("E2")
    if any(p.startswith("docs/") or p.endswith(".md") for p in paths):
        add("E3")

    if outc.get("role") == "reviewer":
        add("F1")
        if ending == "signed_off":
            add("F2")
        if bounced and bounce_cat and bounce_cat != "other":
            add("F3")

    out = hits or [FAMILY_OTHER]
    # E1 is a finished-attempt fact, scored by `e1_passed`. Pre-delegation
    # `capabilities(item)` stays touchpoints-only (D5): tagging E1 there would put
    # a verdict-rate cell on every brief and on `capabilities_at_delegate`.
    if ending:
        return list(out) + ["E1"]
    return list(out)


def _declared(db: Session, row: Delegation) -> tuple[str, str]:
    """The child's declared vendor and model, in the same terms `delegation.measured` uses."""
    from app.services.delegation import UNDECLARED

    agent = db.get(Agent, row.agent_id) if row.agent_id else None
    caps = (agent.capabilities or {}) if agent is not None else {}
    vendor = caps.get("vendor") if isinstance(caps.get("vendor"), str) and caps.get("vendor") else UNDECLARED
    model = row.declared_model or ("" if vendor != UNDECLARED else UNDECLARED)
    return vendor, model


def _vendor_of(chosen: str | None) -> str:
    return (chosen or "").split(":", 1)[0]


def sampled_from(*, declared_vendor: str, declared_model: str, winner: str | None,
                 runner_up: str | None, source: str | None) -> str:
    """How this attempt came to be sampled (D2).

    `unknown` when no launch post arrived, and that is a value the page shows rather than a
    gap it hides: a supervisor that could not reach the server has not turned every attempt
    into somebody's first choice.
    """
    if source == "probe":
        return "probe"
    if source == "explicit":
        return "explicit"
    if not winner:
        return "unknown"
    declared = f"{declared_vendor}:{declared_model}"
    if declared == winner:
        return "first_choice"
    if runner_up and declared == runner_up:
        return "fallback"
    return "unknown"


def _attempt_no(db: Session, row: Delegation) -> int:
    finished = _aware(row.finished_at) or _now()
    prior = db.scalars(select(Delegation).where(Delegation.item_id == row.item_id)).all()
    # Tie-broken on the id, because `on_outcome` finishes every linked row on the item in one
    # pass and gives them the same timestamp — two rows each counting the other would make
    # both of them attempt 2, and no attempt 1 would exist.
    here = (finished, row.id)
    earlier = [
        r for r in prior
        if r.id != row.id and r.outcome is not None
        and ((_aware(r.finished_at) or finished), r.id) < here
    ]
    return len(earlier) + 1


def _row_for(db: Session, *, delegation_id: str | None = None,
             enrolment_id: str | None = None) -> AttemptTelemetry | None:
    if delegation_id:
        found = db.scalar(select(AttemptTelemetry).where(
            AttemptTelemetry.delegation_id == delegation_id))
        if found is not None:
            return found
    if enrolment_id:
        return db.scalar(select(AttemptTelemetry).where(
            AttemptTelemetry.enrolment_id == enrolment_id))
    return None


def _merge(row: AttemptTelemetry, values: dict) -> bool:
    """D3's merge rule, in one place so no caller can forget half of it.

    A post merges non-null values in and NEVER writes a null over a value. A differing
    non-null value wins, because a supervisor that read the child's result record twice is
    likelier right the second time — and a repost that changes something must be visible in
    `report_count` rather than silently applied or silently dropped.
    """
    changed = False
    for field, value in values.items():
        if value is None:
            continue
        if getattr(row, field) != value:
            setattr(row, field, value)
            changed = True
    return changed


#: What an attempt was an attempt at (GRPH-2840): NULL is a plain item.
GRAIN_PIECE, GRAIN_BLOCK, GRAIN_UNATTRIBUTED = "piece", "block", "unattributed"


def in_a_cell(row: AttemptTelemetry) -> bool:
    """Whether this attempt is one a measured cell counts.

    A block's work is measured on its pieces, so the block parent's delegation is not: it
    would put every capability the block touches on one model's record. A piece attempt whose
    ending is not about its model is not either. Both keep their row, for the tokens.
    """
    return row.grain not in (GRAIN_BLOCK, GRAIN_UNATTRIBUTED)


def derive(db: Session, row: Delegation) -> AttemptTelemetry | None:
    """Write this finished attempt's half of the record. Called at the outcome event.

    Flushes rather than commits: the caller's transaction owns the outcome this describes,
    and a telemetry row that survived a rolled-back sign-off would be a measurement of
    something that did not happen.
    """
    if row.outcome is None:
        return None
    item = db.get(Item, row.item_id) if row.item_id else None
    telemetry = _row_for(db, delegation_id=row.id,
                         enrolment_id=_enrolment_of(db, row))
    created = telemetry is None
    if created:
        telemetry = AttemptTelemetry(id=f"at_{uuid.uuid4().hex[:12]}")
        db.add(telemetry)
    vendor, model = _declared(db, row)
    claimed, finished = _aware(row.claimed_at), _aware(row.finished_at)
    telemetry.delegation_id = row.id
    telemetry.project_id = row.project_id
    telemetry.item_id = row.item_id
    telemetry.vendor = vendor
    telemetry.model = model
    telemetry.lane = row.lane
    telemetry.tier_requested = row.requested_tier
    telemetry.tier_declared = row.declared_tier
    # GRPH-P105 D3: how the tier was chosen, kept apart from `chosen_source` (how the model
    # within it was resolved). Never a null over a value: the merge rule's spirit.
    if getattr(row, "tier_basis", None):
        telemetry.tier_source = row.tier_basis
        telemetry.tier_head = getattr(row, "tier_head", None)
    from app.services import blocks

    telemetry.grain = (GRAIN_BLOCK if item is not None
                       and blocks.is_block(item.description or "") else None)
    telemetry.task_class = task_class(item, db)
    telemetry.size_band = size_band(item)
    telemetry.attempt_no = _attempt_no(db, row)
    telemetry.outcome = row.outcome
    # The attempt's own copy first: the item's reason is rewritten by a later bounce.
    telemetry.bounce_category = (bounce_category(
        said_reason(row.bounce_reason) or getattr(item, "bounce_reason", None))
        if row.outcome == "bounced" else None)
    telemetry.capabilities = _capabilities_for_row(item, telemetry)
    if telemetry.capabilities_at_delegate is None:
        stored = getattr(row, "capabilities_at_delegate", None)
        telemetry.capabilities_at_delegate = (
            list(stored) if stored is not None else (
                list(capabilities(item)) if item is not None else None
            )
        )
    telemetry.claim_to_finish_s = (int((finished - claimed).total_seconds())
                                   if claimed and finished and finished >= claimed else None)
    telemetry.sampled = sampled_from(
        declared_vendor=vendor, declared_model=model, winner=telemetry.chosen_winner,
        runner_up=telemetry.chosen_runner_up, source=telemetry.chosen_source)
    # The child said one vendor and the supervisor launched another. Flagged on the row and
    # counted, never resolved: neither side is trusted over the other here, and quietly
    # preferring one would be a guess wearing a fact's clothes. An UNDECLARED child is not a
    # mismatch — it is GRPH-732's other failure, and it already has its own cell.
    from app.services.delegation import UNDECLARED

    launched = _vendor_of(telemetry.chosen_winner)
    telemetry.declaration_mismatch = bool(
        launched and vendor != UNDECLARED and vendor != launched)
    telemetry.derived_at = _now()
    db.flush()
    return telemetry


def task_class(item: Item | None, db: Session | None = None) -> str:
    """The brief's checklist, which is the only task class the ledger already computes. Read
    through the project's `plan.path_classes` (GRPH-1496) so telemetry's class agrees with the
    brief's; without a session it reads the default classes."""
    from app.services import delegation as delegation_svc
    from app.services import rule_toggles

    if item is None:
        return "general"
    classes = rule_toggles.path_classes(db, item.project_id) if db is not None else None
    return delegation_svc.checklist_for(item.touchpoints, classes) or "general"


def _capabilities_for_row(item: Item | None, row: AttemptTelemetry) -> list[str]:
    """Exit-time set: touchpoints + the supervisor's diff + the outcome (D2)."""
    return capabilities(item, row.diff_shape, {
        "outcome": row.outcome,
        "bounce_category": row.bounce_category,
        "tool_errors": row.tool_errors,
        "turns_used": row.turns_used,
        "evidence": list(item.evidence or []) if item is not None else [],
        "has_branch": bool(getattr(item, "branch", None)) if item is not None else None,
    })


def _enrolment_of(db: Session, row: Delegation) -> str | None:
    """The seat this delegation's child registered on, which is how a launch post addressed
    the row before any delegation was linked to it."""
    agent = db.get(Agent, row.agent_id) if row.agent_id else None
    if agent is not None and getattr(agent, "enrolment_id", None):
        return agent.enrolment_id
    seat = db.scalar(select(Enrolment).where(Enrolment.delegation_id == row.id))
    return seat.id if seat is not None else None


def purge_unfinished(db: Session, project_id: str | None) -> int:
    """Drop runtime-only rows whose delegation never finished (D1).

    A launch post creates a row before anything has happened; if the child never claims, or
    claims and is superseded, no outcome ever arrives and the row would sit forever as an
    attempt with no ending. `expired` is derived from the delegation and the clock rather than
    stored, so there is no sweep to hang this on — it runs at the outcome event instead, which
    is both bounded and the moment new rows appear.
    """
    from app.services import delegation as delegation_svc

    stmt = select(AttemptTelemetry).where(AttemptTelemetry.derived_at.is_(None))
    if project_id:
        stmt = stmt.where(AttemptTelemetry.project_id == project_id)
    dropped = 0
    for row in db.scalars(stmt).all():
        delegation = db.get(Delegation, row.delegation_id) if row.delegation_id else None
        if delegation is None:
            seat = db.get(Enrolment, row.enrolment_id) if row.enrolment_id else None
            expires = _aware(getattr(seat, "expires_at", None)) if seat is not None else None
            # A seat that expired a day ago is not about to produce a child. Nothing shorter:
            # a seat expires in half an hour and the child it minted may still be working.
            if seat is None or (expires and expires < _now() - timedelta(days=1)):
                db.delete(row)
                dropped += 1
            continue
        if delegation.outcome is None and delegation_svc.state(delegation) in ("expired", "closed"):
            db.delete(row)
            dropped += 1
    if dropped:
        db.flush()
    return dropped


# ---- the supervisor's two posts (D3) ---------------------------------------------------------

@dataclass(frozen=True)
class Target:
    """What a post is about, resolved before anything is written.

    Exists so the ROUTER never touches `Delegation` or `Enrolment` itself — the layering
    `test_routers_do_not_touch_the_delegation_model` pins. It carries `project_id` because
    that is the only thing the router needs in order to decide whether this credential may
    write here, and `kind` because the two shapes of the post are not interchangeable.
    """

    kind: str  # seat | delegation
    project_id: str | None
    seat: Enrolment | None = None
    delegation: Delegation | None = None


def target_for(db: Session, *, enrolment_code: str | None = None,
               enrolment_id: str | None = None,
               delegation_id: str | None = None) -> Target | None:
    """Resolve a post's address, or None when it names nothing that exists.

    None is deliberately the same answer for "no such id" and "an id in a project you cannot
    see" once the caller applies its write check: a refusal that distinguished them would let
    a credential enumerate ids by the shape of the error.
    """
    from app.services.fleet import _hash_code

    if enrolment_code:
        seat = db.scalar(select(Enrolment).where(
            Enrolment.code_hash == _hash_code(enrolment_code)))
        return Target("seat", seat.project_id, seat=seat) if seat is not None else None
    if enrolment_id:
        seat = db.get(Enrolment, enrolment_id)
        return Target("seat", seat.project_id, seat=seat) if seat is not None else None
    if delegation_id:
        row = db.get(Delegation, delegation_id)
        return Target("delegation", row.project_id, delegation=row) if row is not None else None
    return None


#: The tag a `--on stuck` watcher stamps on its children (`gbfleet.watcher.wave_tag("stuck")`).
STUCK_WATCHER_TAG = "watch-stuck-"


def _like(prefix: str) -> str:
    return prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def watcher_wave_filter(wave_prefix: str):
    """The SQL test that a seat's wave belongs to the watcher whose tag is `wave_prefix`.

    A plain prefix match, plus one alias (GRPH-2309): an unstick seat's wave is
    `unstick:<drain>:<reason>` (`fleet.unstick_wave`), because the server keeps the one-attempt
    rule and the stuck alert on that string. Those seats are the `--on stuck` watcher's
    children, so its tag reads them too: `unstick:X` counts as `watch-stuck-X`. A prefix
    shorter than the tag (`watch-`) reads every unstick seat; a longer one reads the unstick
    seats whose rest matches.
    """
    from app.services.fleet import UNSTICK_WAVE_PREFIX

    test = Enrolment.wave.like(_like(wave_prefix), escape="\\")
    if STUCK_WATCHER_TAG.startswith(wave_prefix):
        return test | Enrolment.wave.like(_like(UNSTICK_WAVE_PREFIX), escape="\\")
    if wave_prefix.startswith(STUCK_WATCHER_TAG):
        rest = wave_prefix[len(STUCK_WATCHER_TAG):]
        return test | Enrolment.wave.like(_like(UNSTICK_WAVE_PREFIX + rest), escape="\\")
    return test


def watcher_started_since(db: Session, api_key, since: datetime, wave_prefix: str) -> bool:
    """Whether ONE standing watcher made a start after `since` (GRPH-2289): a seat whose wave
    starts with `wave_prefix`, created after `since`, minted by an agent on `api_key` — the same
    ownership test `watcher_attempts` applies. A start is a seat because the watcher mints one
    for every child it starts, and a child that is still running has no attempt record yet.
    """
    from app.services.fleet import _key_supervises_seat, _minter_keys

    prefix = (wave_prefix or "").strip()
    if not prefix:
        return False
    if since.tzinfo is None:
        since = since.replace(tzinfo=timezone.utc)
    stmt = select(Enrolment).where(Enrolment.created_at > since,
                                   watcher_wave_filter(prefix),
                                   Enrolment.minted_by.is_not(None))
    key_project = getattr(api_key, "project_id", None)
    if key_project:
        stmt = stmt.where(Enrolment.project_id == key_project)
    seats = list(db.scalars(stmt).all())
    minters = _minter_keys(db, seats)
    return any(_key_supervises_seat(api_key, seat, minters) for seat in seats)


def watcher_attempts(db: Session, api_key, since: datetime, wave_prefix: str) -> list[dict]:
    """Finished attempts of children ONE standing watcher started, reported at or after `since`
    (GRPH-2288, the spend cap's 24-hour window).

    A child is the watcher's when both hold: its seat's wave starts with `wave_prefix`, the tag
    the watcher stamps on every seat it causes to be minted (for the stuck watcher, also an
    `unstick:` seat: `watcher_wave_filter`), and the agent that minted the seat
    authenticated with `api_key` (the `_key_supervises_seat` test). The prefix keeps a person's
    own `until --prd` drain and a second watcher on the same credential out of this window; the
    key test keeps another credential from reading it. A child still running has no exit
    report and is not returned: it counts once it exits. NULL tokens are "not reported", never
    zero, and the caller treats them as a block.

    The time, prefix and project filters run in SQL, so a start check reads only the window.
    """
    from app.services.fleet import _key_supervises_seat, _minter_keys

    prefix = (wave_prefix or "").strip()
    if not prefix:
        return []
    if since.tzinfo is None:
        since = since.replace(tzinfo=timezone.utc)
    by_seat = (Enrolment.id == AttemptTelemetry.enrolment_id) | (
        (AttemptTelemetry.enrolment_id.is_(None))
        & (Enrolment.delegation_id == AttemptTelemetry.delegation_id))
    stmt = (select(AttemptTelemetry, Enrolment).join(Enrolment, by_seat)
            .where(AttemptTelemetry.reported_at.is_not(None),
                   AttemptTelemetry.reported_at >= since,
                   watcher_wave_filter(prefix),
                   Enrolment.minted_by.is_not(None)))
    key_project = getattr(api_key, "project_id", None)
    if key_project:
        stmt = stmt.where(AttemptTelemetry.project_id == key_project)
    pairs = list(db.execute(stmt).all())
    minters = _minter_keys(db, [seat for _row, seat in pairs])
    out: list[dict] = []
    seen: set[str] = set()
    for row, seat in pairs:
        if row.id in seen or not _key_supervises_seat(api_key, seat, minters):
            continue
        seen.add(row.id)
        reported = row.reported_at
        if reported.tzinfo is None:
            reported = reported.replace(tzinfo=timezone.utc)
        out.append({"id": row.id, "item_id": row.item_id, "tokens_in": row.tokens_in,
                    "tokens_out": row.tokens_out, "reported_at": reported.isoformat()})
    out.sort(key=lambda r: r["reported_at"])
    return out


def unreported_qwen_attempts(db: Session, api_key, since: datetime) -> list[dict]:
    """qwen-code attempts on `api_key`'s project with both token counts still null
    (GRPH-2715), reported at or after `since`.

    A key with no project returns nothing: listing every project's gaps would be a
    read this credential was not scoped to. An attempt with no enrolment is skipped,
    because a back-fill posts by enrolment. Two agents on the same enrolment with
    different worktrees yield `worktree: ""` — naming one would be a guess. The
    window is `reported_at - wall_seconds` through `reported_at`; a row with no
    wall time has no start, and the caller says so instead of searching a point.
    """
    key_project = getattr(api_key, "project_id", None)
    if not key_project:
        return []
    if since.tzinfo is None:
        since = since.replace(tzinfo=timezone.utc)
    stmt = (
        select(AttemptTelemetry, Agent.worktree)
        .outerjoin(Agent, Agent.enrolment_id == AttemptTelemetry.enrolment_id)
        .where(AttemptTelemetry.adapter_launched == "qwen-code",
               AttemptTelemetry.tokens_in.is_(None),
               AttemptTelemetry.tokens_out.is_(None),
               AttemptTelemetry.reported_at.is_not(None),
               AttemptTelemetry.reported_at >= since,
               AttemptTelemetry.enrolment_id.is_not(None),
               AttemptTelemetry.project_id == key_project)
    )
    key_prd = getattr(api_key, "prd_id", None)
    if key_prd:
        # A key limited to one PRD lists the gaps of that PRD's seats only: they are the
        # only attempts it may back-fill.
        stmt = stmt.where(AttemptTelemetry.enrolment_id.in_(
            select(Enrolment.id).where(Enrolment.prd_id == key_prd)))
    grouped: dict[str, list[tuple[AttemptTelemetry, str]]] = {}
    for row, worktree in db.execute(stmt).all():
        grouped.setdefault(row.id, []).append((row, worktree or ""))
    out: list[dict] = []
    for pairs in grouped.values():
        row = pairs[0][0]
        trees = {tree for _row, tree in pairs if tree}
        worktree = trees.pop() if len(trees) == 1 else ""
        reported = row.reported_at
        if reported.tzinfo is None:
            reported = reported.replace(tzinfo=timezone.utc)
        wall = row.wall_seconds if isinstance(row.wall_seconds, int) and row.wall_seconds >= 0 \
            else None
        started = reported - timedelta(seconds=wall) if wall is not None else None
        out.append({
            "id": row.id,
            "enrolment_id": row.enrolment_id,
            "worktree": worktree,
            "adapter": "qwen-code",
            "started": started.isoformat() if started is not None else None,
            "ended": reported.isoformat(),
        })
    out.sort(key=lambda item: item["ended"] or "")
    return out


def keep_instructions(db: Session, *, target: Target, fleet_text: str,
                      secrets: list[str | None]) -> str | None:
    """Keep what the launched child was sent (GRPH-3731). Never refuses a launch post.

    The server's part is the brief stored on the delegation at handover. It is not rebuilt
    here: by the time the fleet posts, the brief has already moved.
    """
    from app.services import agent_instructions as instr

    seat = target.seat
    delegation = target.delegation
    if delegation is None and seat is not None and seat.delegation_id:
        delegation = db.get(Delegation, seat.delegation_id)
    if delegation is None:
        return None
    return instr.record(db, delegation, fleet_text=fleet_text,
                        brief_text=delegation.instructions_brief, secrets=secrets)


def record_launch(db: Session, *, target: Target, winner: str | None,
                  runner_up: str | None = None, source: str | None = None,
                  adapter: str | None = None,
                  resolution: dict | None = None,
                  resumed_session: str | None = None) -> AttemptTelemetry:
    """What the supervisor resolved, posted before the child starts.

    Keyed by the SEAT, because at launch there is no delegation to key on: the planner minted
    the seat, the supervisor resolved afterwards, and the child has not claimed anything yet.
    The row this creates is half a record until an outcome arrives, and `purge_unfinished`
    removes it if none ever does.
    """
    seat = target.seat
    if seat is None:
        raise AttemptRefused("a launch post names a seat", status=422)
    row = _row_for(db, enrolment_id=seat.id)
    if row is None and seat.delegation_id:
        row = _row_for(db, delegation_id=seat.delegation_id)
    if row is None:
        row = AttemptTelemetry(id=f"at_{uuid.uuid4().hex[:12]}", enrolment_id=seat.id,
                               project_id=seat.project_id, item_id=seat.item_id)
        db.add(row)
    row.enrolment_id = row.enrolment_id or seat.id
    _merge(row, {"chosen_winner": winner, "chosen_runner_up": runner_up,
                 "chosen_source": source, "adapter_launched": adapter,
                 "resolution": resolution,
                 # GRPH-2447: the session this child was started to resume, or nothing.
                 "resumed_session": (resumed_session or "").strip() or None,
                 "project_id": seat.project_id, "item_id": seat.item_id})
    row.report_count = (row.report_count or 0) + 1
    row.reported_at = _now()
    # A probe launch is sampled as probe from the moment it is posted, not only after
    # derive: the panel's rows have to be labelled before any outcome arrives (D7).
    if row.chosen_source == "probe":
        row.sampled = "probe"
    # A launch post that arrives after the outcome must not leave `sampled` at what it was
    # derived to be with no winner to compare against.
    if row.derived_at is not None and row.delegation_id:
        delegation = db.get(Delegation, row.delegation_id)
        if delegation is not None:
            vendor, model = _declared(db, delegation)
            row.sampled = sampled_from(declared_vendor=vendor, declared_model=model,
                                       winner=row.chosen_winner, runner_up=row.chosen_runner_up,
                                       source=row.chosen_source)
    db.flush()
    return row


def record_exit(db: Session, *, target: Target, values: dict,
                backfill: bool = False) -> AttemptTelemetry:
    """The runtime facts only the supervisor saw, posted at child exit.

    Addressed by the delegation when the caller knows it and by the SEAT when it does not —
    which is the ordinary case, because the supervisor holds the seat's row id from the
    roster and never the delegation's. Both find the same row: the launch post created it
    under the seat, and the outcome derivation later binds the delegation to it.

    Idempotent by the merge rule rather than by refusing a second post: a supervisor that
    restarts and re-reports is doing the right thing, and a route that answered it with an
    error would train it to stop.

    `backfill` is `gbfleet qwen-ledger` filling tokens on an attempt that already exited
    (GRPH-2715). That post merges the counts and leaves `reported_at` and `report_count`
    as they were: the watcher's 24-hour spend window and `unreported_qwen_attempts` both
    key on `reported_at`, so moving it would pull last week's spend into today's window
    and erase when the attempt actually ended. A first post with no `reported_at` still
    stamps one — a back-fill of a row that never exited is still the report.
    """
    delegation, seat = target.delegation, target.seat
    if delegation is None and seat is None:
        raise AttemptRefused("an exit post names a delegation or a seat", status=422)
    if delegation is None and seat is not None and seat.delegation_id:
        delegation = db.get(Delegation, seat.delegation_id)
    row = _row_for(db,
                   delegation_id=delegation.id if delegation is not None else None,
                   enrolment_id=(seat.id if seat is not None
                                 else (_enrolment_of(db, delegation) if delegation else None)))
    if row is None:
        row = AttemptTelemetry(
            id=f"at_{uuid.uuid4().hex[:12]}",
            delegation_id=delegation.id if delegation is not None else None,
            enrolment_id=seat.id if seat is not None else None,
            project_id=(delegation.project_id if delegation is not None
                        else seat.project_id if seat is not None else None),
            item_id=(delegation.item_id if delegation is not None
                     else seat.item_id if seat is not None else None))
        db.add(row)
    if delegation is not None:
        row.delegation_id = delegation.id
    if seat is not None and row.enrolment_id is None:
        row.enrolment_id = seat.id
    _merge(row, values)
    # A back-fill of an already-reported row is a token merge, not a new exit.
    if not (backfill and row.reported_at is not None):
        row.report_count = (row.report_count or 0) + 1
        row.reported_at = _now()
    # Diff shape arriving after the outcome must re-tag: the set at derive-time had no
    # diff, and leaving it would make criterion 1's A2 unreachable whenever the supervisor
    # posted second (the ordinary order).
    if row.derived_at is not None:
        item = db.get(Item, row.item_id) if row.item_id else None
        row.capabilities = _capabilities_for_row(item, row)
    db.flush()
    return row


def session_for(db: Session, item_id: str) -> dict | None:
    """The adapter session a rework of this item would resume, or None (GRPH-2449).

    Read from the item's LATEST attempt record — by when the supervisor last posted to it —
    and only that one. A later attempt that reported no session means the rework starts
    fresh: an older attempt's session is the abandoned one, and a fresh child never writes
    to it (P125 Warm rework part 10). Rows with no item are a reviewer's, never a builder's,
    and are not read. Stored in the ledger, so a drain restart does not lose it.
    """
    row = db.scalars(
        select(AttemptTelemetry)
        .where(AttemptTelemetry.item_id == item_id,
               AttemptTelemetry.reported_at.is_not(None))
        .order_by(AttemptTelemetry.reported_at.desc(), AttemptTelemetry.id.desc())
        .limit(1)).first()
    if row is None or not row.session_id:
        return None
    return {
        "attempt_id": row.id,
        "session_id": row.session_id,
        "adapter": row.adapter_launched,
        "last_turn_at": (_aware(row.last_turn_at).isoformat()
                         if row.last_turn_at is not None else None),
        # GRPH-3101: the machine that ran it, or None when not recorded. A drain on another
        # host starts fresh: the adapter kept the session on that machine only.
        "host": row.session_host,
        # GRPH-2447 (part 6): how many of this item's attempts resumed a session, counted
        # from its attempt records so a drain restart does not reset it. The drain starts a
        # fresh child once this reaches its cap.
        "resumes": resume_count(db, item_id),
        # GRPH-2447 (part 8): the adapter said this session's context is full. The drain
        # starts a fresh child; it computes no token heuristic of its own.
        "context_full": bool(row.context_full),
    }


def resume_count(db: Session, item_id: str) -> int:
    """How many attempts on this item were started by resuming an adapter session (GRPH-2447).

    Counted from the attempt records, per item and not per session: a fresh child's new
    session does not earn the item another two resumes. An item with no such row, including
    every item in flight when this shipped, counts zero.
    """
    return int(db.scalar(
        select(func.count()).select_from(AttemptTelemetry)
        .where(AttemptTelemetry.item_id == item_id,
               AttemptTelemetry.resumed_session.is_not(None))) or 0)


def published_now() -> datetime:
    """The moment a supervisor reported publishing. A function so the route never has to
    reach for a clock, and `_merge`'s never-write-a-null rule keeps a later post from
    un-publishing what an earlier one recorded."""
    return _now()


def publish_pending(db: Session, item: Item) -> bool:
    """Is a supervisor about to publish this item's branch, and hasn't yet? (GRPH-754)

    - a launch post exists for the item's latest attempt, so we KNOW a supervisor launched it
      and is going to report. An item nobody supervised — a human's branch, an agent running
      standalone — is never withheld here, because nothing will ever arrive to release it.
    - that attempt has no `branch_published_at` yet.

    **No grace period, and no exemption for an empty branch** (GRPH-946). Both used to hand the
    item out anyway, and SA-575 is what that cost: it reached a reviewer before anything was
    pushed, was bounced for "no remote branch", and the real defects went unreviewed. An item
    with no branch is the LEAST readable case, not one to wave through. The release is the
    publish report, or the item leaving `review` — a bounce or a reclaim puts it back in
    `in_progress`, which is what un-sticks a supervisor that died.

    **One more release: CI already read the branch** (GRPH-1046). A supervisor that dies
    before its exit post leaves `branch_published_at` null for ever, and nothing bounces an
    item nobody can claim — it sat in `review` with its branch pushed and green. CI cannot run
    on a branch that was never pushed, so a PASSED `suite_green` attestation naming this
    item's branch proves the branch is reachable. Only that: no attestation, one on another
    branch, a failed predicate or a commit-less receipt still withhold.
    """
    if item.status != "review":
        return False
    row = _latest_launched_attempt(db, item.id)
    if row is None or row.branch_published_at is not None:
        return False
    return not _suite_green_on_branch(item)


_LATEST_ATTEMPTS = "gb_latest_attempts"
_ATTEMPT_CHUNK = 5000


@contextmanager
def batched_publish_pending(db: Session, items: list[Item]):
    """Answer `publish_pending` for a page of rows from one read per chunk, not one per row in
    review (GRPH-3628). The map is dropped on exit, like `flow_stages.batched_review_since`."""
    ids = [i.id for i in items if i.status == "review"]
    found: dict[str, list] = {i: [] for i in ids}
    for at in range(0, len(ids), _ATTEMPT_CHUNK):
        for pair in _launched_attempts(db, ids[at:at + _ATTEMPT_CHUNK]):
            found[pair[0].item_id].append(pair)
    db.info[_LATEST_ATTEMPTS] = {i: _newest(pairs) for i, pairs in found.items()}
    try:
        yield
    finally:
        db.info.pop(_LATEST_ATTEMPTS, None)


def _launched_attempts(db: Session, item_ids: list[str]) -> list:
    return db.execute(
        select(AttemptTelemetry, Delegation.created_at)
        .outerjoin(Delegation, Delegation.id == AttemptTelemetry.delegation_id)
        .where(AttemptTelemetry.item_id.in_(item_ids),
               AttemptTelemetry.chosen_source.is_not(None))).all()


def _newest(pairs: list) -> AttemptTelemetry | None:
    if not pairs:
        return None
    floor = datetime.min.replace(tzinfo=timezone.utc)

    def key(pair):
        att, delegated = pair
        launched = _aware(delegated) or _aware(att.reported_at) or floor
        return (launched, att.id)

    return max(pairs, key=key)[0]


def _latest_launched_attempt(db: Session, item_id: str) -> AttemptTelemetry | None:
    """The item's newest supervisor-launched attempt, by when it was launched (GRPH-3412).

    Attempt ids are random strings, so sorting by id says nothing about time. The launch time
    is the linked delegation's `created_at`; a launch post whose child has not claimed yet has
    no delegation, so it falls back to the time of its own post (`reported_at`). Ties and rows
    with no clock at all fall back to id, only so the choice is deterministic.
    """
    held = db.info.get(_LATEST_ATTEMPTS)
    if held is not None and item_id in held:
        return held[item_id]
    return _newest(_launched_attempts(db, [item_id]))


def _suite_green_on_branch(item) -> bool:
    """CI passed `suite_green` on the item's own branch, at a named commit (GRPH-1046)."""
    from app.services import items as items_svc

    branch = (item.branch or "").strip()
    if not branch:
        return False
    for att in items_svc.attestation_receipts(getattr(item, "evidence", None)):
        if (att.get("branch") or "").strip() != branch or not (att.get("commit") or "").strip():
            continue
        for pred in att.get("predicates") or []:
            if isinstance(pred, dict) and pred.get("name") == "suite_green" and pred.get("passed") is True:
                return True
    return False


def row_dict(row: AttemptTelemetry) -> dict:
    """What the route echoes back. Nulls stay null: a token count nobody reported is not zero."""
    return {
        "id": row.id,
        "delegation_id": row.delegation_id,
        "enrolment_id": row.enrolment_id,
        "project_id": row.project_id,
        "item_id": row.item_id,
        "vendor": row.vendor,
        "model": row.model,
        "served_model": row.served_model,
        "binary_version": row.binary_version,
        "lane": row.lane,
        "tier_requested": row.tier_requested,
        "task_class": row.task_class,
        "size_band": row.size_band,
        "capabilities": list(row.capabilities or []),
        "diff_shape": row.diff_shape,
        "tool_errors": row.tool_errors,
        "attempt_no": row.attempt_no,
        "sampled": row.sampled,
        "tier_source": row.tier_source,
        "declaration_mismatch": row.declaration_mismatch,
        "outcome": row.outcome,
        "bounce_category": row.bounce_category,
        "claim_to_finish_s": row.claim_to_finish_s,
        "turns_used": row.turns_used,
        "turn_budget": row.turn_budget,
        "wall_seconds": row.wall_seconds,
        "setup_seconds": row.setup_seconds,
        "test_seconds": row.test_seconds,
        "tokens_in": row.tokens_in,
        "tokens_out": row.tokens_out,
        "token_source": row.token_source,
        "exit_meaning": row.exit_meaning,
        "session_id": row.session_id,
        "last_turn_at": (_aware(row.last_turn_at).isoformat()
                         if row.last_turn_at is not None else None),
        "session_host": row.session_host,
        "resumed_session": row.resumed_session,
        "context_full": row.context_full,
        "derived": row.derived_at is not None,
        "reported": row.reported_at is not None,
        "branch_published": row.branch_published_at is not None,
        "report_count": row.report_count,
    }


# ---- rollups and the page's read (D11, D6, D5) ------------------------------------------------

#: A rate needs this many finished attempts before it counts (PRD-37 `MIN_SAMPLE`). The floor is
#: a rule about READING a number, never about whether a week happened — which is why the rollup
#: below writes thin weeks and this constant is applied at the read.
FLOOR = 5

#: Above this share of one sampling reason, a rate carries the "sampled by preference" badge.
#: Visual only: it never alters a denominator, and the rules read the same undivided rate.
SKEW_SHARE = 0.8

#: Below this share of attempts reporting tokens, the cost proxy is not shown at all. A partial
#: numerator over a full denominator makes a vendor that prints nothing look cheap.
COST_COVERAGE = 0.8

CELL_KEYS = ("vendor", "model", "binary_version", "capability", "size_band")

#: Bumped when a rollup cell's meaning changes. `_roll_if_stale_on` re-rolls any week
#: whose stored `roll_version` is behind, so a page cannot mix two definitions of E1.
ROLL_VERSION = 3


def week_of(when: datetime) -> str:
    """ISO year-week, e.g. `2026-W37`. The week a rollup row is a fact about."""
    year, week, _ = _aware(when).isocalendar()
    return f"{year}-W{week:02d}"


def _caps_of(row: AttemptTelemetry) -> list[str]:
    """The set this attempt contributes to. Falls back through the D3 map so a row
    derived before S1 still lands somewhere rather than vanishing from the grid."""
    caps = [c for c in (row.capabilities or []) if isinstance(c, str) and c]
    if caps:
        return with_e1(caps)
    mapped = TASK_CLASS_TO_CAPABILITY.get(row.task_class or "", FAMILY_OTHER)
    return with_e1([mapped])


def _cell_keys_of(row: AttemptTelemetry) -> list[tuple]:
    if not in_a_cell(row):
        return []
    base = (row.vendor or "", row.model or "", row.binary_version or "", row.size_band or "")
    return [(*base[:3], cap, base[3]) for cap in _caps_of(row)]


def _median(values: list[float]) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    mid = len(ordered) // 2
    return ordered[mid] if len(ordered) % 2 else (ordered[mid - 1] + ordered[mid]) / 2


def _count_attempt(cell: dict, capability: str, row: AttemptTelemetry) -> None:
    """Keep the ticket verdict and the E1 result independent in both rollups and samples."""
    signed_off = row.outcome == "signed_off"
    cell["finished"] += 1
    cell["signed_off"] += signed_off
    if capability == "E1":
        cell["protocol_passed"] = cell.get("protocol_passed", 0) + e1_passed(
            row.outcome, row.tool_errors)
    if row.tokens_in is not None or row.tokens_out is not None:
        cell["tokens_in"] += row.tokens_in or 0
        cell["tokens_out"] += row.tokens_out or 0
        cell["tokens_reported"] += 1
        cell["signed_off_reported"] += signed_off


def roll(db: Session, project_id: str, *, weeks: set[str] | None = None) -> int:
    """Recompute `harness_rollups` from the raw rows. Returns the number of rows written.

    Recomputed, never folded into: a rollup that cannot be reproduced from what it summarises
    is a number nobody can check, and that is the whole reason `attempt_telemetry` is kept far
    longer than any chart needs it. Deleting the weeks first is what makes a re-roll idempotent
    rather than cumulative.

    Weeks with attempts are written even below the floor. A week with NO attempts is left
    absent, because no attempts and a zero rate are different claims and the chart draws the
    absence as a gap.
    """
    rows = db.scalars(select(AttemptTelemetry).where(
        AttemptTelemetry.project_id == project_id,
        AttemptTelemetry.derived_at.is_not(None))).all()
    buckets: dict[tuple, dict] = {}
    for row in rows:
        week = week_of(row.derived_at)
        if weeks is not None and week not in weeks:
            continue
        for key in _cell_keys_of(row):
            cell = buckets.setdefault((week, *key), {
                "finished": 0, "signed_off": 0, "bounced": 0, "seconds": [],
                "tokens_in": 0, "tokens_out": 0, "tokens_reported": 0, "signed_off_reported": 0,
                "first_choice": 0, "fallback": 0, "explicit": 0, "unknown": 0, "probe": 0,
                "turns_used": 0, "turns_reported": 0, "budget_hits": 0})
            _count_attempt(cell, key[3], row)
            cell["bounced"] += 1 if row.outcome == "bounced" else 0
            if row.claim_to_finish_s is not None:
                cell["seconds"].append(float(row.claim_to_finish_s))
            if row.turns_used is not None:
                cell["turns_used"] += int(row.turns_used)
                cell["turns_reported"] += 1
            if _is_budget_hit(row.exit_meaning):
                cell["budget_hits"] += 1
            cell[row.sampled if row.sampled in SAMPLED else "unknown"] += 1

    touched = weeks if weeks is not None else {k[0] for k in buckets}
    existing = db.scalars(select(HarnessRollup).where(
        HarnessRollup.project_id == project_id)).all()
    for old in existing:
        if weeks is None or old.week in touched:
            db.delete(old)
    db.flush()
    now = _now()
    for (week, vendor, model, version, capability, band), cell in buckets.items():
        db.add(HarnessRollup(
            project_id=project_id, week=week, vendor=vendor, model=model,
            binary_version=version, capability=capability, size_band=band,
            finished=cell["finished"], signed_off=cell["signed_off"],
            protocol_passed=cell.get("protocol_passed"),
            bounced=cell["bounced"],
            median_seconds=(int(_median(cell["seconds"])) if cell["seconds"] else None),
            tokens_in=cell["tokens_in"] or None, tokens_out=cell["tokens_out"] or None,
            tokens_reported=cell["tokens_reported"],
            signed_off_reported=cell["signed_off_reported"],
            first_choice=cell["first_choice"], fallback=cell["fallback"],
            explicit=cell["explicit"], unknown=cell["unknown"], probe=cell["probe"],
            turns_used=cell["turns_used"], turns_reported=cell["turns_reported"],
            budget_hits=cell["budget_hits"],
            rolled_at=now, roll_version=ROLL_VERSION))
    db.flush()
    return len(buckets)


#: `pg_advisory_xact_lock` class id for a harness re-roll. Not a row lock: `FOR UPDATE` on
#: the project would also block every insert that references it, and the fleet writes those
#: the whole time a page is open. Two re-rolls of one project queue on this instead.
_ROLL_LOCK_NS = 38140


def _lock_project_roll(db: Session, project_id: str) -> None:
    """Queue this session behind any other re-roll of `project_id`. No-op on SQLite.

    Released when the transaction ends. On Postgres that transaction is the short one
    `_roll_if_stale_on` commits; the page's own session does not hold it while it shapes
    the response.
    """
    if db.get_bind().dialect.name != "postgresql":
        return
    db.execute(
        text("SELECT pg_advisory_xact_lock(:ns, hashtext(:project_id))"),
        {"ns": _ROLL_LOCK_NS, "project_id": project_id},
    )


def _expire_rollups(db: Session) -> None:
    """Forget cached rollup rows so the next read sees the transaction that just committed.

    The recommendations route stages lesson drafts on this same session and commits them
    later. Expiring the whole session would drop those drafts on the refresh.
    """
    for obj in list(db):
        if isinstance(obj, HarnessRollup):
            db.expire(obj)


def _roll_if_stale_on(db: Session, project_id: str, *, commit: bool) -> int:
    """Re-roll stale weeks on `db`. A lost insert rolls back to the savepoint and returns 0.

    Returning 0 lets the caller read the rows the other transaction committed. The
    savepoint keeps that loss from aborting `db`. On SQLite `db` is the request
    session, which guidance later commits when it releases an offline item.
    """
    _lock_project_roll(db, project_id)
    nested = db.begin_nested()
    try:
        rolled_rows = db.scalars(select(HarnessRollup).where(
            HarnessRollup.project_id == project_id)).all()
        rolled: dict[str, datetime] = {
            r.week: _aware(r.rolled_at) for r in rolled_rows}
        roll_ver: dict[str, int] = {}
        for r in rolled_rows:
            seen_ver = int(r.roll_version or 1)
            roll_ver[r.week] = min(roll_ver.get(r.week, seen_ver), seen_ver)
        stale: set[str] = set()
        for row in db.scalars(select(AttemptTelemetry).where(
                AttemptTelemetry.project_id == project_id,
                AttemptTelemetry.derived_at.is_not(None))).all():
            week = week_of(row.derived_at)
            seen = max(t for t in (_aware(row.derived_at), _aware(row.reported_at)) if t)
            if (week not in rolled or rolled[week] is None or rolled[week] < seen
                    or roll_ver.get(week, 0) < ROLL_VERSION):
                stale.add(week)
        # A week whose raw rows are all gone (retention) leaves a rollup nothing refreshes;
        # that is correct — the rollup is the surviving fact — so `stale` only ever names
        # weeks with rows.
        written = roll(db, project_id, weeks=stale) if stale else 0
        nested.commit()
    except IntegrityError:
        nested.rollback()
        return 0
    if commit and written:
        db.commit()
    return written


def roll_if_stale(db: Session, project_id: str) -> int:
    """Re-roll only the weeks whose raw rows have moved since they were last rolled.

    The nightly job is the ordinary path; this is what keeps a page honest between runs
    without recomputing a year of weeks to answer one request.

    The page fires this from several requests at once — the grid, guidance, and the
    recommendation cards. Each deletes the stale weeks and inserts them again. A cell
    that did not exist yet has no row to lock, so both inserts meet on the primary key
    and the loser raises `UniqueViolation`. That 500 is the page that says the catalog
    was not served. Postgres runs the roll in its own transaction: the request session
    stays free to commit something else (guidance releasing an offline item was the
    commit that published one insert underneath the other), and the lock lasts for the
    roll rather than for the rest of the read.
    """
    if db.get_bind().dialect.name == "postgresql":
        from app.db import SessionLocal

        own = SessionLocal()
        try:
            written = _roll_if_stale_on(own, project_id, commit=True)
        finally:
            own.close()
        _expire_rollups(db)
        return written
    return _roll_if_stale_on(db, project_id, commit=False)


def reroll_rebanded(db: Session) -> int:
    """Rebuild the weeks migration 0374 marked, without waiting for someone to open the page.

    The org, platform and sibling-project reads take `harness_rollups` as they find it, so a
    marked week left for a lazy re-roll would serve the old bands to them. Returns rows
    written; zero once nothing is marked.
    """
    pending = sorted({r.project_id for r in db.scalars(select(HarnessRollup)).all()
                      if _aware(r.rolled_at) == REBAND_PENDING})
    written = 0
    for project_id in pending:
        written += roll_if_stale(db, project_id)
        db.commit()
    return written


def _version_key(version: str) -> tuple:
    """Order versions numerically where they look numeric, alphabetically where they do not.

    `0.23.0` before `0.100.0` is the whole point; a string sort puts them the other way round
    and the page would then default to a version that is not the current one.
    """
    parts = re.split(r"[.\-+]", version or "")
    out: list = []
    for part in parts:
        out.append((0, int(part), "") if part.isdigit() else (1, 0, part))
    return (len(out) > 0, tuple(out))


def _skew(sampling: dict) -> dict | None:
    """The lopsidedness of a cell's sampling, or None when nothing dominates.

    A badge, not a correction: the rate beside it counts every attempt in the cell, and the
    counts are shown so a reader can do their own arithmetic. What it says is "this number is
    honest about what happened and is not a fair comparison against a cell chosen differently".
    """
    total = sum(sampling.values())
    if not total:
        return None
    reason, count = max(sampling.items(), key=lambda kv: kv[1])
    share = count / total
    return {"reason": reason, "share": round(share, 3)} if share > SKEW_SHARE else None


def _cost(tokens_in: int, tokens_out: int, reported: int, signed_off_reported: int,
          finished: int) -> dict:
    """Tokens per signed-off item, or a stated refusal to compare.

    Suppressed below `COST_COVERAGE`, and the refusal carries the two counts rather than a
    shrug, because "3 of 11 attempts reported tokens" is a fact a reader can act on and
    "unavailable" is not.
    """
    coverage = (reported / finished) if finished else 0.0
    if not reported or coverage < COST_COVERAGE:
        return {"comparable": False, "reported": reported, "finished": finished,
                "reason": f"not comparable: {reported} of {finished} attempts reported tokens"}
    if not signed_off_reported:
        return {"comparable": False, "reported": reported, "finished": finished,
                "reason": "no signed-off attempt reported tokens"}
    return {"comparable": True, "reported": reported, "finished": finished,
            "tokens_per_signed_off": round((tokens_in + tokens_out) / signed_off_reported, 1),
            "tokens_in": tokens_in, "tokens_out": tokens_out}


def _is_budget_hit(exit_meaning: str | None) -> bool:
    """The share §7.3 reads. Matched on the gbagent wording, not a loose 'budget'."""
    text = (exit_meaning or "").lower()
    return "turn budget spent" in text or "budget exhaust" in text


def _score(finished: int, signed_off: int, protocol_passed: int | None = None) -> dict:
    numerator = signed_off if protocol_passed is None else protocol_passed
    return {
        "finished": finished,
        "signed_off": signed_off,
        "rate": round(numerator / finished, 3) if finished else None,
        **({"protocol_passed": protocol_passed} if protocol_passed is not None else {}),
        "below_floor": finished < FLOOR,
    }


def _side(finished: int, signed_off: int, protocol_passed: int | None = None) -> dict:
    """One sampling side of a cell. Never added to the other side's rate."""
    return {"n": finished, **_score(finished, signed_off, protocol_passed)}


def report(db: Session, project_id: str, *, window_days: int | None = None,
           versions: str = "current", overlay: bool = False) -> dict:
    """The Harness page's whole read: one entry per cell, each with its weekly series.

    `versions="current"` keeps the newest `binary_version` per vendor+model AND the previous
    one when both exist in the window (PRD-41 D13: version cells sit side by side rather than
    drawing one trend through two versions). `versions=all` returns every version. Every cell
    carries `n`, `below_floor`, its sampling counts and skew badge, and a cost proxy that
    says when it will not compare.
    """
    roll_if_stale(db, project_id)
    window = WINDOW_DAYS if window_days is None else window_days
    cutoff = week_of(_now() - timedelta(days=window))
    rows = [r for r in db.scalars(select(HarnessRollup).where(
        HarnessRollup.project_id == project_id)).all() if r.week >= cutoff]
    facts = cell_facts(db, [project_id], cutoff)
    out = _shape(rows, window=window, versions=versions, facts=facts)
    out["project_id"] = project_id
    out["scope"] = "project"
    from app.services import bench as bench_svc
    bench_svc.attach_baselines(db, project_id, out["cells"], versions=versions)
    # A baseline-only row is appended after `_shape`; group it with the rest.
    out["vendor_groups"] = _vendor_groups(out["cells"])
    from app.services import harness_models
    out["removed_models"] = harness_models.removed_models(db, project_id, out["cells"])
    out["capability_set"] = capability_catalog()
    out["coverage"] = _coverage(db, [project_id], cutoff)
    out["review_cells"] = review_cells(db, [project_id])
    out["probe_suggestions"] = baseline_suggestions(db, project_id)
    out["unavailable"] = unavailable_rows(db, [project_id], cutoff)
    out["snapshot_at"] = latest_snapshot_at(db)
    out["surface"] = surface_svc.for_project(db, project_id)
    if overlay:
        attach_platform(db, out)
    return out


# ---- tier routing savings (GRPH-P117 "Savings measure") --------------------------------------

#: Attempts per group before a savings figure may be read as a saving (GRPH-P117 owner
#: decision). Matches `PLATFORM_MIN_N`; with a 10% holdout that is ~200 first delegations.
SAVINGS_FLOOR = 20

SAVINGS_GROUPS = ("decider", "holdout")


def _per(total: int, reported: int, signed: int) -> float | None:
    """A per-sign-off figure, or None when nothing reported it or nothing signed off. A
    numerator nobody reported is not a zero, and a cost over no sign-offs is not a cost."""
    if not reported or not signed:
        return None
    return round(total / signed, 1)


def _savings_group(firsts: list[AttemptTelemetry], by_item: dict[str, list]) -> dict:
    """One group's figures. `n` and `sign_off_rate` are over the ROUTED attempt (the item's
    first, which carries `tier_source`); the per-sign-off costs follow the item through every
    later attempt, so a bounce's wall clock and tokens land in the numerator (PRD-41 D16)."""
    n = len(firsts)
    signed_first = sum(1 for r in firsts if r.outcome == "signed_off")
    wall = tokens = wall_reported = tokens_reported = signed_items = 0
    bands = {"S": 0, "M": 0, "L": 0}
    for first in firsts:
        bands[first.size_band if first.size_band in bands else "M"] += 1
        rows = by_item.get(first.item_id) or [first]
        if any(r.outcome == "signed_off" for r in rows):
            signed_items += 1
        for r in rows:
            if r.wall_seconds is not None:
                wall += int(r.wall_seconds)
                wall_reported += 1
            if r.tokens_in is not None or r.tokens_out is not None:
                tokens += int(r.tokens_in or 0) + int(r.tokens_out or 0)
                tokens_reported += 1
    return {
        "n": n,
        "signed_off": signed_first,
        "sign_off_rate": round(signed_first / n, 3) if n else None,
        "signed_off_items": signed_items,
        "wall_seconds_per_sign_off": _per(wall, wall_reported, signed_items),
        "tokens_per_sign_off": _per(tokens, tokens_reported, signed_items),
        "wall_reported": wall_reported,
        "tokens_reported": tokens_reported,
        "size_bands": bands,
        "below_floor": n < SAVINGS_FLOOR,
    }


def _savings_calibration(db: Session, project_id: str) -> dict | None:
    """The scorer's own calibration figures, shown beside the measured ones (never instead
    of them). None when no tier scorer is resolved for the project."""
    from app.models import TierScorer
    from app.services import platform as platform_svc
    from app.services.delegation import TIER_JOB

    try:
        resolved = platform_svc.resolve_decider(db, project_id, TIER_JOB)
    except Exception:  # noqa: BLE001 — a decider lookup must not fail a read
        return None
    head = getattr(resolved, "model", None) if resolved is not None else None
    if not head:
        return None
    scorer = db.get(TierScorer, head)
    return {"head": head, "s0": dict(scorer.s0 or {}) if scorer is not None else None}


def savings(db: Session, project_id: str, *, window_days: int | None = None) -> dict:
    """What tier routing saved over the window, measured against the holdout (GRPH-P117).

    Routed attempts (`tier_source = decider`) against held-out ones (`tier_source = holdout`),
    same project, same window (by the routed attempt's finish). There is no fallback baseline:
    below `SAVINGS_FLOOR` in either group, every figure is still returned with its n and
    `below_floor: true`, and no reader may present it as a saving.

    `avoided` and `forgone` are ESTIMATES from the holdout's rates, the measure the scorer's
    calibration used: frontier-routed items x the holdout's cheap failure rate, and the same
    count x its cheap sign-off rate. `saved_per_sign_off` is holdout minus routed, so a
    positive number is what routing saved per signed-off item.
    """
    window = WINDOW_DAYS if window_days is None else window_days
    since = _now() - timedelta(days=window)
    firsts = [r for r in db.scalars(select(AttemptTelemetry).where(
        AttemptTelemetry.project_id == project_id,
        AttemptTelemetry.tier_source.in_(SAVINGS_GROUPS),
        AttemptTelemetry.derived_at.is_not(None))).all()
        if _aware(r.derived_at) >= since]
    item_ids = {r.item_id for r in firsts if r.item_id}
    by_item: dict[str, list] = {}
    if item_ids:
        for r in db.scalars(select(AttemptTelemetry).where(
                AttemptTelemetry.item_id.in_(item_ids),
                AttemptTelemetry.derived_at.is_not(None))).all():
            by_item.setdefault(r.item_id, []).append(r)
    heads = sorted({r.tier_head or "" for r in firsts})
    scorers = [_savings_scorer(h, [r for r in firsts if (r.tier_head or "") == h], by_item)
               for h in heads]
    from app.providers import llm_meter
    from app.services import work_summary as work_summary_svc

    rows = work_summary_svc.attempt_rows(db, project_id, since=since)
    routing = routing_saving([_routing_row(r) for r in rows])
    this_week = week_of(_now())
    return {
        "project_id": project_id,
        "window_days": window,
        "floor": SAVINGS_FLOOR,
        # The console's routing saving (GBC-449), computed here from the very rows the work
        # summary pushes for this window, so box and console state the same number.
        "routing_saving": routing,
        # The savings report (GRPH-2467). Money is priced on read from the box's one price
        # table and every money figure carries its version; nothing priced is stored.
        "prices": {"table": "llm_meter.PRICES", "version": llm_meter.PRICES_VERSION,
                   "basis": "list_price"},
        "tokens_saved": _headline(routing, "tokens"),
        "cost_saved": _headline(routing, "usd"),
        "weekly_tokens_saved": _weekly_saving(rows, since, this_week),
        "tokens_by_model_and_tier": _tokens_by_model_and_tier(rows),
        "created_to_done_by_week": _created_to_done_by_week(
            work_summary_svc.item_rows(db, project_id, since=since), this_week, since),
        # One row per scorer head; a refit is a new head, so a window spanning one shows two
        # rows. There is no pooled total: figures from different scorers are not summed.
        "per_scorer": True,
        "scorers": scorers,
        "estimate": True,
        "calibration": _savings_calibration(db, project_id),
    }


# ---- routing saving, shared with the console (GRPH-P121, GBC-449) ------------------------------
#
# The console computes the routing saving from the weekly attempt rows the box pushes
# (`work_summary.attempt_rows`). `routing_saving` is the same computation on the box, checked
# against a copy of the console's fixture `server/src/fixtures/routing-saving.json`
# (`backend/tests/fixtures/routing-saving.json`), so both sides state the same number.
#
# A cell is a `tier_requested`. Its holdout group is the rows whose `tier_source` is
# `holdout`; its routed group is every other row. saving = (holdout per sign-off - routed per
# sign-off) x routed sign-offs, for tokens (in + out) and wall seconds. Money (`usd`) is the
# same saving priced at list prices from the box's one price table, `llm_meter.PRICES`
# (GRPH-P126), over exactly the token rows the token saving counts. The console prices with
# its own table, so the amounts may differ; whether money is available, and why not, agree.

#: Sign-offs each group needs before a cell has a saving (the console's HOLDOUT_FLOOR).
ROUTING_SAVING_FLOOR = 20
_HOLDOUT_SOURCE = "holdout"


def _first(row: dict, *keys: str):
    """The first of `keys` the row carries (the console's name, then the older one)."""
    for k in keys:
        if k in row:
            return row[k]
    return None


def _routing_row(row: dict) -> dict:
    """A work-summary attempt row in the console's field names. An omitted sum is None."""
    return {
        "tier_requested": row.get("tier_requested") or "",
        "tier_source": row.get("tier_source") or "",
        "vendor": row.get("vendor") or "",
        "model": row.get("model") or "",
        "signed_off": row.get("signed_off"),
        "attempts_finished": row.get("attempts_finished"),
        "tokens_in": row.get("tokens_in"),
        "tokens_out": row.get("tokens_out"),
        "tokens_attempts": _first(row, "tokens_attempts", "tokens_reported"),
        "wall_seconds": row.get("wall_seconds"),
        "wall_attempts": _first(row, "wall_attempts", "wall_seconds_reported"),
    }


def _row_tokens(r: dict) -> int | None:
    a, b = r.get("tokens_in"), r.get("tokens_out")
    return None if a is None and b is None else (a or 0) + (b or 0)


def _fully_reported(value, measured, finished) -> bool:
    """The row reported the measure for every attempt it finished. Unknown is not complete."""
    return value is not None and measured is not None and finished is not None \
        and measured >= finished


def _must_cover(finished) -> bool:
    """Finished attempts that must be covered: a positive count, or an unknown one."""
    return finished is None or finished > 0


_ROUTING_MEASURES = {
    "tokens": (_row_tokens, lambda r: r.get("tokens_attempts")),
    "seconds": (lambda r: r.get("wall_seconds"), lambda r: r.get("wall_attempts")),
}


def _group_measure(rows: list[dict], measure: str) -> dict:
    value_of, measured_of = _ROUTING_MEASURES[measure]
    total = reported = 0
    any_value = False
    all_covered = True
    for r in rows:
        v = value_of(r)
        if v is not None:
            any_value = True
        if _fully_reported(v, measured_of(r), r.get("attempts_finished")):
            total += v
            reported += r.get("signed_off") or 0
        elif _must_cover(r.get("attempts_finished")):
            all_covered = False
    return {"total": total if any_value else None, "reported": reported,
            "any": any_value, "all_covered": all_covered}


def _row_usd(r: dict) -> float | None:
    """The row's tokens at list price from `llm_meter.PRICES`. None when unpriced."""
    from app.providers import llm_meter

    return llm_meter.estimate_cost(r.get("vendor") or "", r.get("model") or "",
                                   r.get("tokens_in"), r.get("tokens_out"))


def _group_usd(rows: list[dict]) -> tuple[float, set[str]]:
    """List-price cost of the rows the token measure counts (fully reported ones only), and
    the models among them the price table cannot price."""
    total = 0.0
    unpriced: set[str] = set()
    for r in rows:
        tokens = _row_tokens(r)
        if not _fully_reported(tokens, r.get("tokens_attempts"), r.get("attempts_finished")):
            continue
        usd = _row_usd(r)
        if usd is None:
            unpriced.add(r.get("model") or "")
        else:
            total += usd
    return total, unpriced


def _cell_usd(cell: dict, routed: list[dict], holdout: list[dict], rs: int, hs: int) -> None:
    """Price the cell's token saving. A token saving that is not there is not priced, and a
    model with no list price makes the money unavailable (`no_list_price`), never $0."""
    from app.providers import llm_meter

    cell["price_version"] = llm_meter.PRICES_VERSION
    if cell["saving_tokens"] is None:
        cell["saving_usd"] = None
        cell["usd_reason"] = f"tokens_{cell.get('tokens_reason') or 'not_reported'}"
        return
    r_usd, r_unpriced = _group_usd(routed)
    h_usd, h_unpriced = _group_usd(holdout)
    unpriced = r_unpriced | h_unpriced
    if unpriced:
        cell["saving_usd"] = None
        cell["usd_reason"] = "no_list_price"
        cell["unpriced_models"] = sorted(unpriced)
        return
    cell["saving_usd"] = (h_usd / hs - r_usd / rs) * rs


def _cell_saving(routed: list[dict], holdout: list[dict], rs: int, hs: int,
                 measure: str) -> tuple[float | None, str | None, dict]:
    r = _group_measure(routed, measure)
    h = _group_measure(holdout, measure)
    reporting = {"routed_signed_off_reported": r["reported"],
                 "holdout_signed_off_reported": h["reported"]}
    if not r["any"] or not h["any"]:
        return None, "not_reported", reporting
    if not r["all_covered"] or not h["all_covered"] or r["reported"] < rs or h["reported"] < hs:
        return None, "partially_reported", reporting
    return (h["total"] / hs - r["total"] / rs) * rs, None, reporting


def routing_saving(rows: list[dict], *, floor: int = ROUTING_SAVING_FLOOR) -> dict:
    """The routing saving over console-shaped attempt rows, as the console states it.

    Below the floor a cell is left out with its own reason and counts, never merged with
    another cell's. A measure a group did not fully report is null with `partially_reported`
    (or `not_reported`), never a rate that reads the missing row as 0.
    """
    by_tier: dict[str, dict[str, list[dict]]] = {}
    for r in rows:
        g = by_tier.setdefault(r.get("tier_requested") or "", {"routed": [], "holdout": []})
        g["holdout" if r.get("tier_source") == _HOLDOUT_SOURCE else "routed"].append(r)

    cells: list[dict] = []
    left_out: list[dict] = []
    any_sign_off = False
    for tier in sorted(by_tier):
        g = by_tier[tier]
        rs = sum(r.get("signed_off") or 0 for r in g["routed"])
        hs = sum(r.get("signed_off") or 0 for r in g["holdout"])
        if rs > 0 or hs > 0 or g["holdout"]:
            any_sign_off = True
        if rs < floor or hs < floor:
            left_out.append({"tier_requested": tier,
                             "reason": "holdout_too_small" if g["holdout"] else "no_holdout",
                             "routed_signed_off": rs, "holdout_signed_off": hs})
            continue
        cell = {"tier_requested": tier, "routed_signed_off": rs, "holdout_signed_off": hs}
        for measure in ("tokens", "seconds"):
            saving, reason, reporting = _cell_saving(g["routed"], g["holdout"], rs, hs, measure)
            cell[f"saving_{measure}"] = saving
            cell[f"{measure}_reporting"] = reporting
            if reason:
                cell[f"{measure}_reason"] = reason
        _cell_usd(cell, g["routed"], g["holdout"], rs, hs)
        cells.append(cell)

    if not cells:
        reasons = {c["reason"] for c in left_out}
        reason = ("nothing_reported" if not any_sign_off
                  else next(iter(reasons)) if len(reasons) == 1 else "mixed")
        out = {"status": "unavailable", "reason": reason, "cells": left_out, "floor": floor}
        if len(left_out) == 1:
            out["routed_signed_off"] = left_out[0]["routed_signed_off"]
            out["holdout_signed_off"] = left_out[0]["holdout_signed_off"]
        return out

    def _total(key: str):
        seen = [c[key] for c in cells if c[key] is not None]
        return sum(seen) if seen else None

    return {
        "status": "available",
        "tokens": _total("saving_tokens"),
        "seconds": _total("saving_seconds"),
        "usd": _total("saving_usd"),
        "price_version": cells[0]["price_version"],
        "cells": cells,
        "partial": bool(left_out),
        "cells_left_out": {
            "count": len(left_out),
            "no_holdout": sum(1 for c in left_out if c["reason"] == "no_holdout"),
            "holdout_too_small": sum(1 for c in left_out if c["reason"] == "holdout_too_small"),
            "cells": left_out,
        },
        "tokens_partial": any(c["saving_tokens"] is None for c in cells),
        "seconds_partial": any(c["saving_seconds"] is None for c in cells),
        "usd_partial": any(c["saving_usd"] is None for c in cells),
        "floor": floor,
    }


# ---- the savings report (GRPH-2467, GRPH-P126 "Savings report read") ---------------------------

def _headline(routing: dict, measure: str) -> dict:
    """Tokens or cost saved over the qualifying cells, or why there is no figure. A figure
    that sums only some cells says so (`partial`), and money carries its price version."""
    from app.providers import llm_meter

    key = "usd" if measure == "usd" else "tokens"
    out: dict = {key: None}
    if measure == "usd":
        out["price_version"] = llm_meter.PRICES_VERSION
        out["basis"] = "list_price"
    if routing["status"] != "available":
        out["reason"] = routing["reason"]
        return out
    out[key] = routing[measure]
    out["partial"] = bool(routing[f"{measure}_partial"] or routing["partial"])
    if out[key] is None:
        reasons = sorted({c.get(f"{measure}_reason") for c in routing["cells"]} - {None})
        out["reason"] = reasons[0] if len(reasons) == 1 else "mixed"
    return out


def _cut_week(since: datetime) -> tuple[str, str] | None:
    """The week the window's start cuts, with the date the window starts in it, or None when
    the window starts at the very start of a week (that week is whole)."""
    since = _aware(since)
    monday = (since - timedelta(days=since.weekday())).replace(
        hour=0, minute=0, second=0, microsecond=0)
    if since <= monday:
        return None
    return week_of(since), since.date().isoformat()


def _weeks(since: datetime, now: datetime) -> list[str]:
    weeks: list[str] = []
    day = since
    while day <= now:
        w = week_of(day)
        if not weeks or weeks[-1] != w:
            weeks.append(w)
        day += timedelta(days=1)
    if week_of(now) not in weeks:
        weeks.append(week_of(now))
    return weeks


def _weekly_saving(rows: list[dict], since: datetime, this_week: str) -> list[dict]:
    """The routing saving's tokens week by week, every week of the window. A week with no
    figure carries `tokens: None` and its reason, never 0. The current week is marked
    `this_week_so_far` and is not a whole week to compare against another.

    Each week is `routing_saving` over that week's rows alone, floor included: a week is a
    comparison of its own routed and holdout attempts, never a share of the window's total.
    So a window can have a headline figure while every week in it is below the floor, and
    the weeks do not add up to the headline."""
    by_week: dict[str, list[dict]] = {}
    for r in rows:
        by_week.setdefault(r["week"], []).append(_routing_row(r))
    out: list[dict] = []
    cut = _cut_week(since)
    for week in _weeks(since, _now()):
        rs = routing_saving(by_week.get(week, []))
        entry = {"week": week, "this_week_so_far": week == this_week,
                 **_headline(rs, "tokens")}
        if cut and cut[0] == week:
            entry["partial_from"] = cut[1]
        out.append(entry)
    return out


def _tokens_by_model_and_tier(rows: list[dict]) -> dict:
    """Tokens per (tier_requested, vendor, model) over the window, routed and holdout
    together, each priced at list price. Unreported tokens are None, never 0; an unpriced
    model's cost is None with `no_list_price`."""
    from app.providers import llm_meter

    groups: dict[tuple, dict] = {}
    for r in rows:
        g = groups.setdefault((r["tier_requested"], r["vendor"], r["model"]), {
            "attempts_finished": 0, "tokens_in": 0, "tokens_out": 0, "tokens_attempts": 0})
        g["attempts_finished"] += r.get("attempts_finished") or 0
        if r.get("tokens_attempts"):
            g["tokens_in"] += r.get("tokens_in") or 0
            g["tokens_out"] += r.get("tokens_out") or 0
            g["tokens_attempts"] += r["tokens_attempts"]
    out: list[dict] = []
    for (tier, vendor, model), g in sorted(groups.items()):
        row = {"tier_requested": tier, "vendor": vendor, "model": model,
               "attempts_finished": g["attempts_finished"],
               "tokens_attempts": g["tokens_attempts"]}
        if not g["tokens_attempts"]:
            row.update(tokens_in=None, tokens_out=None, tokens=None, tokens_partial=True,
                       tokens_reason="not_reported", usd=None,
                       usd_reason="tokens_not_reported")
        else:
            row.update(tokens_in=g["tokens_in"], tokens_out=g["tokens_out"],
                       tokens=g["tokens_in"] + g["tokens_out"],
                       tokens_partial=g["tokens_attempts"] < g["attempts_finished"])
            usd = llm_meter.estimate_cost(vendor, model, g["tokens_in"], g["tokens_out"])
            row["usd"] = usd
            if usd is None:
                row["usd_reason"] = "no_list_price"
        out.append(row)
    return {"price_version": llm_meter.PRICES_VERSION, "basis": "list_price", "rows": out}


def _created_to_done_by_week(rows: list[dict], this_week: str,
                             since: datetime | None = None) -> list[dict]:
    """Created to done per week (the week items were done), from the rows the work summary
    pushes. A week with no measured duration has `mean_seconds: None` and its reason. The
    week the window's start cuts carries `partial_from`, the date the window starts in it."""
    out: list[dict] = []
    cut = _cut_week(since) if since is not None else None
    for r in rows:
        count = r.get("created_to_done_count") or 0
        entry = {"week": r["week"], "this_week_so_far": r["week"] == this_week,
                 "items_created": r["items_created"], "items_done": r["items_done"],
                 "created_to_done_count": count,
                 "created_to_done_seconds": r.get("created_to_done_seconds") if count else None,
                 "mean_seconds": (r["created_to_done_seconds"] / count) if count else None}
        if not count:
            entry["reason"] = "none_done" if not r["items_done"] else "not_measured"
        if cut and cut[0] == r["week"]:
            entry["partial_from"] = cut[1]
        out.append(entry)
    return out


def _savings_scorer(head: str, firsts: list, by_item: dict[str, list]) -> dict:
    """One scorer head's figures (head "" = attempts recorded before heads were kept)."""
    groups = {g: _savings_group([r for r in firsts if r.tier_source == g], by_item)
              for g in SAVINGS_GROUPS}
    routed, holdout = groups["decider"], groups["holdout"]
    frontier_routed = sum(1 for r in firsts
                          if r.tier_source == "decider" and r.tier_requested == "frontier")
    if holdout["n"]:
        fail_rate = (holdout["n"] - holdout["signed_off"]) / holdout["n"]
        avoided = round(frontier_routed * fail_rate, 1)
        forgone = round(frontier_routed * holdout["signed_off"] / holdout["n"], 1)
    else:
        avoided = forgone = None

    def _diff(key: str):
        a, b = holdout[key], routed[key]
        return None if a is None or b is None else round(a - b, 1)

    return {
        "head": head or None,
        "below_floor": routed["below_floor"] or holdout["below_floor"],
        "routed": routed,
        "holdout": holdout,
        "frontier_routed": frontier_routed,
        "cheap_failures_avoided": avoided,
        "cheap_sign_offs_forgone": forgone,
        "saved_per_sign_off": {
            "wall_seconds": _diff("wall_seconds_per_sign_off"),
            "tokens": _diff("tokens_per_sign_off"),
        },
    }


# ---- cross-install savings contribution (GRPH-2304, GRPH-P117) --------------------------------

#: The weekly savings rollup's field set: the week, the scorer as a hash of its name, the
#: cheap/frontier model pair, and per group (routed = `decider`, holdout) the raw sums. Never
#: a computed saving, an item, a path, a project or the scorer's name.
SAVINGS_CONTRIBUTION_KEYS = frozenset({
    "week", "scorer_hash",
    "cheap_model", "cheap_binary_version", "frontier_model", "frontier_binary_version",
    "routed_n", "routed_signed_off", "routed_wall_seconds", "routed_tokens",
    "holdout_n", "holdout_signed_off", "holdout_wall_seconds", "holdout_tokens",
})
#: What identifies one savings row: the week, the scorer and the model pair. A box's rows
#: are unique on it, and the hosted accept refuses a body that repeats one.
SAVINGS_ROW_KEY = ("week", "scorer_hash", "cheap_model", "cheap_binary_version",
                   "frontier_model", "frontier_binary_version")
_SAVINGS_PREFIX = {"decider": "routed", "holdout": "holdout"}
_TIERS = ("cheap", "frontier")


def scorer_hash(name: str) -> str:
    """sha256 of the scorer name. The name pins the coefficients (docs/tier-scorer.md), so a
    refit is a new hash; the holdout share is not part of the scorer and does not move it."""
    import hashlib

    return hashlib.sha256(name.encode()).hexdigest()


def _model_key(row: AttemptTelemetry) -> tuple[str, str]:
    """The `adapter:model` string and binary version a tier ran on, as the tier map keys a
    cell (docs/tier-scorer.md); the vendor stands in when no adapter was recorded."""
    adapter = row.adapter_launched or row.vendor or ""
    return f"{adapter}:{row.model or ''}", row.binary_version or ""


def savings_contribution_rows(db: Session, *, project_ids: list[str] | None = None,
                              window_days: int | None = None) -> list[dict]:
    """The weekly savings rollup a box contributes (GRPH-2304), `SAVINGS_CONTRIBUTION_KEYS`
    only. Every project on the box unless `project_ids` narrows it.

    One row per week (of the routed attempt's finish), scorer head and cheap/frontier model
    pair. The pair is the `adapter:model` string plus binary version each tier ran on, and a
    change to either starts a new row (PRD-41 D13's rule for capability cells): attempts are
    walked in finish order and the first one whose tier ran on a different model than the
    current row's opens the next row, carrying the other tier's model over. So a cheap model
    swapped mid-week splits that week in two.

    Per group the sums are the on-box figures' inputs: `n` first attempts, `signed_off` items
    that reached sign-off on any attempt, and wall seconds and tokens summed over every
    attempt on those items (bounces included, PRD-41 D16; an unreported figure adds 0).
    Attempts recorded before scorer heads were kept (`tier_head` null) carry no scorer and
    are not contributed.
    """
    window = WINDOW_DAYS if window_days is None else window_days
    since = _now() - timedelta(days=window)
    query = select(AttemptTelemetry).where(
        AttemptTelemetry.tier_source.in_(SAVINGS_GROUPS),
        AttemptTelemetry.tier_head.is_not(None),
        AttemptTelemetry.derived_at.is_not(None))
    if project_ids is not None:
        if not project_ids:
            return []
        query = query.where(AttemptTelemetry.project_id.in_(project_ids))
    firsts = [r for r in db.scalars(query).all()
              if r.tier_head and _aware(r.derived_at) >= since
              and (r.tier_requested or r.tier_declared) in _TIERS]
    item_ids = {r.item_id for r in firsts if r.item_id}
    by_item: dict[str, list] = {}
    if item_ids:
        for r in db.scalars(select(AttemptTelemetry).where(
                AttemptTelemetry.item_id.in_(item_ids),
                AttemptTelemetry.derived_at.is_not(None))).all():
            by_item.setdefault(r.item_id, []).append(r)

    firsts.sort(key=lambda r: (_aware(r.derived_at), r.id))
    current: dict[tuple, dict] = {}  # (week, head) -> the open row's tier -> model key
    rows: list[dict] = []
    open_row: dict[tuple, dict] = {}
    for r in firsts:
        week, head = week_of(r.derived_at), r.tier_head
        tier = r.tier_requested if r.tier_requested in _TIERS else r.tier_declared
        model = _model_key(r)
        pair = current.setdefault((week, head), {})
        row = open_row.get((week, head))
        if row is None or (pair.get(tier) is not None and pair[tier] != model):
            row = {"week": week, "scorer_hash": scorer_hash(head),
                   **{f"{p}_{k}": 0 for p in _SAVINGS_PREFIX.values()
                      for k in ("n", "signed_off", "wall_seconds", "tokens")}}
            rows.append(row)
            open_row[(week, head)] = row
        pair[tier] = model
        attempts = by_item.get(r.item_id) or [r]
        prefix = _SAVINGS_PREFIX[r.tier_source]
        row[f"{prefix}_n"] += 1
        if any(a.outcome == "signed_off" for a in attempts):
            row[f"{prefix}_signed_off"] += 1
        row[f"{prefix}_wall_seconds"] += sum(int(a.wall_seconds or 0) for a in attempts)
        row[f"{prefix}_tokens"] += sum(int(a.tokens_in or 0) + int(a.tokens_out or 0)
                                       for a in attempts)
        # The row's pair is whatever it ran on; a tier not yet seen in it stays "" until one
        # of its attempts lands, and is then filled in rather than opening a new row.
        row["_pair"] = dict(pair)
    # A walk that returns to an earlier pair (A, B, A) opens a row whose key repeats an
    # earlier one; fold it back in, so the rows are unique on SAVINGS_ROW_KEY as the hosted
    # accept requires.
    folded: dict[tuple, dict] = {}
    for row in rows:
        pair = row.pop("_pair")
        cheap = pair.get("cheap") or ("", "")
        frontier = pair.get("frontier") or ("", "")
        row.update(cheap_model=cheap[0], cheap_binary_version=cheap[1],
                   frontier_model=frontier[0], frontier_binary_version=frontier[1])
        key = tuple(row[k] for k in SAVINGS_ROW_KEY)
        if key in folded:
            for k in SAVINGS_CONTRIBUTION_KEYS - set(SAVINGS_ROW_KEY):
                folded[key][k] += row[k]
        else:
            folded[key] = row
    return list(folded.values())


def _coverage(db: Session, project_ids: list[str], cutoff: str) -> dict:
    """Attempts that derived to ≥1 leaf over attempts. The number the page shows so a
    rotting heuristic is a fact, not a silent reclassification (criterion 2)."""
    if not project_ids:
        return {"attempts": 0, "with_leaf": 0, "rate": None}
    rows = [r for r in db.scalars(select(AttemptTelemetry).where(
        AttemptTelemetry.project_id.in_(project_ids),
        AttemptTelemetry.derived_at.is_not(None))).all()
            if in_a_cell(r) and week_of(r.derived_at) >= cutoff]
    attempts = len(rows)
    # E1 is tagged on every finished attempt, so counting it as a leaf would make
    # coverage always 100% and hide a rotting work-shape heuristic (criterion 2).
    with_leaf = sum(1 for r in rows
                    if any(c in CAPABILITY_LEAVES and c != "E1" for c in _caps_of(r)))
    return {"attempts": attempts, "with_leaf": with_leaf,
            "rate": round(with_leaf / attempts, 3) if attempts else None}


def _shape(rows: list, *, window: int, versions: str, per_project: bool = False,
           facts: dict | None = None) -> dict:
    """Turn rollup rows into the page's cells. Shared by the project and org reads, because
    an org view that aggregated differently from the project view would be a second
    definition of the same number."""
    cells: dict[tuple, dict] = {}
    for row in rows:
        key = (row.vendor, row.model, row.binary_version, row.capability, row.size_band)
        cell = cells.setdefault(key, {
            "finished": 0, "signed_off": 0, "bounced": 0, "tokens_in": 0, "tokens_out": 0,
            "tokens_reported": 0, "signed_off_reported": 0,
            "sampling": {r: 0 for r in SAMPLED}, "series": [], "medians": [],
            "by_project": {}})
        if per_project:
            seen = cell["by_project"].setdefault(row.project_id,
                                                 {"finished": 0, "signed_off": 0})
            seen["finished"] += row.finished
            seen["signed_off"] += row.signed_off
            if row.protocol_passed is not None:
                seen["protocol_passed"] = seen.get("protocol_passed", 0) + row.protocol_passed
        cell["finished"] += row.finished
        cell["signed_off"] += row.signed_off
        if row.protocol_passed is not None:
            cell["protocol_passed"] = cell.get("protocol_passed", 0) + row.protocol_passed
        cell["bounced"] += row.bounced
        cell["tokens_in"] += row.tokens_in or 0
        cell["tokens_out"] += row.tokens_out or 0
        cell["tokens_reported"] += row.tokens_reported
        cell["signed_off_reported"] += row.signed_off_reported or 0
        for reason in SAMPLED:
            cell["sampling"][reason] += getattr(row, reason, 0) or 0
        if row.median_seconds is not None:
            cell["medians"].append(float(row.median_seconds))
        cell["series"].append({
            "week": row.week, **_score(row.finished, row.signed_off, row.protocol_passed),
            # Every point carries its own floor verdict. A thin week is drawn grey and left
            # unconnected rather than dropped, because dropping it would let a reader join two
            # solid points across a gap that was never measured.
            "median_seconds": row.median_seconds,
        })

    newest: dict[tuple, str] = {}
    previous: dict[tuple, str] = {}
    for (vendor, model, version, *_rest) in cells:
        pair = (vendor, model)
        seen = newest.get(pair)
        if seen is None or _version_key(version) > _version_key(seen):
            if seen is not None:
                previous[pair] = seen
            newest[pair] = version
        elif version != seen and (pair not in previous
                                  or _version_key(version) > _version_key(previous[pair])):
            previous[pair] = version
    versions_seen: dict[tuple, list[str]] = {}
    for (vendor, model, version, *_rest) in cells:
        versions_seen.setdefault((vendor, model), [])
        if version not in versions_seen[(vendor, model)]:
            versions_seen[(vendor, model)].append(version)

    leaves = []
    for key, cell in sorted(cells.items()):
        vendor, model, version, capability, band = key
        if versions == "current" and version != newest[(vendor, model)] and version != previous.get(
                (vendor, model)):
            continue
        leaf = {
            "key": dict(zip(CELL_KEYS, key)),
            **_score(cell["finished"], cell["signed_off"], cell.get("protocol_passed")),
            "bounced": cell["bounced"],
            "sampling": cell["sampling"],
            "skew": _skew(cell["sampling"]),
            "median_seconds": (int(_median(cell["medians"])) if cell["medians"] else None),
            "cost": _cost(cell["tokens_in"], cell["tokens_out"], cell["tokens_reported"],
                          cell["signed_off_reported"], cell["finished"]),
            "versions_seen": sorted(versions_seen[(vendor, model)], key=_version_key),
            "is_current_version": version == newest[(vendor, model)],
            "series": sorted(cell["series"], key=lambda p: p["week"]),
            "by_project": [{"project_id": pid, **counts}
                           for pid, counts in sorted(cell["by_project"].items())],
        }
        fact = (facts or {}).get(key)
        if fact is not None:
            _apply_fact(leaf, fact)
        leaves.append(leaf)
    out = _as_grid(leaves)
    groups = _vendor_groups(out)
    return {
        "window_days": window,
        "versions": versions,
        "floor": FLOOR,
        "skew_share": SKEW_SHARE,
        "generated_at": _now().isoformat(),
        "capability_set": capability_catalog(),
        "cells": out,
        # Named rather than left to be counted off a list the page may have filtered. A fleet
        # whose every cell is thin is the ordinary state of a small instance, and the page has
        # to be able to say so instead of looking empty.
        "below_floor_count": sum(1 for c in out if c["below_floor"]),
        # GRPH-2088: the grid's rows, one vendor group per company with its models beneath.
        "vendor_groups": groups,
    }


#: Display-only spellings `fleet.canonical_vendor` does not fold. `qwen` is the brand a child
#: reports for Alibaba's models; it is folded where the grid groups rows and nowhere else, so a
#: gate comparison never learns a company from it.
_DISPLAY_VENDOR = {"qwen": "alibaba"}

#: The row label for attempts whose vendor reported no model.
MODEL_NOT_REPORTED = "model not reported"


def display_vendor(vendor: str) -> str:
    """The vendor group a cell is shown under (GRPH-2088).

    `fleet.canonical_vendor` folds the adapter and brand spellings (`grok` → `xai`, `qwen-code`
    → `alibaba`). An empty vendor and `undeclared` stay as they are, apart from every company.
    The stored rollup key is untouched: guidance cards join on the raw spelling (GRPH-1090).
    """
    from app.services import fleet as fleet_svc

    folded = fleet_svc.canonical_vendor(vendor or "")
    if not isinstance(folded, str):
        return ""
    return _DISPLAY_VENDOR.get(folded.strip().lower(), folded)


def _group_of(cell: dict) -> dict:
    return {"vendor": display_vendor(cell["key"]["vendor"]), "model": cell["key"]["model"] or ""}


def _vendor_groups(cells: list[dict]) -> list[dict]:
    """Stamp each served cell with its display `group` and list the grid's vendor groups.

    One group per display vendor; beneath it one row per model, and one row labelled
    `model not reported` for the attempts that named a vendor and no model. The raw
    vendor:model pairs a row folds are kept as its `members`, so nothing is hidden.
    """
    groups: dict[str, dict[str, dict]] = {}
    for cell in cells:
        group = _group_of(cell)
        cell["group"] = group
        for leaf in cell.get("leaves") or []:
            leaf["group"] = dict(group)
        row = groups.setdefault(group["vendor"], {}).setdefault(group["model"], {
            "model": group["model"],
            "label": group["model"] or (MODEL_NOT_REPORTED if group["vendor"] else "unattributed"),
            "model_reported": bool(group["model"]),
            "runs": 0,
            "members": [],
        })
        member = {"vendor": cell["key"]["vendor"], "model": cell["key"]["model"]}
        if member not in row["members"]:
            row["members"].append(member)
        counted = cell.get("leaves") or [cell]
        # E1 sits on every finished attempt; summing it with the work cells would
        # double the runs the group shows.
        work = [c for c in counted if c["key"]["capability"] != "E1"]
        row["runs"] += sum(c["finished"] for c in work)
    out = []
    for vendor in sorted(groups, key=lambda v: (not v, v.lower())):
        rows = sorted(groups[vendor].values(), key=lambda r: (not r["model"], r["model"].lower()))
        for row in rows:
            row["members"].sort(key=lambda m: (m["vendor"], m["model"]))
        out.append({"vendor": vendor, "runs": sum(r["runs"] for r in rows), "rows": rows})
    return out


def _sum_sampling(members: list[dict]) -> dict:
    out = {r: 0 for r in SAMPLED}
    for m in members:
        for reason in SAMPLED:
            out[reason] += (m.get("sampling") or {}).get(reason, 0)
    return out


def _as_grid(leaves: list[dict]) -> list[dict]:
    """Family rollups with leaves nested. A leaf under the floor stays in the payload
    greyed; serving the rollup *as* the leaf is the criterion-3 sabotage."""
    groups: dict[tuple, list[dict]] = {}
    for cell in leaves:
        cap = cell["key"]["capability"]
        family = family_of(cap)
        key = (cell["key"]["vendor"], cell["key"]["model"], cell["key"]["binary_version"],
               family, cell["key"]["size_band"])
        groups.setdefault(key, []).append(cell)
    out: list[dict] = []
    for (vendor, model, version, family, band), members in sorted(groups.items()):
        if family == FAMILY_OTHER:
            cell = members[0]
            out.append({**cell, "kind": "other", "family": FAMILY_OTHER, "label": "other",
                        "leaves": []})
            continue
        # E1 overlaps every work leaf. In a mixed E family only E2/E3 contribute
        # to the work totals. When E1 stands alone, show its actual ticket verdicts.
        leaves_in_family = members
        members = [m for m in members if m["key"]["capability"] != "E1"] or members
        finished = sum(m["finished"] for m in members)
        signed_off = sum(m["signed_off"] for m in members)
        bounced = sum(m["bounced"] for m in members)
        sampling = _sum_sampling(members)
        series_by_week: dict[str, dict] = {}
        for m in members:
            for point in m["series"]:
                seen = series_by_week.setdefault(point["week"], {
                    "week": point["week"], "finished": 0, "signed_off": 0,
                    "median_seconds": point.get("median_seconds")})
                seen["finished"] += point["finished"]
                seen["signed_off"] += point["signed_off"]
        series = []
        for week, point in sorted(series_by_week.items()):
            series.append({
                **point,
                "rate": round(point["signed_off"] / point["finished"], 3) if point["finished"] else None,
                "below_floor": point["finished"] < FLOOR,
            })
        by_project: dict[str, dict] = {}
        for m in members:
            for row in m.get("by_project") or []:
                seen = by_project.setdefault(row["project_id"],
                                             {"finished": 0, "signed_off": 0})
                seen["finished"] += row["finished"]
                seen["signed_off"] += row["signed_off"]
        # Cost of a family with several leaves is on the leaves; a single-leaf family
        # can carry that leaf's cost without pretending the two are different numbers.
        cost = members[0]["cost"] if len(members) == 1 else {
            "comparable": False, "reported": 0, "finished": finished,
            "reason": "family rollup: cost is on the leaves"}
        family_row = {
            "kind": "family",
            "family": family,
            "label": "family rollup",
            "key": {"vendor": vendor, "model": model, "binary_version": version,
                    "capability": family, "size_band": band},
            "finished": finished,
            "signed_off": signed_off,
            "bounced": bounced,
            "rate": round(signed_off / finished, 3) if finished else None,
            "below_floor": finished < FLOOR,
            "sampling": sampling,
            "skew": _skew(sampling),
            "median_seconds": members[0]["median_seconds"] if len(members) == 1 else None,
            "cost": cost,
            "versions_seen": members[0]["versions_seen"],
            "is_current_version": members[0]["is_current_version"],
            "series": series,
            "by_project": [{"project_id": pid, **counts}
                           for pid, counts in sorted(by_project.items())],
            "leaves": [{**m, "kind": "leaf", "family": family,
                        "label": m["key"]["capability"]} for m in leaves_in_family],
        }
        if any("samples" in m for m in members):
            nat_f = sum((m.get("samples") or {}).get("natural", {}).get("finished", 0)
                        for m in members)
            nat_s = sum((m.get("samples") or {}).get("natural", {}).get("signed_off", 0)
                        for m in members)
            prb_f = sum((m.get("samples") or {}).get("probe", {}).get("finished", 0)
                        for m in members)
            prb_s = sum((m.get("samples") or {}).get("probe", {}).get("signed_off", 0)
                        for m in members)
            family_row["samples"] = {"natural": _side(nat_f, nat_s), "probe": _side(prb_f, prb_s)}
            family_row["finished"] = nat_f
            family_row["signed_off"] = nat_s
            family_row["rate"] = family_row["samples"]["natural"]["rate"]
            family_row["below_floor"] = nat_f < FLOOR
            family_row["utilization"] = members[0].get("utilization") if len(members) == 1 else {
                "tokens": cost,
                "turns": {"median": None, "budget_median": None, "reported": 0, "finished": nat_f,
                          "reason": "family rollup: turns are on the leaves"},
                "budget_hits": {"hits": 0, "reported": 0, "share": None,
                                "reason": "family rollup: budget hits are on the leaves"},
            }
            family_row["build_cost"] = members[0].get("build_cost", cost) if len(members) == 1 else {
                "comparable": False, "reported": 0, "finished": nat_f,
                "reason": "family rollup: cost is on the leaves"}
            family_row["review_cost"] = members[0].get("review_cost") if len(members) == 1 else {
                "comparable": False, "reported": 0, "finished": 0,
                "reason": "family rollup: review cost is on the leaves"}
        out.append(family_row)
    return out


# ---- recommendations: what a person has seen, and what a cell teaches (D7, D8) ---------------

#: PRD-16 calls this out on the shard; the Lessons page scores it like any other lesson.
LESSON_SOURCE = "harness-telemetry"


def _lesson_key(cell: dict) -> str:
    """The dedup key: the cell WITHOUT its binary version.

    A point release is not a new thing to learn, so 0.23.0 and 0.100.0 of one harness share a
    mark. Crossing the floor is an event in a cell's life, not a level it can re-enter.
    """
    k = cell["key"]
    return ":".join([k["vendor"], k["model"], k["capability"], k["size_band"]])


def marks_for(db: Session, *, user_id: str, scope: str, scope_id: str) -> dict[str, "RecommendationMark"]:
    from app.models import RecommendationMark

    rows = db.scalars(select(RecommendationMark).where(
        RecommendationMark.user_id == user_id,
        RecommendationMark.scope == scope,
        RecommendationMark.scope_id == scope_id)).all()
    return {r.card_key: r for r in rows}


def mark_card(db: Session, *, user_id: str, scope: str, scope_id: str, card_key: str,
              evidence_hash: str, action: str) -> "RecommendationMark":
    """Record that this person has seen this card at this evidence (D7).

    Accept and dismiss share the row deliberately. Both mean "stay quiet until the numbers
    move", and two tables would let one of them forget the hash rule — which is the half that
    makes an accepted recommendation come back when its evidence reverses.
    """
    from app.models import RecommendationMark

    if action not in ("accept", "dismiss"):
        raise AttemptRefused(f"unknown action {action!r}", status=422)
    row = db.scalar(select(RecommendationMark).where(
        RecommendationMark.user_id == user_id,
        RecommendationMark.scope == scope,
        RecommendationMark.scope_id == scope_id,
        RecommendationMark.card_key == card_key))
    if row is None:
        row = RecommendationMark(id=f"rm_{uuid.uuid4().hex[:12]}", user_id=user_id, scope=scope,
                                 scope_id=scope_id, card_key=card_key,
                                 evidence_hash=evidence_hash)
        db.add(row)
    row.evidence_hash = evidence_hash
    if action == "accept":
        row.accepted_at = _now()
        row.dismissed_at = None
    else:
        row.dismissed_at = _now()
        row.accepted_at = None
    db.flush()
    return row


def draft_lesson(db: Session, project_id: str, *, text: str, provenance: dict,
                 origin: str) -> str | None:
    """Write a lesson CANDIDATE into the PRD-16 review inbox. Never publishes.

    `auto_triage=False` on purpose: the scorer that publishes candidates on similarity has no
    business acting on a number this PRD produced, and "nothing is published by this PRD" is
    a claim that has to be enforced at the call rather than asserted in a docstring.
    """
    from app.services import memory as memory_svc

    try:
        shard = memory_svc.add_memory(
            db, text_body=text, scope="global", source=LESSON_SOURCE, project_id=project_id,
            status="candidate", origin=origin, auto_triage=False, fresh=False)
    except Exception:  # noqa: BLE001 — a lesson draft must never fail the read that produced it
        logger.exception("harness: lesson draft failed for %s", project_id)
        return None
    logger.info("harness: drafted lesson %s for %s (%s)", shard.id, project_id, provenance)
    return shard.id


def lessons_for_crossings(db: Session, project_id: str, report: dict) -> list[str]:
    """A cell crossing the floor for the first time drafts one candidate (D8).

    The mark is permanent, which is what makes "first" mean first: a cell that dips back under
    the floor and returns drafts nothing, a new binary version inherits the mark, and a
    rejected candidate does not come back the next night. A lesson that re-drafts itself after
    a human said no is nagging dressed as learning.
    """
    from app.models import HarnessLessonMark

    existing = {m.cell_key for m in db.scalars(select(HarnessLessonMark).where(
        HarnessLessonMark.project_id == project_id)).all()}
    drafted: list[str] = []
    for cell in report["cells"]:
        if cell["below_floor"] or cell["rate"] is None:
            continue
        key = _lesson_key(cell)
        if key in existing:
            continue
        k = cell["key"]
        runner = _runner_up_cell(report, cell)
        text = (f"For {k['capability']} items of size {k['size_band']} "
                f"in the last {report['window_days']} days, "
                f"{k['vendor']}:{k['model']} signed off {cell['signed_off']}/{cell['finished']}"
                + (f"; {_cell_label(runner)} signed off "
                   f"{runner['signed_off']}/{runner['finished']}." if runner else "."))
        shard_id = draft_lesson(db, project_id, text=text,
                                provenance={"cell": k, "why": "crossed the sample floor"},
                                origin="agent:harness-telemetry")
        db.add(HarnessLessonMark(id=f"hlm_{uuid.uuid4().hex[:12]}", project_id=project_id,
                                 cell_key=key, first_crossed_at=_now(), shard_id=shard_id))
        existing.add(key)
        if shard_id:
            drafted.append(shard_id)
    db.flush()
    return drafted


def _cell_label(cell: dict) -> str:
    return f"{cell['key']['vendor']}:{cell['key']['model']}"


def _runner_up_cell(report: dict, cell: dict) -> dict | None:
    """The best OTHER vendor:model measured in the same lane, tier, class and band.

    A lesson that named only the winner would be a recommendation without an alternative, and
    the reader could not tell whether the number was good or merely the only one there is.
    """
    k = cell["key"]
    rivals = [c for c in report["cells"]
              if c is not cell and not c["below_floor"] and c["rate"] is not None
              and (c["key"]["capability"], c["key"]["size_band"]) == (
                  k["capability"], k["size_band"])
              and _cell_label(c) != _cell_label(cell)]
    return max(rivals, key=lambda c: c["rate"]) if rivals else None


# ---- org scope and the platform overlay (D12, D13) --------------------------------------------

#: D13's floor, all three required before a platform cell is served. `k >= 3` alone is not
#: anonymity: three orgs where one holds most of the attempts is one org with two witnesses,
#: and a contributor who knows its own numbers exactly could subtract itself out of a small
#: average. The share cap and the banded counts are what answer that.
PLATFORM_MIN_ORGS = 3
PLATFORM_MIN_N = 20
PLATFORM_MAX_ORG_SHARE = 0.6
#: An org counts toward `orgs_contributing` only with this many of its own in the cell, so a
#: dominant pair cannot be laundered by a third org with one attempt.
PLATFORM_MIN_ORG_N = 5

#: `n` leaves the platform as a band, never a count. This is the part that matters: an org
#: knows its own contribution exactly, and an exact total would let it recover the rest.
_N_BANDS = ((20, 49, "20–49"), (50, 199, "50–199"), (200, None, "200+"))


def _band_n(n: int) -> str:
    for low, high, label in _N_BANDS:
        if n >= low and (high is None or n <= high):
            return label
    return f"<{PLATFORM_MIN_N}"


def org_projects(db: Session, org_id: str) -> list[str]:
    from app.models import Project

    return [p.id for p in db.scalars(select(Project).where(Project.org_id == org_id)).all()]


def org_report(db: Session, org_id: str, *, window_days: int | None = None,
               versions: str = "current", overlay: bool = True) -> dict:
    """The project view over an org's projects (D12).

    The same aggregation, the same floor, the same rules — an org view that summed differently
    would be a second definition of a number the project view already has. What it adds is
    `by_project` on every cell, because "which of our five projects is this?" is the question
    an org admin opens the page with.
    """
    projects = org_projects(db, org_id)
    for project_id in projects:
        roll_if_stale(db, project_id)
    window = WINDOW_DAYS if window_days is None else window_days
    cutoff = week_of(_now() - timedelta(days=window))
    rows = [r for r in db.scalars(select(HarnessRollup).where(
        HarnessRollup.project_id.in_(projects))).all() if r.week >= cutoff] if projects else []
    facts = cell_facts(db, projects, cutoff) if projects else {}
    out = _shape(rows, window=window, versions=versions, per_project=True, facts=facts)
    out["org_id"] = org_id
    out["scope"] = "org"
    out["projects"] = projects
    out["capability_set"] = capability_catalog()
    out["coverage"] = _coverage(db, projects, cutoff)
    out["review_cells"] = review_cells(db, projects)
    out["probe_suggestions"] = []
    out["unavailable"] = unavailable_rows(db, projects, cutoff)
    out["snapshot_at"] = latest_snapshot_at(db)
    out["surface"] = surface_svc.for_org()
    if overlay:
        attach_platform(db, out)
    return out


def _platform_key(cell_key: dict) -> tuple:
    return (cell_key["vendor"], cell_key["model"], cell_key["binary_version"],
            cell_key["capability"], cell_key["size_band"])


def attach_platform(db: Session, report_out: dict) -> None:
    """Hang the platform average on each cell that has one, or say why it does not.

    Self-hosted has no overlay at all and the payload says so rather than leaving a null for
    a reader to interpret as "no data yet". On the hosted service a cell is served only when
    all three of D13's conditions hold, and the refusal names which one failed — "fewer than
    three orgs contribute here" is actionable; "unavailable" is not.
    """
    from app.config import settings
    from app.models import PlatformRollup

    if not settings.hosted_mode:
        report_out["platform"] = None
        report_out["platform_reason"] = (
            "no platform average on a self-hosted instance: it is built from other "
            "organisations' rollups, and there are none here")
        return
    rows = db.scalars(select(PlatformRollup)).all()
    by_key: dict[tuple, dict] = {}
    for row in rows:
        passed = rollup_passed(row)
        if passed is None:
            continue
        key = (row.vendor, row.model, row.binary_version, row.capability, row.size_band)
        seen = by_key.setdefault(key, {"orgs": 0, "finished": 0, "passed": 0,
                                       "top_share": 0.0})
        seen["orgs"] = max(seen["orgs"], row.orgs_contributing)
        seen["finished"] += row.finished
        seen["passed"] += passed
        seen["top_share"] = max(seen["top_share"], row.top_org_share or 0.0)
    served = 0
    cells = []
    for cell in report_out["cells"]:
        cells.append(cell)
        cells.extend(cell.get("leaves") or [])
    for cell in cells:
        agg = by_key.get(_platform_key(cell["key"]))
        cell["platform"] = _platform_cell(agg)
        served += 1 if cell["platform"] and cell["platform"].get("rate") is not None else 0
    report_out["platform"] = {"cells_with_overlay": served,
                              "min_orgs": PLATFORM_MIN_ORGS, "min_n": PLATFORM_MIN_N,
                              "max_org_share": PLATFORM_MAX_ORG_SHARE}
    report_out["platform_reason"] = ""


def _platform_cell(agg: dict | None) -> dict | None:
    """Serve one platform cell or the floor it failed. `agg["passed"]` is `rollup_passed`
    summed: protocol passes for E1, ticket sign-offs for every other cell."""
    if agg is None:
        return None
    if agg["orgs"] < PLATFORM_MIN_ORGS:
        return {"rate": None, "reason": "no platform average: fewer than three organisations "
                                        "contribute here"}
    if agg["finished"] < PLATFORM_MIN_N:
        return {"rate": None, "reason": f"no platform average: fewer than {PLATFORM_MIN_N} "
                                        "attempts behind it"}
    if agg["top_share"] > PLATFORM_MAX_ORG_SHARE:
        return {"rate": None, "reason": "no platform average: one organisation holds most of "
                                        "the attempts, so an average would be about them"}
    return {"rate": round(agg["passed"] / agg["finished"], 2),
            "n": _band_n(agg["finished"]), "orgs": agg["orgs"]}


def platform_roll(db: Session) -> int:
    """Recompute `platform_rollups` from the orgs that opted in (D13). Returns rows written.

    Contribution is the ROLLUP, never a raw row and never an org id: what crosses the tenancy
    boundary is a count per cell per week, and even the count leaves as a band at read time.
    An org that has opted out is simply not in the input, which is why turning the toggle off
    and recomputing is the whole of the purge — there is nothing of theirs left to delete.
    """
    from app.models import Organization, PlatformContributionCell, PlatformRollup, Project

    orgs = [o.id for o in db.scalars(select(Organization).where(
        Organization.telemetry_share.is_(True))).all()]
    projects: dict[str, str] = {}
    if orgs:
        for project in db.scalars(select(Project).where(Project.org_id.in_(orgs))).all():
            projects[project.id] = project.org_id
    buckets: dict[tuple, dict] = {}
    if projects:
        for row in db.scalars(select(HarnessRollup).where(
                HarnessRollup.project_id.in_(list(projects)))).all():
            # An E1 row rolled before protocol passes were stored holds failures only.
            # It stays out whole until its project re-rolls (GRPH-3686).
            if row.capability == "E1" and row.protocol_passed is None:
                continue
            key = (row.week, row.vendor, row.model, row.binary_version, row.capability,
                   row.size_band)
            cell = buckets.setdefault(key, {"per_org": {}})
            org = projects[row.project_id]
            seen = cell["per_org"].setdefault(
                org, {"finished": 0, "signed_off": 0, "protocol_passed": 0})
            # Natural only: probe traffic is a labelled sample, not an org's production
            # mix (S3 residual / S4 org re-key).
            natural = row.finished - (getattr(row, "probe", 0) or 0)
            seen["finished"] += max(natural, 0)
            seen["signed_off"] += min(row.signed_off, max(natural, 0))
            seen["protocol_passed"] += min(row.protocol_passed or 0, max(natural, 0))
    for row in db.scalars(select(PlatformContributionCell)).all():
        # The D11 field set carries ticket sign-offs and no protocol passes, so a
        # contributed E1 cell cannot be scored. Left out, never read as sign-off.
        if row.capability == "E1":
            continue
        key = (row.week, row.vendor, row.model, row.binary_version, row.capability,
               row.size_band)
        cell = buckets.setdefault(key, {"per_org": {}})
        org = f"instance:{row.instance_id}"
        seen = cell["per_org"].setdefault(
            org, {"finished": 0, "signed_off": 0, "protocol_passed": 0})
        natural = row.finished - (getattr(row, "probe", 0) or 0)
        seen["finished"] += max(natural, 0)
        seen["signed_off"] += min(row.signed_off, max(natural, 0))

    for old in db.scalars(select(PlatformRollup)).all():
        db.delete(old)
    db.flush()
    written = 0
    now = _now()
    for key, cell in buckets.items():
        # An org with too few of its own in this cell does not COUNT as a contributor, but its
        # attempts still sum: it is real work, and dropping it would bias the average toward
        # whoever runs the most. What it may not do is make a two-org cell look like three.
        counting = {o: v for o, v in cell["per_org"].items()
                    if v["finished"] >= PLATFORM_MIN_ORG_N}
        finished = sum(v["finished"] for v in cell["per_org"].values())
        signed_off = sum(v["signed_off"] for v in cell["per_org"].values())
        top = max((v["finished"] for v in cell["per_org"].values()), default=0)
        week, vendor, model, version, capability, band = key
        protocol_passed = (sum(v["protocol_passed"] for v in cell["per_org"].values())
                           if capability == "E1" else None)
        db.add(PlatformRollup(
            week=week, vendor=vendor, model=model, binary_version=version,
            capability=capability, size_band=band,
            orgs_contributing=len(counting), finished=finished, signed_off=signed_off,
            protocol_passed=protocol_passed,
            top_org_share=(top / finished) if finished else None, rolled_at=now))
        written += 1
    db.flush()
    # PRD-P63 D8: library-rule effect rolls on the same machinery and the same opt-in, so an
    # opt-out purges it in the same call.
    from app.services import rule_measure

    rule_measure.platform_roll(db)
    return written


# ---- PRD-41 S3: sampling split, utilization, review checks, probes --------------------------

def _is_bug_item(item) -> bool:
    tags = [t.strip().lower() for t in (getattr(item, "tags", None) or []) if isinstance(t, str)]
    return "bug" in tags


def _is_not_a_bug(item) -> bool:
    tags = [t.strip().lower().replace("_", "-") for t in (getattr(item, "tags", None) or [])
            if isinstance(t, str)]
    return "not-a-bug" in tags


def _touch_overlap(a, b) -> bool:
    # `file::symbol` touchpoints overlap on the file; whether the function matches is
    # `_bug_tied`'s question (GRPH-3705).
    left = {_norm_path(p).partition("::")[0] for p in (a or []) if isinstance(p, str) and p.strip()}
    right = {_norm_path(p).partition("::")[0] for p in (b or []) if isinstance(p, str) and p.strip()}
    return bool(left & right)


def _symbols(touchpoints) -> set[tuple[str, str]]:
    """`file::symbol` touchpoints (the code graph's node paths) as (file, symbol) pairs."""
    out = set()
    for p in touchpoints or []:
        if isinstance(p, str) and "::" in p:
            f, _, sym = _norm_path(p).partition("::")
            if f and sym.strip():
                out.add((f, sym.strip()))
    return out


_BLAME_BEFORE = (r"(?:caused|broken|regressed|introduced)\s+by|introduced\s+in|regression\s+(?:from|in|of)"
                 r"|regressed\s+in")
_BLAME_AFTER = r"(?:broke|breaks|regressed|caused)"


def _names_item(bug, item_id: str) -> bool:
    """The bug's text blames the ticket ("caused by GRPH-1", "GRPH-1 broke"): a plain
    mention (a table row, "GRPH-1 depends on GRPH-2") is not blame (GRPH-3705)."""
    text = f"{getattr(bug, 'title', '') or ''}\n{getattr(bug, 'description', '') or ''}"
    ident = rf"(?<![\w-]){re.escape(item_id)}(?![\w])"
    return (re.search(rf"(?:{_BLAME_BEFORE})[\s:,(]*{ident}", text, re.IGNORECASE) is not None
            or re.search(rf"{ident}[\s)]*(?:{_BLAME_AFTER})\b", text, re.IGNORECASE) is not None)


def _bug_links(db: Session, project_id: str, bug_ids=None) -> dict[str, set[str]]:
    """item id -> ids joined to it by a found_during / fixes link. One query."""
    from app.models import Link

    stmt = select(Link.a, Link.b).where(
        Link.project_id == project_id, Link.type.in_(("found_during", "fixes")))
    if bug_ids is not None:
        stmt = stmt.where(Link.a.in_(bug_ids) | Link.b.in_(bug_ids))
    out: dict[str, set[str]] = {}
    for x, y in db.execute(stmt).all():
        out.setdefault(x, set()).add(y)
        out.setdefault(y, set()).add(x)
    return out


def _bug_tied(item, bug, linked: set[str] | None = None) -> bool:
    """GRPH-3705: a later bug counts against a sign-off only when it is tied to that work.

    Tied = the bug names the ticket as its cause (a found_during / fixes link, or text
    like "caused by GRPH-1"), or its fix changes the same function (a shared
    `file::symbol` touchpoint). Sharing a file is not enough: that is "not known".
    `linked` is the bug's link neighbours, read once by the caller.
    """
    if linked and item.id in linked:
        return True
    if _names_item(bug, item.id):
        return True
    return bool(_symbols(item.touchpoints) & _symbols(bug.touchpoints))


def _red_sabotage(item) -> bool:
    for ev in getattr(item, "evidence", None) or []:
        if isinstance(ev, dict) and ev.get("kind") == "sabotage" and int(ev.get("tests_failed") or 0) >= 1:
            return True
    return False


def _suite_green_on(item, head: str | None) -> bool:
    """CI green on THIS head. No head is not a match — criterion 6 is same-head."""
    from app.services import items as items_svc

    if not head:
        return False
    for att in items_svc.attestation_receipts(getattr(item, "evidence", None)):
        if att.get("commit") != head:
            continue
        for pred in att.get("predicates") or []:
            if isinstance(pred, dict) and pred.get("name") == "suite_green" and pred.get("passed") is True:
                return True
    return False


def _reviewer_declared(db: Session, agent_id: str | None) -> tuple[str, str]:
    from app.models import Agent
    from app.services.delegation import UNDECLARED

    agent = db.get(Agent, agent_id) if agent_id else None
    caps = (agent.capabilities or {}) if agent is not None else {}
    vendor = caps.get("vendor") if isinstance(caps.get("vendor"), str) and caps.get("vendor") else UNDECLARED
    model = caps.get("model") if isinstance(caps.get("model"), str) and caps.get("model") else (
        "" if vendor != UNDECLARED else UNDECLARED)
    return vendor, model


def _apply_fact(leaf: dict, fact: dict) -> None:
    """Overwrite the pooled totals with the natural side; keep probe beside it, never summed."""
    natural = fact["natural"]
    probe = fact["probe"]
    # The number on the cell is the natural rate. Summing the two is criterion 8's sabotage.
    score = _score(natural["finished"], natural["signed_off"], natural.get("protocol_passed"))
    leaf.update(score)
    leaf["samples"] = {
        "natural": {"n": natural["finished"], **score},
        "probe": _side(probe["finished"], probe["signed_off"], probe.get("protocol_passed")),
    }
    leaf["utilization"] = fact["utilization"]
    leaf["build_cost"] = fact["build_cost"]
    leaf["review_cost"] = fact["review_cost"]
    leaf["cost"] = fact["build_cost"]


def cell_facts(db: Session, project_ids: list[str], cutoff: str) -> dict[tuple, dict]:
    """Natural vs probe, utilization, build vs review cost — from raw rows, per cell.

    Rollups pool sampling into one finished count. The page must not. Computing the split
    here, from the attempts, is what keeps a probe n and a natural n from becoming one
    rate (criterion 8).
    """
    if not project_ids:
        return {}
    rows = [r for r in db.scalars(select(AttemptTelemetry).where(
        AttemptTelemetry.project_id.in_(project_ids),
        AttemptTelemetry.derived_at.is_not(None))).all()
            if week_of(r.derived_at) >= cutoff]
    facts: dict[tuple, dict] = {}
    for row in rows:
        side = "probe" if row.sampled == "probe" else "natural"
        for key in _cell_keys_of(row):
            cell = facts.setdefault(key, {
                "natural": {"finished": 0, "signed_off": 0, "tokens_in": 0, "tokens_out": 0,
                            "tokens_reported": 0, "signed_off_reported": 0},
                "probe": {"finished": 0, "signed_off": 0, "tokens_in": 0, "tokens_out": 0,
                          "tokens_reported": 0, "signed_off_reported": 0},
                "turns": [], "budgets": [], "turns_reported": 0,
                "budget_hits": 0, "exit_reported": 0,
            })
            _count_attempt(cell[side], key[3], row)
            if side == "natural":
                if row.turns_used is not None:
                    cell["turns"].append(float(row.turns_used))
                    cell["turns_reported"] += 1
                    if row.turn_budget is not None:
                        cell["budgets"].append(float(row.turn_budget))
                if row.exit_meaning is not None:
                    cell["exit_reported"] += 1
                    if _is_budget_hit(row.exit_meaning):
                        cell["budget_hits"] += 1
    review_costs = _review_costs_by_work_cap(db, project_ids)
    for key, cell in facts.items():
        nat, probe = cell["natural"], cell["probe"]
        turns_med = int(_median(cell["turns"])) if cell["turns"] else None
        budget_med = int(_median(cell["budgets"])) if cell["budgets"] else None
        hits = cell["budget_hits"]
        exit_n = cell["exit_reported"]
        if not cell["turns_reported"]:
            turns = {"median": None, "budget_median": None, "reported": 0,
                     "finished": nat["finished"],
                     "reason": f"not comparable: 0 of {nat['finished']} attempts reported turns"}
        else:
            turns = {"median": turns_med, "budget_median": budget_med,
                     "reported": cell["turns_reported"], "finished": nat["finished"],
                     "reason": None}
        if not exit_n:
            budget = {"hits": 0, "reported": 0, "share": None,
                      "reason": f"not comparable: 0 of {nat['finished']} attempts reported an exit"}
        else:
            budget = {"hits": hits, "reported": exit_n,
                      "share": round(hits / exit_n, 3), "reason": None}
        build = _cost(nat["tokens_in"], nat["tokens_out"], nat["tokens_reported"],
                      nat["signed_off_reported"], nat["finished"])
        cap = key[3]
        review = review_costs.get((key[0], key[1], cap, key[4])) or {
            "comparable": False, "reported": 0, "finished": 0,
            "reason": "no checked reviews for this capability"}
        cell["utilization"] = {"tokens": build, "turns": turns, "budget_hits": budget}
        cell["build_cost"] = build
        cell["review_cost"] = review
    return facts


def _review_costs_by_work_cap(db: Session, project_ids: list[str]) -> dict[tuple, dict]:
    """Reviewer tokens keyed on the WORK's capability, never summed with build cost."""
    from app.models import HarnessReviewCheck

    if not project_ids:
        return {}
    checks = db.scalars(select(HarnessReviewCheck).where(
        HarnessReviewCheck.project_id.in_(project_ids),
        HarnessReviewCheck.kind != "withdrawn")).all()
    if not checks:
        return {}
    # Reviewer attempts are not their own telemetry rows. Cost of review is therefore
    # "not reported" until a later slice posts reviewer tokens; the two numbers still
    # exist as two numbers, which is the load-bearing claim (criterion 17).
    out: dict[tuple, dict] = {}
    for check in checks:
        for cap in (check.capabilities or []):
            key = (check.reviewer_vendor or "", check.reviewer_model or "", cap,
                   check.size_band or "")
            seen = out.setdefault(key, {"finished": 0})
            seen["finished"] += 1
    return {k: {"comparable": False, "reported": 0, "finished": v["finished"],
                "reason": f"not comparable: 0 of {v['finished']} reviews reported tokens"}
            for k, v in out.items()}


def contribution_row(rollup) -> dict:
    """D11 field set plus the probe sampling count. Criterion 31's key-set."""
    return {
        "capability": rollup.capability,
        "size_band": rollup.size_band,
        "vendor": rollup.vendor,
        "model": rollup.model,
        "binary_version": rollup.binary_version,
        "week": rollup.week,
        "finished": rollup.finished,
        "signed_off": rollup.signed_off,
        "first_choice": rollup.first_choice,
        "fallback": rollup.fallback,
        "explicit": rollup.explicit,
        "unknown": rollup.unknown,
        "probe": getattr(rollup, "probe", 0) or 0,
    }


def contribution_rows_for(db: Session, project_id: str) -> list[dict]:
    rows = db.scalars(select(HarnessRollup).where(
        HarnessRollup.project_id == project_id)).all()
    return [contribution_row(r) for r in rows]


def contribution_rows_for_instance(db: Session) -> list[dict]:
    """Every project's rollups, D11 field set only. The self-hosted POST body."""
    rows = db.scalars(select(HarnessRollup)).all()
    return [contribution_row(r) for r in rows]


def _model_hash(vendor: str, model: str) -> str:
    import hashlib
    import hmac

    from app.config import settings

    secret = (settings.jwt_secret or "graphban").encode()
    return hmac.new(secret, f"{vendor}\0{model}".encode(), hashlib.sha256).hexdigest()[:32]


def _sighting_count(db: Session, vendor: str, model_hash: str) -> int:
    from app.models import PlatformModelSighting

    return len(db.scalars(select(PlatformModelSighting).where(
        PlatformModelSighting.vendor == vendor,
        PlatformModelSighting.model_hash == model_hash)).all())


def _record_sighting(db: Session, instance_id: str, vendor: str, model: str,
                     model_hash: str) -> None:
    from app.models import PlatformModelSighting

    single_row.get_or_insert(
        db, PlatformModelSighting,
        {"vendor": vendor, "model_hash": model_hash, "instance_id": instance_id},
        model_plain=model, first_seen_at=_now())


def accept_contributions(db: Session, instance_id: str, rows: list[dict], *,
                         snapshot_version_seen: str = "",
                         opted_out: bool = False,
                         savings_rows: list[dict] | None = None) -> dict:
    """Hosted accept of a self-hosted instance's rollups (D11, criterion 12, 29).

    The payload is the D11 key set and nothing else. A model string seen from fewer
    than three instances is stored as `other` under its vendor; the third un-redacts
    forward only. Opting out drops this instance's cells and recomputes.
    """
    from app.models import PlatformContribution, PlatformContributionCell

    savings_rows = list(savings_rows or [])
    # Validated before anything is replaced: a refused body leaves the last accept standing.
    for raw in savings_rows:
        if not isinstance(raw, dict) or set(raw) != SAVINGS_CONTRIBUTION_KEYS:
            raise AttemptRefused(
                "savings rows must be exactly the savings rollup field set", status=422)
    keys = [tuple(str(raw[k] or "") for k in SAVINGS_ROW_KEY) for raw in savings_rows]
    if len(set(keys)) != len(keys):
        raise AttemptRefused(
            "savings rows must be unique on week, scorer and model pair", status=422)
    if opted_out or (not rows and not savings_rows):
        for old in db.scalars(select(PlatformContributionCell).where(
                PlatformContributionCell.instance_id == instance_id)).all():
            db.delete(old)
        _replace_savings_cells(db, instance_id, [])
        db.add(PlatformContribution(
            id=f"pc_{uuid.uuid4().hex[:12]}", instance_id=instance_id,
            received_at=_now(), row_count=0, snapshot_version_seen=snapshot_version_seen,
            opted_out=True, floors={"cleared": False, "reason": "opted out"},
            redacted_models=0))
        db.flush()
        written = platform_roll(db)
        snap = publish_snapshot(db)
        return {"accepted": 0, "redacted_models": 0, "opted_out": True,
                "platform_cells": written, "snapshot_at": snap.get("snapshot_at"),
                "floors": {"cleared": False, "reason": "opted out"}}

    redacted = 0
    stored = 0
    for old in db.scalars(select(PlatformContributionCell).where(
            PlatformContributionCell.instance_id == instance_id)).all():
        db.delete(old)
    db.flush()
    now = _now()
    for raw in rows:
        if not isinstance(raw, dict) or set(raw) != CONTRIBUTION_KEYS:
            raise AttemptRefused(
                "contribution rows must be exactly the D11 field set", status=422)
        vendor = str(raw["vendor"] or "")
        model = str(raw["model"] or "")
        model_hash = _model_hash(vendor, model)
        _record_sighting(db, instance_id, vendor, model, model_hash)
        count = _sighting_count(db, vendor, model_hash)
        stored_model = model if count >= PLATFORM_MIN_ORGS else "other"
        if stored_model == "other":
            redacted += 1
        db.merge(PlatformContributionCell(
            instance_id=instance_id, week=str(raw["week"]), vendor=vendor,
            model=stored_model, binary_version=str(raw["binary_version"] or ""),
            capability=str(raw["capability"]), size_band=str(raw["size_band"]),
            model_hash=model_hash, finished=int(raw["finished"] or 0),
            signed_off=int(raw["signed_off"] or 0),
            first_choice=int(raw.get("first_choice") or 0),
            fallback=int(raw.get("fallback") or 0),
            explicit=int(raw.get("explicit") or 0),
            unknown=int(raw.get("unknown") or 0),
            probe=int(raw.get("probe") or 0), received_at=now))
        stored += 1
    db.flush()
    _replace_savings_cells(db, instance_id, savings_rows)
    written = platform_roll(db)
    snap = publish_snapshot(db)
    floors = snapshot_floors(db)
    db.add(PlatformContribution(
        id=f"pc_{uuid.uuid4().hex[:12]}", instance_id=instance_id,
        received_at=now, row_count=stored, snapshot_version_seen=snapshot_version_seen,
        opted_out=False, floors=floors, redacted_models=redacted))
    db.flush()
    return {"accepted": stored, "redacted_models": redacted, "opted_out": False,
            "platform_cells": written, "snapshot_at": snap.get("snapshot_at"),
            "floors": floors, "savings_accepted": len(savings_rows)}


def _replace_savings_cells(db: Session, instance_id: str, rows: list[dict]) -> None:
    """A box's savings rows, replaced whole by each accept (none on an opt-out)."""
    from app.models import PlatformSavingsCell

    for old in db.scalars(select(PlatformSavingsCell).where(
            PlatformSavingsCell.instance_id == instance_id)).all():
        db.delete(old)
    db.flush()
    now = _now()
    for raw in rows:
        db.merge(PlatformSavingsCell(
            instance_id=instance_id, received_at=now,
            **{k: (str(raw[k] or "") if k in _SAVINGS_TEXT_KEYS else max(int(raw[k] or 0), 0))
               for k in SAVINGS_CONTRIBUTION_KEYS}))
    db.flush()


_SAVINGS_TEXT_KEYS = frozenset({"week", "scorer_hash", "cheap_model", "cheap_binary_version",
                                "frontier_model", "frontier_binary_version"})


def savings_aggregate(db: Session) -> dict:
    """The published cross-install savings figure (GRPH-2304), or why there is none.

    Contributors are each opted-in self-hosted box (one independent contributor per box,
    like the capability rollups) and, on the hosted service, each opted-in org. There is no
    cross-box dedup: two boxes run by one company are two contributors, and the payload says
    so. PRD-38 D13's floors are evaluated per week: a week enters the figure only with at
    least three contributors that have `n >= PLATFORM_MIN_ORG_N` of their own that week,
    week `n >= PLATFORM_MIN_N`, and no contributor above `PLATFORM_MAX_ORG_SHARE` of it
    (exactly 60% passes). The figure pools the weeks that pass; the rest are withheld and
    counted. `n` is first attempts, both groups together, and leaves as a band.
    """
    from app.models import Organization, PlatformSavingsCell, Project

    per: dict[str, list[dict]] = {}
    for cell in db.scalars(select(PlatformSavingsCell)).all():
        per.setdefault(f"instance:{cell.instance_id}", []).append(
            {k: getattr(cell, k) for k in SAVINGS_CONTRIBUTION_KEYS})
    for org in db.scalars(select(Organization).where(
            Organization.telemetry_share.is_(True))).all():
        projects = [p.id for p in db.scalars(select(Project).where(
            Project.org_id == org.id)).all()]
        rows = savings_contribution_rows(db, project_ids=projects)
        if rows:
            per.setdefault(f"org:{org.id}", []).extend(rows)

    def _n(rows: list[dict]) -> int:
        return sum(int(r["routed_n"]) + int(r["holdout_n"]) for r in rows)

    floors = {"min_contributors": PLATFORM_MIN_ORGS, "min_n": PLATFORM_MIN_N,
              "max_contributor_share": PLATFORM_MAX_ORG_SHARE,
              "min_contributor_n": PLATFORM_MIN_ORG_N, "per": "week"}
    dedup = ("each contributing box is one contributor; no cross-box dedup is attempted, "
             "so two boxes run by one organisation count twice")

    # The floors are evaluated per week (GRPH-2304): a contributor counts toward the three
    # only with n >= PLATFORM_MIN_ORG_N of its own THAT week, and one with no attempts that
    # week does not count. Only weeks that clear all three floors enter the figure.
    by_week: dict[str, dict[str, list[dict]]] = {}
    for c, crow in per.items():
        for r in crow:
            by_week.setdefault(str(r["week"]), {}).setdefault(c, []).append(r)
    passing: dict[str, dict[str, list[dict]]] = {}
    reasons: list[str] = []
    for week, contribs in sorted(by_week.items()):
        per_n = {c: _n(rs) for c, rs in contribs.items()}
        wn = sum(per_n.values())
        counting_w = [c for c, v in per_n.items() if v >= PLATFORM_MIN_ORG_N]
        top = max(per_n.values(), default=0)
        if len(counting_w) < PLATFORM_MIN_ORGS:
            reasons.append("fewer than three contributors with enough attempts of their own")
        elif wn < PLATFORM_MIN_N:
            reasons.append(f"fewer than {PLATFORM_MIN_N} attempts behind it")
        elif wn and top / wn > PLATFORM_MAX_ORG_SHARE:
            reasons.append("one contributor holds most of the attempts, so a figure would "
                           "be about them")
        else:
            passing[week] = contribs
    if not passing:
        reason = (reasons[-1] if reasons else
                  "fewer than three contributors with enough attempts of their own")
        return {"figure": None, "reason": f"no week clears the floors: {reason}",
                "floors": floors, "dedup": dedup}
    counting = sorted({c for contribs in passing.values() for c, rs in contribs.items()
                       if _n(rs) >= PLATFORM_MIN_ORG_N})
    n = sum(_n(rs) for contribs in passing.values() for rs in contribs.values())
    rows = [r for contribs in passing.values() for rs in contribs.values() for r in rs]
    groups = {}
    for prefix in _SAVINGS_PREFIX.values():
        gn = sum(int(r[f"{prefix}_n"]) for r in rows)
        signed = sum(int(r[f"{prefix}_signed_off"]) for r in rows)
        wall = sum(int(r[f"{prefix}_wall_seconds"]) for r in rows)
        tokens = sum(int(r[f"{prefix}_tokens"]) for r in rows)
        groups[prefix] = {
            "n": _band_n(gn),
            "sign_off_rate": round(signed / gn, 2) if gn else None,
            "wall_seconds_per_sign_off": round(wall / signed, 1) if signed else None,
            "tokens_per_sign_off": round(tokens / signed, 1) if signed else None,
        }

    def _diff(key: str):
        a, b = groups["holdout"][key], groups["routed"][key]
        return None if a is None or b is None else round(a - b, 1)

    weeks = sorted(passing)
    return {
        "figure": {
            "contributors": len(counting),
            "n": _band_n(n),
            "weeks": [weeks[0], weeks[-1]] if weeks else [],
            "weeks_published": len(weeks),
            "weeks_withheld": len(by_week) - len(weeks),
            "scorers": len({r["scorer_hash"] for r in rows}),
            "routed": groups["routed"],
            "holdout": groups["holdout"],
            # Holdout minus routed: positive is what routing saved per signed-off item.
            "saved_per_sign_off": {"wall_seconds": _diff("wall_seconds_per_sign_off"),
                                   "tokens": _diff("tokens_per_sign_off")},
        },
        "reason": "",
        "floors": floors,
        "dedup": dedup,
    }


def snapshot_floors(db: Session) -> dict:
    """Whether the served overlay currently clears D13's three floors, as a page fact."""
    from app.models import PlatformRollup

    rows = db.scalars(select(PlatformRollup)).all()
    if not rows:
        return {"cleared": False, "orgs": 0, "n": 0, "top_org_share": None,
                "reason": "no platform cells"}
    orgs = max((r.orgs_contributing or 0) for r in rows)
    n = sum(r.finished for r in rows)
    top = max((r.top_org_share or 0.0) for r in rows)
    cleared = (orgs >= PLATFORM_MIN_ORGS and n >= PLATFORM_MIN_N
               and top <= PLATFORM_MAX_ORG_SHARE)
    reason = ""
    if orgs < PLATFORM_MIN_ORGS:
        reason = "fewer than three organisations contribute"
    elif n < PLATFORM_MIN_N:
        reason = f"fewer than {PLATFORM_MIN_N} attempts"
    elif top > PLATFORM_MAX_ORG_SHARE:
        reason = "one organisation holds most of the attempts"
    return {"cleared": cleared, "orgs": orgs, "n_band": _band_n(n),
            "top_org_share": round(top, 3), "reason": reason}


def _snapshot_payload(db: Session) -> dict:
    """The served aggregate, n as a band, no identifier."""
    from app.models import PlatformRollup

    rows = db.scalars(select(PlatformRollup)).all()
    cells = []
    for row in rows:
        passed = rollup_passed(row)
        if passed is None:
            continue
        agg = {"orgs": row.orgs_contributing, "finished": row.finished,
               "passed": passed, "top_share": row.top_org_share or 0.0}
        served = _platform_cell(agg)
        if not served or served.get("rate") is None:
            continue
        cells.append({
            "vendor": row.vendor, "model": row.model,
            "binary_version": row.binary_version, "capability": row.capability,
            "size_band": row.size_band, "week": row.week,
            "rate": served["rate"], "n": served["n"],
        })
    return {"snapshot_at": _now().date().isoformat(), "cells": cells,
            "cell_count": len(cells), "savings": savings_aggregate(db),
            "roll_version": ROLL_VERSION}


def _snapshot_cells(snapshot: dict) -> list:
    """A snapshot's cells in today's meaning.

    A snapshot published before `ROLL_VERSION` 3 carries no `roll_version`, and its E1
    cells are ticket sign-off over failed attempts. Those are dropped instead of being
    read as protocol compliance (GRPH-3686). Every other cell means what it always did.
    """
    cells = [c for c in (snapshot.get("cells") or []) if isinstance(c, dict)]
    try:
        version = int(snapshot.get("roll_version") or 1)
    except (TypeError, ValueError):
        version = 1
    if version >= ROLL_VERSION:
        return cells
    return [c for c in cells if c.get("capability") != "E1"]


def publish_snapshot(db: Session) -> dict:
    """Store the nightly capability snapshot."""
    from app.models import CapabilitySnapshot

    snapshot = _snapshot_payload(db)
    existing, _ = single_row.get_or_insert(
        db, CapabilitySnapshot, {"snapshot_at": snapshot["snapshot_at"]})
    existing.payload = {k: v for k, v in snapshot.items() if k != "cell_count"}
    existing.cell_count = snapshot["cell_count"]
    existing.published_at = _now()
    db.flush()
    return snapshot


def latest_snapshot_at(db: Session) -> str | None:
    from app.models import CapabilityPrior, CapabilitySnapshot

    snap = db.scalars(select(CapabilitySnapshot).order_by(
        CapabilitySnapshot.snapshot_at.desc())).first()
    if snap is not None:
        return snap.snapshot_at
    prior = db.scalars(select(CapabilityPrior)).first()
    return prior.snapshot_at if prior is not None else None


def served_snapshot(db: Session) -> dict:
    """GET /api/platform/snapshot. n as a band, no identifier."""
    from app.models import CapabilitySnapshot

    snap = db.scalars(select(CapabilitySnapshot).order_by(
        CapabilitySnapshot.snapshot_at.desc())).first()
    if snap is None:
        return _snapshot_payload(db)
    payload = snap.payload if isinstance(snap.payload, dict) else {}
    cells = _snapshot_cells(payload)
    return {"snapshot_at": snap.snapshot_at,
            "cells": cells,
            "cell_count": len(cells),
            "savings": payload.get("savings") or savings_aggregate(db),
            "roll_version": ROLL_VERSION}


def replace_priors(db: Session, snapshot: dict) -> int:
    """Replace capability_priors whole from a fetched snapshot (D12)."""
    from app.models import CapabilityPrior

    for old in db.scalars(select(CapabilityPrior)).all():
        db.delete(old)
    db.flush()
    stamp = str(snapshot.get("snapshot_at") or "")
    written = 0
    for cell in _snapshot_cells(snapshot):
        db.add(CapabilityPrior(
            vendor=str(cell.get("vendor") or ""),
            model=str(cell.get("model") or ""),
            binary_version=str(cell.get("binary_version") or ""),
            capability=str(cell.get("capability") or ""),
            size_band=str(cell.get("size_band") or ""),
            rate=cell.get("rate"),
            n_band=str(cell.get("n") or ""),
            source="platform",
            snapshot_at=stamp,
        ))
        written += 1
    db.flush()
    return written


def post_contributions(db: Session, *, opted_out: bool = False) -> dict:
    """Self-hosted nightly POST over the deployment-sync credential (criterion 12)."""
    import httpx

    from app.models import SyncLink
    from app.services import code_sync

    link = db.get(SyncLink, "instance")
    share = bool(link.telemetry_share) if link is not None else False
    if not share and not opted_out:
        return {"posted": False, "reason": "telemetry_share is off"}
    creds = code_sync.cloud_credentials(db)
    if creds is None:
        return {"posted": False, "reason": "no sync credential"}
    url, key = creds
    rows = [] if opted_out or not share else contribution_rows_for_instance(db)
    # GRPH-2304: the weekly savings rollup rides the same opt-in; nothing when it is off.
    savings_rows = [] if opted_out or not share else savings_contribution_rows(db)
    body = {"rows": rows, "savings": savings_rows,
            "opted_out": bool(opted_out or not share),
            "snapshot_version_seen": latest_snapshot_at(db) or ""}
    try:
        resp = httpx.post(
            f"{url.rstrip('/')}/api/platform/contributions",
            json=body, headers={"X-API-Key": key}, timeout=30.0)
        resp.raise_for_status()
        payload = resp.json()
    except Exception as exc:  # noqa: BLE001 — a failed post is a page fact, not a crash
        logger.warning("contribution post failed: %s", exc)
        return {"posted": False, "reason": str(exc)[:200]}
    if link is None:
        link, _ = single_row.get_or_insert(db, SyncLink, {"id": "instance"})
    link.last_contribution_at = _now()
    link.last_contribution_rows = payload.get("accepted", len(rows))
    link.last_floors = payload.get("floors")
    link.last_redacted_models = payload.get("redacted_models")
    link.last_snapshot_at = payload.get("snapshot_at")
    link.last_savings_rows = savings_rows
    db.flush()
    return {"posted": True, **payload}


def fetch_snapshot(db: Session) -> dict:
    """Pull the hosted snapshot into capability_priors over the sync credential."""
    import httpx

    from app.models import SyncLink
    from app.services import code_sync

    creds = code_sync.cloud_credentials(db)
    if creds is None:
        return {"fetched": False, "reason": "no sync credential"}
    url, key = creds
    try:
        resp = httpx.get(f"{url.rstrip('/')}/api/platform/snapshot",
                         headers={"X-API-Key": key}, timeout=30.0)
        resp.raise_for_status()
        payload = resp.json()
    except Exception as exc:  # noqa: BLE001
        logger.warning("snapshot fetch failed: %s", exc)
        return {"fetched": False, "reason": str(exc)[:200]}
    written = replace_priors(db, payload)
    link = db.get(SyncLink, "instance")
    if link is not None:
        link.last_snapshot_at = payload.get("snapshot_at")
        db.flush()
    return {"fetched": True, "priors": written, "snapshot_at": payload.get("snapshot_at")}


def instance_share(db: Session) -> dict:
    from app.models import SyncLink

    link = db.get(SyncLink, "instance")
    return {
        "telemetry_share": bool(link.telemetry_share) if link is not None else False,
        "last_contribution_at": (link.last_contribution_at.isoformat()
                                 if link is not None and link.last_contribution_at else None),
        "last_contribution_rows": (link.last_contribution_rows
                                   if link is not None else None),
        "last_floors": (link.last_floors if link is not None else None),
        "last_redacted_models": (link.last_redacted_models if link is not None else None),
        "last_snapshot_at": (link.last_snapshot_at if link is not None else None),
        "last_savings_rows": (link.last_savings_rows if link is not None else None),
    }


def set_instance_share(db: Session, on: bool) -> dict:
    from app.models import SyncLink

    link, _ = single_row.get_or_insert(db, SyncLink, {"id": "instance"})
    link.telemetry_share = bool(on)
    db.flush()
    if not on:
        post_contributions(db, opted_out=True)
    return instance_share(db)


def unavailable_rows(db: Session, project_ids: list[str], cutoff: str) -> list[dict]:
    """Uninstalled, excluded and policy-dropped rows, greyed with the reason as the label.

    A blank cell would read as unmeasured, which is a different claim from 'measured
    elsewhere, unavailable here'.
    """
    if not project_ids:
        return []
    rows = [r for r in db.scalars(select(AttemptTelemetry).where(
        AttemptTelemetry.project_id.in_(project_ids),
        AttemptTelemetry.derived_at.is_not(None))).all()
            if week_of(r.derived_at) >= cutoff]
    seen: dict[tuple[str, str, str], dict] = {}
    for row in rows:
        res = row.resolution if isinstance(row.resolution, dict) else None
        if not res:
            continue
        caps = list(res.get("capabilities") or []) or list(row.capabilities or []) or ["other"]
        for dropped in res.get("dropped_rows") or []:
            name = f"{dropped.get('harness') or ''}:{dropped.get('model') or ''}"
            stage = dropped.get("stage") or ""
            why = dropped.get("why") or stage
            if stage == "installed" or "not installed" in why.lower():
                reason, control = "not installed", "gbfleet doctor"
            elif stage == "profile" or "excludes" in why.lower() or "defaults" in why.lower():
                reason, control = "excluded", "PUT /api/fleet/profile"
            elif stage == "policy":
                reason, control = "policy", "PUT /api/fleet/policy"
            else:
                continue
            for cap in caps:
                key = (name, cap, reason)
                seen.setdefault(key, {
                    "vendor": dropped.get("vendor") or dropped.get("harness") or "",
                    "model": dropped.get("model") or "",
                    "capability": cap, "reason": reason, "label": why or reason,
                    "control": control, "drops": 0, "score": dropped.get("score"),
                    "layer": dropped.get("layer") or "recorded",
                })
                seen[key]["drops"] += 1
    return sorted(seen.values(), key=lambda r: (r["reason"], r["vendor"], r["capability"]))


# ---- D6: review competence ------------------------------------------------------------------

def record_review_verdict(db: Session, item, reviewer_agent_id: str, verdict: str) -> None:
    """Write the check at the verdict. The nightly pass then confirms, misses, or withdraws it.

    Swallowed at the call: a telemetry row must never fail the sign-off or bounce it describes.
    """
    try:
        _record_review_verdict(db, item, reviewer_agent_id, verdict)
    except Exception:  # noqa: BLE001
        logger.exception("harness: record_review_verdict failed for %s", getattr(item, "id", None))


def _record_review_verdict(db: Session, item, reviewer_agent_id: str, verdict: str) -> None:
    from app.models import AttemptTelemetry, HarnessReviewCheck

    if verdict not in ("signed_off", "bounced") or not reviewer_agent_id:
        return
    tel = db.scalar(select(AttemptTelemetry).where(
        AttemptTelemetry.item_id == item.id,
        # The review is of the block, not of one piece of it (GRPH-2840).
        AttemptTelemetry.piece_id.is_(None)).order_by(AttemptTelemetry.derived_at.desc()))
    if tel is None or not tel.delegation_id:
        return
    existing = db.scalar(select(HarnessReviewCheck).where(
        HarnessReviewCheck.delegation_id == tel.delegation_id,
        HarnessReviewCheck.reviewer_agent_id == reviewer_agent_id))
    vendor, model = _reviewer_declared(db, reviewer_agent_id)
    caps = list(tel.capabilities or [])
    now = _now()
    if existing is None:
        existing = HarnessReviewCheck(
            id=f"hrc_{uuid.uuid4().hex[:12]}",
            project_id=item.project_id,
            delegation_id=tel.delegation_id,
            item_id=item.id,
            reviewer_agent_id=reviewer_agent_id,
            reviewer_vendor=vendor,
            reviewer_model=model,
            verdict=verdict,
            kind="confirmed",
            unconfirmed=False,
            capabilities=caps,
            size_band=tel.size_band,
            bounce_category=tel.bounce_category if verdict == "bounced" else None,
            head_commit=getattr(item, "head_commit", None) or None,
            checked_at=now,
            verdict_at=tel.derived_at or now,
        )
        db.add(existing)
    else:
        existing.verdict = verdict
        existing.reviewer_vendor = vendor
        existing.reviewer_model = model
        existing.capabilities = caps
        existing.size_band = tel.size_band
        existing.bounce_category = tel.bounce_category if verdict == "bounced" else None
        existing.head_commit = getattr(item, "head_commit", None) or existing.head_commit
        existing.checked_at = now
        if existing.verdict_at is None:
            existing.verdict_at = tel.derived_at or now
    _recompute_check(db, existing)
    db.flush()


def check_reviews(db: Session, project_id: str | None = None) -> int:
    """Nightly pass over the 14-day window. Recomputes every check; returns rows written."""
    from app.models import HarnessReviewCheck

    if project_id is not None:
        return _check_project_reviews(db, project_id)
    rows = list(db.scalars(select(HarnessReviewCheck)).all())
    by_project: dict[str, list] = {}
    for row in rows:
        by_project.setdefault(row.project_id, []).append(row)
    total = 0
    for pid, checks in by_project.items():
        total += _check_project_reviews(db, pid, checks)
    return total


def check_reviews_all(db: Session) -> int:
    """Daily pass over every project; one project failing is logged, not fatal (GRPH-3799)."""
    from app.models import Project

    project_ids = list(db.scalars(select(Project.id)).all())
    total = 0
    for pid in project_ids:
        try:
            total += _check_project_reviews(db, pid)
            db.commit()
        except Exception:  # noqa: BLE001 — one project must not stop the others
            db.rollback()
            logger.exception("harness: review checks failed for project %s", pid)
    return total


def _check_project_reviews(db: Session, project_id: str, rows=None) -> int:
    """Recompute one project's checks; reads its items, links and classifications once."""
    from app.models import HarnessReviewCheck, WorkClassification

    if rows is None:
        rows = list(db.scalars(select(HarnessReviewCheck).where(
            HarnessReviewCheck.project_id == project_id)).all())
    if not rows:
        return 0
    items = list(db.scalars(select(Item).where(Item.project_id == project_id)).all())
    by_id = {item.id: item for item in items}
    bugs = [item for item in items if _is_bug_item(item)]
    links = _bug_links(db, project_id)
    classifications = {
        c.item_id: c for c in db.scalars(
            select(WorkClassification).join(Item, Item.id == WorkClassification.item_id)
            .where(Item.project_id == project_id)).all()
    }
    preloaded = {"items": by_id, "bugs": bugs, "classifications": classifications}
    for row in rows:
        _recompute_check(db, row, links, preloaded=preloaded)
    db.flush()
    return len(rows)


def on_bug_filed(db: Session, bug) -> None:
    """A filed bug on overlapping touchpoints is a miss (unconfirmed), inside 14 days."""
    try:
        _on_bug_event(db, bug)
    except Exception:  # noqa: BLE001
        logger.exception("harness: on_bug_filed failed for %s", getattr(bug, "id", None))


def on_bug_updated(db: Session, bug) -> None:
    try:
        _on_bug_event(db, bug)
    except Exception:  # noqa: BLE001
        logger.exception("harness: on_bug_updated failed for %s", getattr(bug, "id", None))


def _on_bug_event(db: Session, bug) -> None:
    from app.models import HarnessReviewCheck, Item, WorkClassification

    if not _is_bug_item(bug):
        return
    filed_at = _aware(getattr(bug, "created_at", None))
    if filed_at is None:
        return
    filed_at = filed_at.astimezone(timezone.utc)
    # One query for the checks that can match (the verdict falls in the window before the
    # bug was filed) and their items' touchpoints: one read per check grew with every
    # sign-off (GRPH-3575).
    rows = db.execute(
        select(HarnessReviewCheck, Item.touchpoints)
        .join(Item, Item.id == HarnessReviewCheck.item_id)
        .where(
            HarnessReviewCheck.project_id == bug.project_id,
            HarnessReviewCheck.verdict == "signed_off",
            HarnessReviewCheck.kind != "false_bounce",
            HarnessReviewCheck.verdict_at >= filed_at - timedelta(days=REVIEW_WINDOW_DAYS),
            HarnessReviewCheck.verdict_at <= filed_at,
            Item.id != bug.id)).all()
    if not rows:
        return
    items = {i.id: i for i in db.scalars(select(Item).where(
        Item.id.in_({c.item_id for c, _ in rows})))}
    classification = db.scalar(select(WorkClassification).where(
        WorkClassification.item_id == bug.id))
    unrelated = classification is not None and classification.outcome == "unrelated"
    linked = _bug_links(db, bug.project_id, [bug.id]).get(bug.id, set())
    for check, touchpoints in rows:
        tied = check.item_id in items and _bug_tied(items[check.item_id], bug, linked)
        if not tied:
            if not _touch_overlap(touchpoints, bug.touchpoints):
                continue
            # Only the file is shared: the reviewer is not known to have missed this.
            if check.kind == "confirmed":
                check.kind = "not_known"
                check.checked_at = _now()
            continue
        # Withdrawal recomputes within 90 days of the verdict (criterion 30).
        verdict_at = _aware(check.verdict_at)
        if (_now() - verdict_at) > timedelta(days=WITHDRAWAL_DAYS) and check.kind == "miss":
            continue
        check.contradicted_by = bug.id
        if _is_not_a_bug(bug) or unrelated:
            check.kind = "withdrawn"
            check.unconfirmed = False
        elif bug.status == "done":
            check.kind = "miss"
            check.unconfirmed = False
        else:
            check.kind = "miss"
            check.unconfirmed = True
        check.checked_at = _now()
    db.flush()


def _recompute_check(db: Session, check, links: dict[str, set[str]] | None = None,
                     preloaded: dict | None = None) -> None:
    """Confirm, miss, false-bounce or withdraw from later events. Idempotent.

    `links` is the project's found_during / fixes links (`_bug_links`); a pass over many
    checks reads them once, along with the project's items and classifications, and hands
    them in through `preloaded`."""
    from app.models import Item, WorkClassification

    if preloaded is not None:
        item = preloaded["items"].get(check.item_id) if check.item_id else None
    else:
        item = db.get(Item, check.item_id) if check.item_id else None
    if item is None:
        return
    verdict_at = _aware(check.verdict_at) or _aware(check.checked_at) or _now()
    now = _now()

    if check.verdict == "bounced":
        # Same head the bounce stored, not the item's current head (a later green on a
        # different revision is not this bounce being wrong). And a human sign_off
        # (`reviewed_by`), not any path that stamps status=done.
        head = check.head_commit or None
        if head and _suite_green_on(item, head) and item.reviewed_by:
            check.kind = "false_bounce"
            check.unconfirmed = False
            check.contradicted_by = check.contradicted_by or item.id
        elif now - verdict_at > timedelta(days=REVIEW_WINDOW_DAYS) and check.kind != "false_bounce":
            check.kind = "confirmed"
            check.unconfirmed = False
        check.checked_at = now
        return

    # signed_off: look for a later bug on overlapping touchpoints.
    if preloaded is not None:
        bugs = [b for b in preloaded["bugs"] if b.id != item.id]
        classifications = preloaded["classifications"]
    else:
        bugs = [b for b in db.scalars(select(Item).where(
            Item.project_id == check.project_id, Item.id != item.id)).all()
                if _is_bug_item(b)]
        classifications = None
    if links is None:
        links = _bug_links(db, check.project_id)
    matched = None
    shared_file = False
    for bug in bugs:
        # Skip outside the 14-day window BEFORE matching the bug's text (GRPH-3799):
        # most stored bugs cannot match most checks, and the regex over every bug was the
        # slow part of the pass.
        filed_at = _aware(bug.created_at)
        if filed_at is None:
            continue
        delta = filed_at - verdict_at
        if delta < timedelta(0) or delta > timedelta(days=REVIEW_WINDOW_DAYS):
            continue
        tied = _bug_tied(item, bug, links.get(bug.id))
        if not tied and not _touch_overlap(item.touchpoints, bug.touchpoints):
            continue
        if not tied:
            shared_file = True
            continue
        matched = bug
        break
    if matched is None:
        # A stored miss that rested on a shared file alone is worked out again (GRPH-3705);
        # a withdrawn one stays withdrawn. Running this twice lands on the same kind.
        if check.kind == "miss" and check.contradicted_by and (now - verdict_at) <= timedelta(
                days=WITHDRAWAL_DAYS):
            check.kind = "not_known" if shared_file else "confirmed"
            check.unconfirmed = False
            check.contradicted_by = None
        elif shared_file and check.kind in ("confirmed", "not_known"):
            check.kind = "not_known"
            check.unconfirmed = False
        elif now - verdict_at > timedelta(days=REVIEW_WINDOW_DAYS) and check.kind not in (
                "miss", "withdrawn", "not_known"):
            check.kind = "confirmed"
            check.unconfirmed = False
        check.checked_at = now
        return
    if (now - verdict_at) > timedelta(days=WITHDRAWAL_DAYS) and check.kind == "miss":
        check.checked_at = now
        return
    classification = (classifications.get(matched.id) if classifications is not None else
                      db.scalar(select(WorkClassification).where(
                          WorkClassification.item_id == matched.id)))
    unrelated = classification is not None and classification.outcome == "unrelated"
    check.contradicted_by = matched.id
    if _is_not_a_bug(matched) or unrelated:
        check.kind = "withdrawn"
        check.unconfirmed = False
    elif matched.status == "done":
        check.kind = "miss"
        check.unconfirmed = False
    else:
        check.kind = "miss"
        check.unconfirmed = True
    check.checked_at = now


def review_cells(db: Session, project_ids: list[str]) -> list[dict]:
    """F1–F3 cells keyed on the reviewed work's capabilities, grey below five checks.

    Separate from `cells` so a builder cell and a review cell for the same vendor cannot
    be mistaken for one number. The F2 label is 'by touchpoint overlap' because that is
    the whole of the attribution (criterion 30).
    """
    from app.models import HarnessReviewCheck

    if not project_ids:
        return []
    checks = [c for c in db.scalars(select(HarnessReviewCheck).where(
        HarnessReviewCheck.project_id.in_(project_ids))).all()
              if c.kind != "withdrawn"]
    buckets: dict[tuple, dict] = {}
    for check in checks:
        caps = [c for c in (check.capabilities or []) if c in CAPABILITY_LEAVES] or [FAMILY_OTHER]
        raw = {"vendor": check.reviewer_vendor or "", "model": check.reviewer_model or ""}
        for cap in caps:
            # GRPH-2095: one row per DISPLAY pair, as the grid and the curve show it — `grok`
            # and `xai` reviewing with one model are one reviewer. These cells are computed from
            # the checks on every read and stored nowhere, so folding the bucket rewrites no
            # rollup key; the raw spellings a row folds are served as its `members`.
            key = (display_vendor(raw["vendor"]), raw["model"], cap, check.size_band or "")
            cell = buckets.setdefault(key, {
                "checked": 0, "bounced": 0, "signed_off": 0,
                "false_bounce": 0, "bounce_confirmed": 0, "unclassified": 0,
                "miss": 0, "miss_unconfirmed": 0, "signoff_confirmed": 0,
                "not_known": 0, "members": [],
            })
            if raw not in cell["members"]:
                cell["members"].append(raw)
            cell["checked"] += 1
            if check.verdict == "bounced":
                cell["bounced"] += 1
                if check.kind == "false_bounce":
                    cell["false_bounce"] += 1
                elif check.kind == "confirmed":
                    cell["bounce_confirmed"] += 1
                if (check.bounce_category or "other") == "other":
                    cell["unclassified"] += 1
            else:
                cell["signed_off"] += 1
                if check.kind == "miss" and check.unconfirmed:
                    cell["miss_unconfirmed"] += 1
                elif check.kind == "miss":
                    cell["miss"] += 1
                elif check.kind == "confirmed":
                    cell["signoff_confirmed"] += 1
                elif check.kind == "not_known":
                    cell["not_known"] += 1

    out = []
    for (vendor, model, cap, band), cell in sorted(buckets.items()):
        n = cell["checked"]
        below = n < FLOOR
        bounced = cell["bounced"]
        precision_den = cell["false_bounce"] + cell["bounce_confirmed"]
        f1 = round(cell["bounce_confirmed"] / precision_den, 3) if precision_den else None
        recall_den = cell["miss"] + cell["miss_unconfirmed"] + cell["signoff_confirmed"]
        miss_rate = round((cell["miss"] + cell["miss_unconfirmed"]) / recall_den, 3) if recall_den else None
        unclassified = round(cell["unclassified"] / bounced, 3) if bounced else None
        out.append({
            "kind": "review",
            "family": "F",
            "label": "by touchpoint overlap",
            "key": {"vendor": vendor, "model": model, "binary_version": "",
                    "capability": cap, "size_band": band},
            # The pair the row is labelled with; an empty model under a vendor is a
            # `model not reported` row, never a bare vendor (GRPH-2088's grid shape).
            "group": {"vendor": vendor, "model": model},
            "model_reported": bool(model),
            "members": sorted(cell["members"], key=lambda m: (m["vendor"], m["model"])),
            "checked": n,
            "below_floor": below,
            "f1": {"rate": f1, "n": precision_den, "false_bounce": cell["false_bounce"],
                   "confirmed": cell["bounce_confirmed"]},
            "f2": {"rate": miss_rate, "n": recall_den,
                   "miss": cell["miss"], "miss_unconfirmed": cell["miss_unconfirmed"],
                   "confirmed": cell["signoff_confirmed"],
                   # Left out of the rate and of n: a shared file alone is not a miss.
                   "not_known": cell["not_known"],
                   "label": "by touchpoint overlap"},
            "f3": {"unclassified": unclassified, "n": bounced,
                   "other": cell["unclassified"]},
        })
    return out


# ---- D7 / D8: probes ------------------------------------------------------------------------

def _probe_cost_estimate(db: Session, project_id: str, *, vendor: str | None = None,
                         model: str | None = None, capability: str | None = None) -> dict:
    """Tokens the panel's history would lead a person to expect, shown BEFORE start."""
    stmt = select(AttemptTelemetry).where(
        AttemptTelemetry.project_id == project_id,
        AttemptTelemetry.sampled == "probe",
        AttemptTelemetry.derived_at.is_not(None))
    rows = list(db.scalars(stmt).all())
    if vendor:
        rows = [r for r in rows if r.vendor == vendor]
    if model:
        rows = [r for r in rows if r.model == model]
    if capability:
        rows = [r for r in rows if capability in (r.capabilities or [])]
    reported = [r for r in rows if r.tokens_in is not None or r.tokens_out is not None]
    if not reported:
        return {"comparable": False, "reported": 0, "finished": len(rows),
                "reason": "no probe history reported tokens"}
    total = sum((r.tokens_in or 0) + (r.tokens_out or 0) for r in reported)
    per = round(total / len(reported), 1)
    return {"comparable": True, "reported": len(reported), "finished": len(rows),
            "tokens_per_attempt": per, "tokens_in": sum(r.tokens_in or 0 for r in reported),
            "tokens_out": sum(r.tokens_out or 0 for r in reported)}


def baseline_suggestions(db: Session, project_id: str) -> list[dict]:
    """A newly declared vendor/model/version with no natural cell. Never on a schedule.

    Each suggestion carries the `gbfleet bench run` command that would take a baseline.
    """
    from app.models import Agent, CapabilityProbeRun

    suggestions = []
    seen_declared: set[tuple[str, str, str]] = set()
    for agent in db.scalars(select(Agent).where(Agent.project_id == project_id)).all():
        caps = agent.capabilities or {}
        vendor = caps.get("vendor") if isinstance(caps.get("vendor"), str) else None
        model = caps.get("model") if isinstance(caps.get("model"), str) else None
        version = caps.get("binary_version") if isinstance(caps.get("binary_version"), str) else ""
        if not vendor or not model:
            continue
        seen_declared.add((vendor, model, version or ""))
    natural: set[tuple[str, str, str]] = set()
    for row in db.scalars(select(AttemptTelemetry).where(
            AttemptTelemetry.project_id == project_id,
            AttemptTelemetry.derived_at.is_not(None))).all():
        if row.sampled == "probe":
            continue
        if row.vendor and row.model:
            natural.add((row.vendor, row.model, row.binary_version or ""))
    started = {(r.vendor, r.model, r.binary_version or "", r.capability)
               for r in db.scalars(select(CapabilityProbeRun).where(
                   CapabilityProbeRun.source_project_id == project_id)).all()}
    for vendor, model, version in sorted(seen_declared):
        has_natural = any(n[0] == vendor and n[1] == model and (not version or n[2] == version)
                          for n in natural)
        has_any_model = any(n[0] == vendor and n[1] == model for n in natural)
        if has_natural:
            continue
        trigger = "version_change" if has_any_model else "new_row"
        if any(s[0] == vendor and s[1] == model and s[2] == (version or "") for s in started):
            continue
        estimate = _probe_cost_estimate(db, project_id, vendor=vendor, model=model)
        suggestions.append({
            "trigger": trigger,
            "vendor": vendor,
            "model": model,
            "binary_version": version,
            "estimated_tokens": estimate,
            "command": f"gbfleet bench run --suite template --adapter {vendor}:{model}",
            "reason": ("a declared version has no natural cell yet" if trigger == "version_change"
                       else "a harness first resolved with no cell for it"),
        })
    return suggestions


def guidance(db: Session, project_id: str, *, caller_user_id: str | None = None,
             window_days: int | None = None) -> dict:
    """PRD-47 S12 — what gbfleet is actually served: routing per function and band, the
    verdict rules that grade it, the R-rule catalog, the generation stamp, and the exact
    `routing_guidance` text `fleet_status` carries. The verdicts are decided here, once, so
    the page and the supervisor read the same table — the page never re-grades a cell."""
    import json

    from app.services import delegation as delegation_svc
    from app.services import fleet as fleet_svc
    from app.services import harness_rules

    window = WINDOW_DAYS if window_days is None else window_days
    harness_report = report(db, project_id, window_days=window, versions="all", overlay=False)
    measured = delegation_svc.measured(db, project_id, window_days=window)
    status = fleet_svc.fleet_status(db, project_id, caller_user_id=caller_user_id)
    supervisors = sum(1 for a in status.get("agents") or []
                        if a.get("active_role") in ("planner", fleet_svc.ALL_IN_ONE))
    rows = _routing_from_measured(measured, floor=FLOOR)
    attempts = (harness_report.get("coverage") or {}).get("attempts") or 0
    return {
        "project_id": project_id,
        "grading_rules": harness_rules.rule_catalog(),
        "verdict_rules": verdict_rules(),
        "routing": rows,
        "generation_stamp": {
            "window_days": window,
            "floor": FLOOR,
            "attempts": attempts,
            "supervisors_served": supervisors,
            "generated_at": _now().isoformat(),
        },
        # The exact text fleet_status carries — read back from the status it built, never
        # re-rendered here, so a drift between the two would show on the page.
        "served_text": status.get("routing_guidance") or "",
        "fleet_status_text": json.dumps(status, indent=2, default=str),
    }


#: A pick at or above this signed-off rate (above the floor) is PREFER.
VERDICT_PREFER = 0.80
#: At or above this, OK; under it, AVOID.
VERDICT_OK = 0.65
#: A cheaper measured pick within this many rate points of the best takes the cell.
VERDICT_CHEAPER_MARGIN = 0.04
#: Attempts at or above floor × this read as high confidence; above the floor, medium.
VERDICT_HIGH_CONFIDENCE_MULTIPLE = 2

VERDICT_ORDER = ("PREFER", "OK", "AVOID", "PROBE")
_BAND_ORDER = {"S": 0, "M": 1, "L": 2}


def verdict_rules() -> list[dict]:
    """How a routing cell becomes a verdict. One place: the page and fleet_status read this."""
    pct = lambda v: f"{round(v * 100)}%"  # noqa: E731
    return [
        {"id": "PREFER", "detail": (f"≥{pct(VERDICT_PREFER)} signed off with at least {FLOOR} "
                                    "finished attempts in the window.")},
        {"id": "OK", "detail": (f"{pct(VERDICT_OK)}–{round(VERDICT_PREFER * 100) - 1}% signed off — "
                                f"or a cheaper pick within {round(VERDICT_CHEAPER_MARGIN * 100)} "
                                "points of the best, which wins the tie.")},
        {"id": "AVOID", "detail": (f"Under {pct(VERDICT_OK)}, and nothing measured does better for "
                                   "the same function and band.")},
        {"id": "PROBE", "detail": ("No pick above the floor. The most-attempted row is named, and "
                                   "a spawn on it is a guess.")},
    ]


def _verdict_of(rate: float) -> str:
    if rate >= VERDICT_PREFER:
        return "PREFER"
    if rate >= VERDICT_OK:
        return "OK"
    return "AVOID"


def _routing_from_measured(measured: list[dict], *, floor: int) -> list[dict]:
    """Per capability × effort band: the pick the measured project layer supports, graded.

    Above-floor candidates rank by rate; one within `VERDICT_CHEAPER_MARGIN` of the best that
    costs fewer tokens per sign-off takes the cell (both costs must be comparable). With
    nothing above the floor the verdict is PROBE and the pick is the most-attempted row.
    """
    buckets: dict[tuple[str, str], list[dict]] = {}
    for cell in measured:
        if cell.get("layer") != "project":
            continue
        cap = cell.get("capability") or "other"
        pick = f"{cell.get('vendor') or ''}:{cell.get('model') or ''}"
        cost = cell.get("cost") or {}
        tokens = cost.get("tokens_to_signoff") if cost.get("comparable") else None
        for band, stats in (cell.get("bands") or {}).items():
            n = int(stats.get("n") or 0)
            if n <= 0:
                continue
            rate = float(stats.get("value") or 0.0)
            buckets.setdefault((cap, band), []).append({
                "pick": pick, "rate": rate, "n": n, "signed_off": round(rate * n),
                "tokens": tokens, "layer": cell.get("layer"), "below_floor": n < floor,
            })
    labels = CAPABILITY_LABELS
    rows: list[dict] = []
    for (cap, band), candidates in sorted(buckets.items()):
        measured_c = sorted((c for c in candidates if not c["below_floor"]),
                            key=lambda c: (-c["rate"], -c["n"], c["pick"]))
        if not measured_c:
            top = sorted(candidates, key=lambda c: (-c["n"], -c["rate"], c["pick"]))[0]
            rows.append({
                "function": cap, "label": labels.get(cap, cap), "effort_band": band,
                "verdict": "PROBE", "confidence": "low",
                "attempts": top["n"], "signed_off": top["signed_off"], "rate": None,
                "pick": top["pick"],
                "evidence": f"no pick above the floor · best has {top['signed_off']}/{top['n']}",
                "fallback": None, "fallback_rate": None, "cheaper": False,
                "layer": top["layer"],
            })
            continue
        best = measured_c[0]
        cheaper = next((c for c in measured_c[1:]
                        if best["rate"] - c["rate"] <= VERDICT_CHEAPER_MARGIN
                        and c["tokens"] is not None and best["tokens"] is not None
                        and c["tokens"] < best["tokens"]), None)
        pick = cheaper or best
        nxt = next((c for c in measured_c if c is not pick), None)
        verdict = "OK" if cheaper else _verdict_of(pick["rate"])
        confidence = "high" if pick["n"] >= floor * VERDICT_HIGH_CONFIDENCE_MULTIPLE else "medium"
        evidence = f"{round(pick['rate'] * 100)}% · {pick['signed_off']}/{pick['n']}"
        if cheaper:
            evidence += f" · within {round(VERDICT_CHEAPER_MARGIN * 100)} pts, cheaper"
        rows.append({
            "function": cap, "label": labels.get(cap, cap), "effort_band": band,
            "verdict": verdict, "confidence": confidence,
            "attempts": pick["n"], "signed_off": pick["signed_off"], "rate": round(pick["rate"], 3),
            "pick": pick["pick"], "evidence": evidence,
            "fallback": nxt["pick"] if nxt else None,
            "fallback_rate": round(nxt["rate"], 3) if nxt else None,
            "cheaper": bool(cheaper), "layer": pick["layer"],
        })
    return rows


def routing_guidance_text(rows: list[dict], *, project_tag: str, window_days: int, floor: int,
                          generated_at: str) -> str:
    """The routing table as a supervisor reads it in fleet_status. Plain text, one line a band."""
    lines = [
        f"# gbfleet routing guidance · {project_tag}",
        f"# generated {generated_at} · window {window_days}d · floor {floor}",
        "# precedence: policy (filter) > this table > profile weights > matrix order",
    ]
    if not rows:
        lines.append("# no finished attempts in the window — nothing to cite; resolve by matrix order")
        return "\n".join(lines)
    lines.append("")
    by_fn: dict[str, list[dict]] = {}
    for r in rows:
        by_fn.setdefault(r["function"], []).append(r)
    for fn, fn_rows in by_fn.items():
        lines.append(f"[{fn} {fn_rows[0].get('label') or fn}]")
        for r in sorted(fn_rows, key=lambda x: (_BAND_ORDER.get(x["effort_band"], 9), x["effort_band"])):
            rate = "unmeasured" if r["rate"] is None else f"{round(r['rate'] * 100)}%"
            tail = "  # guess — flag the spawn" if r["verdict"] == "PROBE" else ""
            lines.append(f"  {r['effort_band']}  {r['verdict']:<6} {r['pick']:<28} {rate}{tail}")
    lines += ["", "# rules"] + [f"#  {v['id']:<6} {v['detail']}" for v in verdict_rules()]
    return "\n".join(lines)

