"""Warm rework: resume the builder's own adapter session on a bounce (GRPH-2447, P125).

When an item is bounced, or reopened on red CI, the drain resumes the builder's own adapter
session where the adapter supports resume, within a window, with the bounce reason as the
session's next turn. Past the window, on an adapter without resume, after two resumes, or
when the adapter said its context was full, it starts a fresh child as before, and that
child's instruction carries the notes of every earlier attempt.

Three things live here and nowhere else:

- `read`: what a rework needs, taken from the item's details BEFORE this spawn's own launch
  post. The server hands back the session of the item's LATEST attempt record only, and a
  launch post opens a new one, so a read made afterwards answers "no session".
- `decide`: resume or fresh, with the reason in words. The drain computes no token
  heuristic; "context full" is whatever the adapter's own module read off its CLI.
- `factory`: a launch factory that applies the decision to one launch — the adapter's
  `resume`, the resume turn written over the instruction, and the launch post that records
  the resume on the attempt record, which is where the per-item count is kept.

A fresh child never writes to the abandoned session: it is a new process with a new session,
on the item's branch as committed and pushed.
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from . import adapters
from . import observe

#: Seconds since the session's last turn within which a rework resumes it (default 2 hours).
#: `GBFLEET_RESUME_WINDOW` overrides it; a non-positive or unparseable value is ignored.
RESUME_WINDOW = 7200.0

#: Resumes one ITEM gets before a rework starts fresh with the notes. Counted by the server
#: from the item's attempt records (`brief.session.resumes`), so a drain restart keeps it.
MAX_RESUMES = 2

#: One note is cut here, and says so. The child reads the rest with `get_item_details`.
NOTE_MAX = 4000


def _now() -> float:
    """The wall clock, in one place so a test can set it."""
    return time.time()


def window() -> float:
    """The resume window in seconds: `GBFLEET_RESUME_WINDOW`, else `RESUME_WINDOW`."""
    raw = os.environ.get("GBFLEET_RESUME_WINDOW", "").strip()
    try:
        value = float(raw) if raw else 0.0
    except ValueError:
        value = 0.0
    return value if value > 0 else RESUME_WINDOW


@dataclass(frozen=True)
class Rework:
    """What a rework of one item needs, as the ledger held it before this spawn's launch post."""

    item: str
    #: The item's `bounce_reason`: a reviewer's bounce, or the red-CI reopen. "" means the
    #: item was not sent back, and nothing is resumed.
    reason: str = ""
    #: The brief's `session` — the adapter session of the item's latest attempt — or None.
    session: dict | None = None
    #: Every earlier attempt's notes, oldest first, as the item's evidence holds them.
    notes: tuple[str, ...] = ()


@dataclass(frozen=True)
class Decision:
    resume: bool
    session_id: str = ""
    #: Why a rework starts fresh, in words. Empty on a resume.
    why: str = ""


@dataclass
class Applied:
    """What the factory did to the launches it built. Read by the caller after the spawn."""

    #: The session a launch was changed to resume, or "" when every launch was fresh.
    resumed: str = ""
    adapter: str = ""
    #: Set by the caller to make the next launch fresh, with this as the reason: a resume
    #: that started nothing is treated as "session gone".
    force_fresh: str = ""
    history: list[str] = field(default_factory=list)


def read(item_id: str, details: dict | None) -> Rework | None:
    """The `Rework` for an item from its `get_item_details` reply, or None for a first build.

    A first build is an item with no bounce reason, no recorded session and no earlier
    attempt: its child's instruction is left exactly as it was. Call this BEFORE the
    spawn's launch post (see the module docstring).
    """
    if not item_id or not isinstance(details, dict):
        return None
    brief = details.get("brief") if isinstance(details.get("brief"), dict) else {}
    session = brief.get("session") if isinstance(brief.get("session"), dict) else None
    reason = str(details.get("bounce_reason") or "").strip()
    attempts = brief.get("attempts") if isinstance(brief.get("attempts"), list) else []
    if not reason and session is None and not attempts:
        return None
    notes = tuple(
        str(row.get("detail") or "").strip()
        for row in (details.get("evidence") or [])
        if isinstance(row, dict) and row.get("kind") == "note"
        and str(row.get("detail") or "").strip()
    )
    return Rework(item=item_id, reason=reason, session=session, notes=notes)


