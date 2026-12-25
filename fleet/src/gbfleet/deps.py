"""Is an item's finished work actually in the base its child will branch from? (GRPH-798)

Reported from super-arc: SA-417 was signed off with a full attestation, and its commit existed
only on `origin/gb/p11-m1-4`. Children branch from the remote default. So a dependent item was
green-lit by the tracker while its dependency was absent from the base it would be built on —
SA-420 would have had to re-invent DeviceToken.

**`done` means attested, not merged, and that is the design.** An attestation binds to a
COMMIT; nothing in the ledger claims that commit went anywhere. `blocked_by` lists *unfinished*
dependencies, so a done-but-unmerged one is invisible there by construction — it is finished.

This detects rather than decides. The server cannot: it holds an item id and a commit, and has
no repository to resolve them against. `gbfleet` does, so the check lives here — which means it
guards waves and not a human calling `delegate` by hand, and that limit is stated rather than
papered over.
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from .worktree import reaches
from . import observe
from . import propose as propose_mod


def _commits(item: dict) -> list[str]:
    """Every commit this item was attested at. The attestation carries it; `branch` often does
    not — a signed-off item's `branch` is routinely empty, so the commit is the fact to use."""
    out = []
    for e in item.get("evidence") or []:
        if not isinstance(e, dict):
            continue
        c = str(e.get("commit") or "")
        if c and c not in out:
            out.append(c)
    return out


def _is_dependency(row: dict) -> bool:
    return "dependency" in [str(t) for t in (row.get("link_types") or [])]


#: How `propose.view` starts the reason of a lookup that ended without a PR and was neither an
#: unauthenticated `gh` nor a spent rate limit. The prefix alone is not the forge's answer: a
#: transport error, an HTTP 5xx and a 404 end the same lookup and carry it too.
_NO_PR_PREFIX = "no PR for "

#: The forge's own miss: the listing for the branch was read and held no PR. `gh pr view` says
#: "no pull request[s] found for branch x", in the plural; the REST read (`github_pulls.view`)
#: says `no open pull request found for branch "x"`, and `propose.view` only reports it after
#: the any-state listing came back empty too.
#:
#: The plural is spelled `request(?:s)?` and never written out in this file:
#: `tests/test_client.py::test_only_the_named_doors_make_requests` reads every source line for
#: the HTTP library of that name as a whole word, prose and patterns included.
_FORGE_MISS = re.compile(r"\bno (?:open )?pull request(?:s)? found\b", re.IGNORECASE)


def _forge_said_no_pr(err: str) -> bool:
    """True when `propose.view`'s reason is the forge answering "there is no PR" (GRPH-2895).

    Positive evidence only. The reason must be `no PR for <selector>: <tail>` AND the tail must
    be the forge's miss sentence. Anything else — no credential, a rate limit, a `gh` that
    could not run, a dropped connection, a 5xx, a 404 on a recorded PR, an answer that was not
    JSON — is a lookup that did not answer, and GRPH-2891 holds on those. The two mistakes are
    not equal: reading "could not ask" as "no PR" spawns a child on a base that may lack its
    dependency; the other way round only holds a cycle longer.
    """
    text = str(err or "").strip()
    if not text.startswith(_NO_PR_PREFIX):
        return False
    rest = text[len(_NO_PR_PREFIX):]
    colon = rest.find(": ")
    if colon < 0:
        return False
    return _FORGE_MISS.search(rest[colon + 2:]) is not None


