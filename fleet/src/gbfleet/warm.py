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

Before a resume the drain merges the base into the item's branch (`worktree.resume_bounced`,
which never forces a merge that conflicts), and the resume turn lists the files the base
changed since the session's last turn (GRPH-2448): `changed_since` asks git, from the
worktree that merge produced and the last-turn time on the session's attempt record.

A resume that starts no child is read by `resume_failed` as one of two things (GRPH-2450):
the adapter's own exact "context full" signature, or "session gone" for every other failure.
Both start a fresh child with the notes.

A fresh child never writes to the abandoned session: it is a new process with a new session,
on the item's branch as committed and pushed.
"""

from __future__ import annotations

import hashlib
import os
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from . import adapters
from . import observe
from . import worktree as wt_mod

#: Seconds since the session's last turn within which a rework resumes it (default 2 hours).
#: `GBFLEET_RESUME_WINDOW` overrides it; a non-positive or unparseable value is ignored.
RESUME_WINDOW = 7200.0

#: Resumes one ITEM gets before a rework starts fresh with the notes. Counted by the server
#: from the item's attempt records (`brief.session.resumes`), so a drain restart keeps it.
MAX_RESUMES = 2

#: One note is cut here, and says so. The child reads the rest with `get_item_details`.
NOTE_MAX = 4000

#: Changed paths a resume turn lists before it says how many more there are. The list is
#: for a worker to read from; past this it is told the count and reads the rest with git.
CHANGED_MAX = 200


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
    #: False when a red-CI hold, not a bounce, is what sent the item back last (GRPH-2920):
    #: `reason` then says what held the item and at which head, and the bounce that was
    #: already standing when the hold was written is labelled history.
    bounced: bool = True


#: The prefix of the note `until_merge.ci_red_reopen_note` writes when review is held on red
#: CI and the item reopened to `next` without a bounce.
HOLD_NOTE_PREFIX = "gbfleet.review_ci_red:"

_HOLD_MARK = re.compile(r"bounce reason sha256 ([0-9a-f]{12}) was already standing")


def bounce_mark(reason: str) -> str:
    """Twelve hex digits naming one `bounce_reason` text (GRPH-2920). Not a secret."""
    return hashlib.sha256((reason or "").strip().encode("utf-8")).hexdigest()[:12]


def hold_mark(standing: str) -> str:
    """The sentence a hold note carries to say which bounce it came AFTER (GRPH-2920).

    A bounce is not evidence and evidence rows carry no time, so nothing else on the record
    orders a hold note against a bounce. The ledger never clears `bounce_reason` and every
    bounce replaces it: a hold note naming the reason that still stands was written after
    the last bounce, and one naming an older reason was written before it.
    """
    return (f"This is a hold, not a bounce: bounce reason sha256 {bounce_mark(standing)} "
            "was already standing when it was written.")


def _hold_since_bounce(reason: str, notes: tuple[str, ...]) -> str:
    """The newest hold note, when a hold is what sent the item back last, else "".

    True only when some hold note names the bounce reason that still stands. A hold note
    with no mark, or with an older bounce's mark, proves nothing about the order: the
    bounce reason then stays this turn's reason, as it was before GRPH-2920. An attempt
    that lost its lease or crashed after a bounce answered nothing, whatever its outcome.
    """
    if not reason:
        return ""
    mark = bounce_mark(reason)
    holds = [n for n in notes if n.startswith(HOLD_NOTE_PREFIX)]
    if not any(mark in _HOLD_MARK.findall(n) for n in holds):
        return ""
    return holds[-1]


def _not_a_bounce(hold: str, old_reason: str) -> str:
    """This turn's reason when a hold came after the last bounce (GRPH-2920).

    The ledger never clears `bounce_reason`, so after a hold the item still carries the
    bounce the held attempt was the answer to. Presenting it as this turn's reason sends
    the builder to redo work for a red that belonged to an older head.
    """
    return ("This turn follows a hold, not a bounce. What held the item, and the head it "
            f"judged:\n{hold}\n\nThe item's bounce reason is older than that hold: the "
            "attempt the hold judged was the answer to it. It is history, not this turn's "
            f"reason:\n{old_reason}")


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
    hold = _hold_since_bounce(reason, notes)
    if hold:
        # GRPH-2920. The hold is newer than the last bounce: it is what this turn answers.
        return Rework(item=item_id, reason=_not_a_bounce(hold, reason),
                      session=session, notes=notes, bounced=False)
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


def _when(last_turn_at: object) -> float | None:
    """An ISO timestamp as unix seconds, or None when it is absent or unreadable."""
    if not isinstance(last_turn_at, str) or not last_turn_at.strip():
        return None
    try:
        when = datetime.fromisoformat(last_turn_at.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return when.timestamp()


def _age(last_turn_at: object, now: float) -> float | None:
    """Seconds since an ISO timestamp, or None when it is absent or unreadable."""
    when = _when(last_turn_at)
    return None if when is None else now - when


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


#: The two things a resume that started no child can mean (GRPH-2450, P125 part 9). There is
#: no third: whatever is not the adapter's exact "context full" signature is "session gone".
CONTEXT_FULL = "context_full"
SESSION_GONE = "session_gone"


def resume_failed(adapter: str, session_id: str, said: str) -> tuple[str, str]:
    """`(outcome, why)` for a resume of `session_id` that started no child (GRPH-2450).

    `said` is what the failed child left behind: the launch failure's text, which carries
    the tail of both of its streams. The adapter's own module is asked whether that holds
    its exact "context full" signature (`adapters.context_full`). ANY other failure is
    `SESSION_GONE`: a session the adapter no longer holds, an error nobody has seen, a
    wording the vendor changed, a child killed at its registration window, and an adapter
    with no such signal at all. Nothing here reads the words itself, and nothing is left
    unclassified.

    Both outcomes start a fresh child with the notes of every earlier attempt, so a misread
    signal costs only the warm context. `why` is the reason that child's `warm_fresh` gives.
    """
    full = adapters.context_full(adapter, said or "", said or "")
    if full:
        return CONTEXT_FULL, (f"the resume of session {session_id} started no child: "
                              f"{adapter or '?'} reported the session's context is full "
                              f"({full[:200]})")
    return SESSION_GONE, (f"the resume of session {session_id} started no child, so the "
                          "session is treated as gone")


def _paths(paths) -> str:
    return "\n".join(f"- {p}" for p in paths)


@dataclass(frozen=True)
class Changed:
    """What the base changed since a session's last turn, as git answered it.

    Three answers, and the resume turn says each differently. `paths` is None when git
    could not answer, which is not the same as empty: empty is "looked, and the base
    changed nothing".
    """

    #: The ref the base was merged from, as the drain named it (`origin/main`).
    ref: str = ""
    paths: tuple[str, ...] | None = None
    #: True when the merge conflicted, so the base is NOT in the tree yet.
    unmerged: bool = False
    #: The two commits the paths were listed between: the base as the session last held
    #: it, and the base now. Named in the turn when the list is cut.
    since: str = ""
    until: str = ""


def changed_since(tree, session: dict | None) -> Changed | None:
    """The files the base changed since `session`'s last turn, for the tree a resume runs in.

    None when the drain merged no base into this tree and tried none (a first cut, a
    salvage resume): nothing moved under the session, so there is nothing to list. A tree
    `resume_bounced` produced — merged, or left unmerged on a conflict — gets an answer,
    and "git could not say" is one of the answers.
    """
    unmerged = bool(getattr(tree, "behind_conflicts", None))
    ref = str(getattr(tree, "behind_ref", "") or getattr(tree, "merged_ref", "") or "")
    if not ref:
        return None
    when = _when((session or {}).get("last_turn_at"))
    head = str(getattr(tree, "resumed_head", "") or "")
    until = str(getattr(tree, "merged_ref_sha", "") or getattr(tree, "base", "") or "")
    since = wt_mod.trunk_seen_at(tree.repo, head, until, when) if when is not None else ""
    paths = wt_mod.changed_paths(tree.repo, since, until) if since else None
    return Changed(ref=ref, paths=None if paths is None else tuple(paths),
                   unmerged=unmerged, since=since, until=until)


def _changed_part(changed: Changed) -> str:
    """The resume turn's paragraph on what the base changed. Paths only."""
    ref = changed.ref or "main"
    lead = (f"{ref} is not merged into your branch yet: that is the conflict above."
            if changed.unmerged else f"{ref} was merged into your branch before this turn.")
    if changed.paths is None:
        return (f"{lead} Which files it changed since your last turn could not be worked "
                "out, so what you remember of any file may be stale.")
    if not changed.paths:
        return f"{lead} It changed no files since your last turn."
    shown = changed.paths[:CHANGED_MAX]
    more = len(changed.paths) - len(shown)
    tail = ""
    if more > 0:
        tail = f"\n(and {more} more"
        if changed.since and changed.until:
            tail += (f"; `git diff --name-only {changed.since[:12]} {changed.until[:12]}` "
                     "lists them all")
        tail += ")"
    return (f"{lead} Files it changed since your last turn (paths only; read them "
            f"yourself, what you remember of them may be stale):\n{_paths(shown)}{tail}")