def session_id_for(session: dict | None, adapter: str) -> str | None:
    """The session id `adapter` may resume from a brief's `session`, or None.

    None when there is no session, no id, or the session was recorded by ANOTHER adapter:
    a resume on a guess would write to somebody else's session.
    """
    if not isinstance(session, dict):
        return None
    sid = session.get("session_id")
    if not isinstance(sid, str) or not sid:
        return None
    recorded = session.get("adapter")
    if recorded and adapter and str(recorded).partition(":")[0] != adapter.partition(":")[0]:
        return None
    return sid


def _age(last_turn_at: object, now: float) -> float | None:
    """Seconds since an ISO timestamp, or None when it is absent or unreadable."""
    if not isinstance(last_turn_at, str) or not last_turn_at.strip():
        return None
    try:
        when = datetime.fromisoformat(last_turn_at.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return now - when.timestamp()


def _span(seconds: float) -> str:
    minutes = int(seconds // 60)
    return f"{minutes // 60}h{minutes % 60:02d}m" if minutes >= 60 else f"{minutes}m"


def decide(rework: Rework | None, adapter: str, *, now: float | None = None,
           within: float | None = None) -> Decision:
    """Resume the builder's session, or start fresh and say why.

    Every "cannot tell" answer is fresh: a missing count, a missing last-turn time, a
    session recorded by another adapter. A fresh start costs only the warm context; a
    resume on a guess writes into a session nobody chose.
    """
    if rework is None or not rework.reason:
        return Decision(False, why="the item was not sent back")
    session = rework.session
    if not isinstance(session, dict) or not session.get("session_id"):
        return Decision(False, why="its latest attempt recorded no adapter session")
    if not adapters.supports_resume(adapter):
        return Decision(False, why=f"adapter {adapter or '?'} has no resume")
    sid = session_id_for(session, adapter)
    if sid is None:
        return Decision(False, why=f"the session belongs to {session.get('adapter') or '?'}, "
                                   f"and this child runs on {adapter}")
    if session.get("context_full"):
        return Decision(False, why=f"{adapter} reported the session's context is full")
    resumes = session.get("resumes")
    if not isinstance(resumes, int) or isinstance(resumes, bool):
        return Decision(False, why="the ledger reported no resume count for the item")
    if resumes >= MAX_RESUMES:
        return Decision(False, why=f"the item was already resumed {resumes} times "
                                   f"(the cap is {MAX_RESUMES})")
    limit = window() if within is None else within
    age = _age(session.get("last_turn_at"), _now() if now is None else now)
    if age is None:
        return Decision(False, why="the session's last-turn time was not recorded")
    if age > limit:
        return Decision(False, why=f"the session's last turn was {_span(age)} ago, past the "
                                   f"{_span(limit)} window")
    return Decision(True, session_id=sid)


def _paths(paths) -> str:
    return "\n".join(f"- {p}" for p in paths)


def resume_turn(rework: Rework, *, worktree: Path | str, branch: str,
                conflicts: list[str] | None = None, behind_ref: str = "",
                changed: list[str] | None = None, instruction: str = "") -> str:
    """The resumed session's next turn.

    The conflict is named FIRST and the bounce SECOND, in that order: a tree that does not
    merge has to be resolved before the bounce can be fixed on it. The changed files are a
    list of paths, never diffs or contents — the resumed worker reads them itself. The
    registration instruction comes last and is needed whole: this is a new process on a new
    seat, and the earlier seat is spent.
    """
    ref = behind_ref or "main"
    parts = [f"You are being resumed in your own earlier session on {rework.item}. The item "
             "was sent back, and this turn is the rework."]
    step = 1
    if conflicts:
        parts.append(
            f"{step}. First, the merge conflict. `{branch}` is behind {ref} and merging it "
            f"conflicts in these files, so it was not merged:\n{_paths(conflicts)}\n"
            f"Run `git merge {ref}` (no rebase, no force-push), resolve keeping both sides, "
            "and commit, before anything else.")
        step += 1
    lead = "Then, the bounce" if conflicts else "The bounce"
    parts.append(f"{step}. {lead}. The item was sent back with this reason:\n{rework.reason}")
    if changed:
        parts.append(
            f"Files {ref} changed since your last turn (paths only; read them yourself, "
            f"what you remember of them may be stale):\n{_paths(changed)}")
    parts.append(
        f"Your worktree is now {worktree} on `{branch}`. Paths you remember from the earlier "
        "run may be gone. Your earlier seat is spent and you hold nothing yet: register again "
        "exactly as the instruction below says, then do the rework, commit it, and move the "
        "item back to review.")
    return "\n\n".join(parts) + "\n\n" + instruction


def _clip(note: str) -> str:
    if len(note) <= NOTE_MAX:
        return note
    return note[:NOTE_MAX] + " [cut here; read the whole note with get_item_details]"


def fresh_notes(rework: Rework | None) -> str:
    """What a fresh child of a reworked item is told: the notes of EVERY earlier attempt.

    Not only the last one. Empty for a first build, so its instruction is unchanged.
    """
    if rework is None or not (rework.reason or rework.notes):
        return ""
    lines = [f"{rework.item} is not new: earlier attempts left a record on it. You are a "
             "fresh child: you have no earlier session, and the work so far is what is "
             "committed on the item's branch."]
    if rework.reason:
        lines.append(f"It was sent back with this reason:\n{rework.reason}")
    if rework.notes:
        lines.append("The notes of every earlier attempt, oldest first, as the item's "
                     "evidence holds them:\n" + "\n".join(f"- {_clip(n)}" for n in rework.notes))
    return "\n\n".join(lines)


def _rewrite(path: Path, text: str) -> None:
    """Replace the instruction file's text, keeping the file (and its owner-only mode)."""
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(text)


def factory(inner, rework: Rework | None, *, post: Callable[..., object] | None = None,
            applied: Applied | None = None):
    """`inner`, with the warm-rework decision applied to the launch it builds for the item.

    `inner` is returned untouched for a first build. Otherwise the launch it builds for the
    seat bound to `rework.item` is either changed to resume the builder's session — the
    resume turn replaces the instruction, and `post` records the resume on the attempt
    record — or left fresh, with every earlier attempt's notes appended to the instruction.
    A review-only seat and a seat bound to another item pass through.
    """
    if rework is None:
        return inner
    state = applied if applied is not None else Applied()

    def wrapped(seat, tree, instruction_file, debug_file=None):
        launch = inner(seat, tree, instruction_file, debug_file)
        if getattr(seat, "item", None) != rework.item or getattr(seat, "review_only", False):
            return launch
        if state.force_fresh:
            decision = Decision(False, why=state.force_fresh)
        else:
            decision = decide(rework, launch.adapter)
        path = Path(instruction_file)
        resumed = None
        if decision.resume:
            resumed = adapters.resume_launch(launch.adapter, launch, decision.session_id,
                                             Path(tree.path))
            if resumed is None:
                decision = Decision(False, why=f"adapter {launch.adapter} could not build a "
                                               "resume of this launch")
        if resumed is not None:
            _rewrite(path, resume_turn(
                rework, worktree=tree.path, branch=tree.branch,
                conflicts=list(getattr(tree, "behind_conflicts", None) or []),
                behind_ref=str(getattr(tree, "behind_ref", "") or ""),
                instruction=path.read_text(encoding="utf-8")))
            if post is not None:
                # The resume, on the item's attempt record: the count is kept in the ledger,
                # so a drain restart does not reset it. `post_attempt` never raises.
                post(enrolment_code=seat.code, adapter=launch.adapter,
                     resumed_session=decision.session_id)
            state.resumed, state.adapter = decision.session_id, launch.adapter
            state.history.append(f"resume {decision.session_id}")
            observe.emit("warm_resume", item=rework.item, adapter=launch.adapter,
                         session=decision.session_id,
                         resumes=int((rework.session or {}).get("resumes") or 0) + 1,
                         detail=f"{rework.item}: resuming the builder's {launch.adapter} "
                                f"session {decision.session_id} with the bounce reason")
            return resumed
        notes = fresh_notes(rework)
        if notes:
            _rewrite(path, path.read_text(encoding="utf-8") + "\n\n" + notes)
        state.history.append(f"fresh: {decision.why}")
        if rework.reason:
            observe.emit("warm_fresh", item=rework.item, adapter=launch.adapter,
                         detail=f"{rework.item}: starting a fresh child with the notes of "
                                f"{len(rework.notes)} earlier note(s) — {decision.why}")
        return launch

    for name in ("binary_version",):
        if hasattr(inner, name):
            setattr(wrapped, name, getattr(inner, name))
    return wrapped