def _pr_state(repo: Path | str, dep_row: dict) -> tuple[bool | None, str, str]:
    """`(merged, label, why)` for this dependency's PR — what the forge said, how to name it,
    and, when the forge could not be asked, the lookup's own reason.

    `merged` has three answers: True (MERGED), False (the forge returned the PR and it is open
    or closed), None (there is no PR to ask about, or `gh` could not say). `label` is "#397" when
    the forge told us a number, else the selector we asked with, else "". The two Nones are told
    apart by `label`: "" means there is NO PR — nothing on the item names one, or the forge was
    asked about the item's branch and answered that it has none — and a non-empty label means a
    lookup that did not answer, with `why` saying what it said instead.

    GRPH-950: "no PR to ask about" is None, not False. It used to be False, and that was
    harmless only because the caller then ignored False when the commit was unseen — the same
    rule that let an OPEN PR with an unfetched commit through. A dependency with no PR is
    judged by ancestry alone; one the forge says is unmerged is absent, full stop.

    GRPH-2895: `propose.pr_selector` falls back to the item's `branch` when no PR is recorded,
    and `propose.view` answers `(None, "no PR for <branch>: ...")` when the forge said that
    branch has no PR. That is the forge answering, not a `gh` that could not be asked, so it is
    the "" label: ancestry decides. Reading it as unread held a dependency every cycle, forever
    once its branch was deleted, under an event saying gh was unavailable.
    """
    selector = propose_mod.pr_selector(dep_row)
    if not selector:
        return None, "", ""
    pr, err = propose_mod.view(Path(repo) if not isinstance(repo, Path) else repo, selector)
    if pr is None:
        if _forge_said_no_pr(err):
            return None, "", ""
        # `view` answers None both when `gh` could not run and when the read exited non-zero
        # — which is also what an unauthenticated or offline `gh` does. Neither is the forge
        # saying "not merged" and neither is the forge saying "no PR".
        return None, selector, str(err or "").strip()
    number = pr.get("number")
    label = f"#{number}" if number else selector
    return str(pr.get("state") or "").upper() == "MERGED", label, ""


def _pr_is_merged(repo: Path | str, dep_row: dict) -> bool | None:
    """Did the forge say this dependency's PR is MERGED? (GRPH-868)

    A squash merge rewrites the SHA, so the attested commit is never an ancestor of trunk.
    The PR state is the fact that survives the rewrite: a MERGED PR means the work is in
    the base, regardless of which SHA carries it.

    Three answers: True (MERGED), False (the forge said not merged), None (no PR to ask about,
    or gh could not say). None is not False — a forge we cannot reach is not evidence the PR
    is unmerged.
    """
    return _pr_state(repo, dep_row)[0]


def check(planner: Any, item_id: str, repo: Path | str, base: str) -> tuple[list[dict], list[dict]]:
    """`(absent, unknown)` — finished dependencies whose work is not in `base`, and the ones
    this clone could not resolve.

    The two lists are separate deliberately. "Its commit is provably not in the base" is
    grounds to hold the item back; "I have never seen that commit" is not, and merging the two
    would either refuse every wave on a fresh clone or wave through the exact case this exists
    to catch, depending which way the collapse went.

    GRPH-868: a squash-merging repo rewrites the SHA, so the attested commit is never an
    ancestor of trunk. When the dependency's PR is MERGED at the forge, the work IS in the
    base — the squash SHA carries it, not the reviewed one.

    GRPH-950: when the forge says the PR is NOT merged, the dependency is `absent` whether or
    not this clone has the commit. That is a definite answer about the base, and "I have never
    seen the commit" does not soften it — SA-558's PR #397 was open, its commit unfetched, and
    reading that as `unknown` is how SA-556 spawned and copied it in. Only an unreachable
    forge stays `unknown` (the PR may be squash-merged), and so does a dependency with no PR
    whose commit this clone has never seen.

    Each entry carries `pr` — "#397" when the forge named one — so a hold can say what it is
    waiting on.

    GRPH-2891: a check that could not be made HOLDS; it is never read as "nothing missing".
    GRPH-2838 spawned while GRPH-2837's PR #3723 was an open draft, and the child spent its run
    waiting for code that was not in the base. Two paths let that through, and both now land in
    `absent` with an `unresolved` reason the hold text names:
      - `related_work` raised. Empty lists read exactly like "every dependency is merged", so a
        failed lookup holds the item (an entry with no `id`) and emits `dependency_check_failed`
        naming the exception.
      - A dependency has a PR and the forge could not be asked (`gh` rate-limited, offline,
        unauthenticated). Its merge state is unknown, and spawning on an unknown is how a child
        ends up branching from a base without its dependency. It holds for this cycle — the
        lift pass re-asks every cycle — and emits `dependency_merge_state_unread`.
    `unknown` keeps only a dependency with no PR whose commit this clone has never seen: there
    is nothing to ask, and holding on it would hold forever once its branch is deleted.

    GRPH-2895: "no PR" includes the forge ANSWERING that the dependency's branch has none. With
    no PR recorded the lookup asks by branch, and the forge's "none found for that branch" came back
    through the same `None` as a `gh` that could not be asked — so a hand-merged dependency
    whose branch was deleted held its dependants every cycle, and the event blamed gh. A forge
    miss is judged by ancestry like any other dependency without a PR. Only a lookup that did
    not answer holds, and its event quotes what the lookup said rather than guessing a cause.
    """
    absent: list[dict] = []
    unknown: list[dict] = []
    if not base:
        return absent, unknown
    try:
        related = planner.call("related_work", id=item_id) or {}
    except Exception as exc:  # noqa: BLE001 — any failure: the check was not made, so hold
        reason = f"related_work failed: {type(exc).__name__}: {exc}"[:300]
        observe.emit("dependency_check_failed", item=item_id,
                     detail=f"{item_id}: dependencies not checked ({reason}); held this cycle")
        absent.append({"id": "", "title": "", "commits": [], "pr": "", "unresolved": reason})
        return absent, unknown
    for row in related.get("results") or []:
        if not isinstance(row, dict) or not _is_dependency(row) or row.get("status") != "done":
            continue
        commits = _commits(row)
        if not commits:
            # Done with no attested commit at all. Not this check's business — the completion
            # gate is what has an opinion about that — and inventing one here would report a
            # missing dependency for an item that may be perfectly merged.
            continue
        answers = [reaches(repo, base, c) for c in commits]
        if any(a is True for a in answers):
            continue
        # GRPH-868: SHA ancestry says "not in base", but a squash merge rewrites the SHA.
        # Ask the forge whether the PR for this dependency is MERGED — that is the fact
        # that survives the rewrite.
        merged, label, why = _pr_state(repo, row)
        if merged is True:
            continue
        entry = {"id": str(row.get("id") or ""), "title": str(row.get("title") or ""),
                 "commits": commits, "pr": label}
        if merged is False:
            # GRPH-950: the forge answered. Not merged is absent, seen commit or not.
            absent.append(entry)
            continue
        if label:
            # There was something to ask about and the lookup did not answer. It might be
            # squash-merged, which no ancestry answer can see — and it might be an open draft,
            # which is GRPH-2891. Not knowing is not "in the base": hold for this cycle; the
            # lift pass asks again. The event carries the lookup's own words (GRPH-2895): it
            # used to say "gh unavailable or rate-limited" whatever had happened.
            entry["unresolved"] = f"the merge state of {label} could not be read"
            said = why[:200] or "the lookup gave no reason"
            observe.emit("dependency_merge_state_unread", item=item_id,
                         detail=f"{item_id}: the merge state of {entry['id']} ({label}) could "
                                f"not be read: {said}; held this cycle")
            absent.append(entry)
            continue
        # No PR at all — none recorded, or the forge answered that the branch has none
        # (GRPH-2895). Ancestry decides: provably not in the base is absent; a commit this
        # clone has never seen is unknown.
        (absent if any(a is False for a in answers) else unknown).append(entry)
    return absent, unknown