def resume_turn(rework: Rework, *, worktree: Path | str, branch: str,
                conflicts: list[str] | None = None, behind_ref: str = "",
                changed: Changed | None = None, instruction: str = "") -> str:
    """The resumed session's next turn.

    The conflict is named FIRST and the bounce SECOND, in that order: a tree that does not
    merge has to be resolved before the bounce can be fixed on it. The changed files are a
    list of paths, never diffs or contents — the resumed worker reads them itself. The
    registration instruction comes last and is needed whole: this is a new process on a new
    seat, and the earlier seat is spent.

    `changed` is what the base changed since the session's last turn (`changed_since`).
    None says nothing, because no base was merged; an answer of "git could not say" is
    written out, so it is never read as "nothing changed".
    """
    ref = behind_ref or (changed.ref if changed is not None else "") or "main"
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
    if rework.bounced:
        lead = "Then, the bounce" if conflicts else "The bounce"
        parts.append(f"{step}. {lead}. The item was sent back with this reason:\n"
                     f"{rework.reason}")
    else:
        lead = "Then, the hold" if conflicts else "The hold"
        parts.append(f"{step}. {lead}. {rework.reason}")
    if changed is not None:
        parts.append(_changed_part(changed))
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
    if rework.reason and rework.bounced:
        lines.append(f"It was sent back with this reason:\n{rework.reason}")
    elif rework.reason:
        lines.append(rework.reason)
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
            # GRPH-2448. `tree` is the worktree the drain just made for this rework: the
            # base is already merged into it, or it is behind with the conflicts named.
            changed = changed_since(tree, rework.session)
            _rewrite(path, resume_turn(
                rework, worktree=tree.path, branch=tree.branch,
                conflicts=list(getattr(tree, "behind_conflicts", None) or []),
                behind_ref=str(getattr(tree, "behind_ref", "") or ""),
                changed=changed,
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
                         # None is "not measured": no base was merged, or git could not say.
                         changed=(len(changed.paths) if changed is not None
                                  and changed.paths is not None else None),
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