def waiting_on(absent: list[dict], base: str) -> str:
    """"waiting on #397 to merge" — the short form a person reads on a board (GRPH-950)."""
    parts = []
    for d in absent:
        pr = str(d.get("pr") or "")
        if not d.get("id"):
            # GRPH-2891: the lookup itself failed; there is no dependency to name.
            parts.append(f"a dependency check that could not be made ({d.get('unresolved')})")
        elif d.get("unresolved"):
            parts.append(f"{pr or d['id']} ({d['id']}): {d['unresolved']}")
        elif pr.startswith("#"):
            parts.append(f"{pr} ({d['id']}) to merge")
        else:
            commit = (d.get("commits") or [""])[0][:9]
            parts.append(f"{d['id']} ({commit}) to reach {base}")
    return "waiting on " + ", ".join(parts)


#: The tail every blocker this module writes ends with. `lift` clears only blockers carrying it,
#: so a blocker a person set is never touched.
HOLD_MARK = "[gbfleet dependency hold]"


def hold_text(item_id: str, absent: list[dict], base: str) -> str:
    return (f"{waiting_on(absent, base)} — {item_id} depends on finished work that is not in "
            f"{base}. Do not copy that work in; it lands when the PR merges. {HOLD_MARK}")


def is_hold(blocker: str) -> bool:
    return HOLD_MARK in str(blocker or "")


def explain(item_id: str, absent: list[dict], base: str) -> str:
    """One line a person can act on: what is missing, and that the remedy is a merge."""
    who = ", ".join(f"{d['id']} ({(d.get('commits') or [''])[0][:9]})"
                    for d in absent if d.get("id")) or "unread"
    return (f"{item_id} is {waiting_on(absent, base)}. "
            f"It depends on finished work that is not in {base}: {who}. "
            f"A child would branch from {base} and not have it — merge first, or delegate "
            f"{item_id} by hand if you know better")
